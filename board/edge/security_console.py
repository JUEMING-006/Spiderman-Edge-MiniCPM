"""Feishu-driven device-security console for the standalone board app.

The console owns only a local device registry and the board's dedicated LAN
endpoint. Only the explicit analysis action requests a model explanation.
It never opens the camera or microphone, sends a photo, or changes host
firewall and process state.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Full, Queue
import re
import secrets
import threading
import time

from spiderman.notifications.device_card import (
    DEVICE_VERSION,
    MAX_DEVICE_ROWS,
    MAX_LABEL_CHARS,
    DeviceRow,
    DeviceView,
    device_allowed_actions,
    device_label,
)

if __package__:
    from .security_summary import (
        event_label, explain, percent, risks, sections, short_time,
    )
    from .security_lan import (
        CommandUnavailable,
        DeviceNotFound,
        DeviceOffline,
        SecurityLanService,
    )
else:
    from security_summary import (
        event_label, explain, percent, risks, sections, short_time,
    )
    from security_lan import (
        CommandUnavailable,
        DeviceNotFound,
        DeviceOffline,
        SecurityLanService,
    )


CARD_TTL_SECONDS = 900
PAGE_TTL = {"confirm_remove": 60, "analysis": 180}
CHECK_RESULT_GRACE_MS = 30_000
WINDOWS_FRESH_MS = 120_000
WINDOWS_FUTURE_SKEW_MS = 5_000
_WINDOWS_ERRORS = ("", "denied", "identity", "unreachable", "invalid")
_BEIJING = timezone(timedelta(hours=8))
_AUTO_LEGACY_LABEL = re.compile(
    r"(?:电脑-[A-Fa-f0-9]{6,}|(?:pc|win)-[0-9a-f]{8}|"
    r"#[0-9A-Fa-f]{4,}|Windows USB)\Z"
)


def _load_windows_devices():
    if __package__:
        from .windows_devices import WindowsDevices
    else:
        from windows_devices import WindowsDevices
    return WindowsDevices


def _is_windows_id(device_id):
    return isinstance(device_id, str) and device_id.startswith("win-")


def _direct_label(device, position=1):
    name = device.get("hostname")
    order = device.get("order", position)
    return device_label(name) if name else f"电脑 {order}"


def _assign_device_labels(direct_devices, legacy_devices):
    """Resolve names once, before pagination. Never infer identity from a hostname."""
    entries = []
    reserved = set()
    for position, device in enumerate(direct_devices[:MAX_DEVICE_ROWS], 1):
        if _is_windows_id(device.get("device_id")):
            reserved.add(f"电脑 {device.get('order', position)}")
            entries.append(("direct", device, _direct_label(device, position)))
    for device in legacy_devices[:MAX_DEVICE_ROWS - len(entries)]:
        if not isinstance(device.get("device_id"), str):
            continue
        name = device_label(device["label"]) if device.get("label") else ""
        entries.append(("legacy", device, "" if _AUTO_LEGACY_LABEL.fullmatch(name) else name))

    # Keep generated names distinct from both real names and existing suffixes.
    reserved.update(name.casefold() for _, _, name in entries)
    used = set()
    number = 1
    for source, device, base in entries:
        name = base
        if not base:
            while f"电脑 {number}" in reserved:
                number += 1
            name = f"电脑 {number}"
            number += 1
        elif base.casefold() in used:
            index = 2
            while True:
                suffix = f" {index}"
                limit = MAX_LABEL_CHARS - len(suffix)
                name = (base if len(base) <= limit else base[:limit-1] + "…") + suffix
                if name.casefold() not in used and name.casefold() not in reserved:
                    break
                index += 1
        used.add(name.casefold())
        yield source, device, name


@dataclass(frozen=True)
class SecurityCommand:
    """One fully validated device-v1 card action for the main loop."""

    command: str
    device_id: str


@dataclass(frozen=True)
class DeviceBinding:
    """The one device card currently accepted from the bound private chat."""

    message_id: str
    code: str
    revision: int
    allowed_actions: frozenset
    expires: float


@dataclass(frozen=True)
class DeviceCard:
    """A device card queued for the existing Feishu delivery worker."""

    view: DeviceView
    code: str
    revision: int
    patch: bool = False
    message_id: str = ""
    deadline: float = 0


@dataclass
class _PendingDelivery:
    card: DeviceCard
    allowed_actions: frozenset
    pairing_code: str = ""


@dataclass
class _PendingCheck:
    command_id: str
    expires_at_ms: int
    card_revision: int = 0


class SecurityConsole:
    """Translate bound Feishu actions into read-only device operations."""

    def __init__(
        self,
        menu,
        *,
        data_dir,
        wall_clock,
        service_factory=None,
        monotonic=None,
        windows_devices_factory=None,
    ):
        self._menu = menu
        self._data_dir = data_dir
        self._wall_clock = wall_clock
        self._monotonic = monotonic or time.monotonic
        self._custom_service_factory = service_factory is not None
        self._service_factory = service_factory or (
            lambda: SecurityLanService(data_dir))
        self._windows_devices_factory = windows_devices_factory
        self._lock = threading.RLock()
        self._service = None
        self._windows = None
        self._windows_errors = {}
        self._active = None
        self._pending_delivery = None
        self._revision = 0
        self._view = DeviceView.list_view()
        self._pairing = None
        self._pending_checks = {}
        self.model = None
        self._analysis_busy = False
        self._details = {}
        self._alert_rules = {}
        self._next_alert_poll = 0.0
        self._device_notices = {}
        self._next_poll = 0.0
        self._cancel_codes = set()
        self._cancel_commands = set()
        self._reply_message_id = ""
        self._jobs = Queue(maxsize=32)
        self._closed = False
        self._connected = True
        self._connection_generation = None
        self._epoch = 0
        self._job_epoch = None
        self._worker = threading.Thread(
            target=self._work,
            name="edge-security-console",
            daemon=True,
        )
        self._worker.start()

    def _work(self):
        while True:
            if self._closed:
                return
            try:
                job = self._jobs.get(timeout=0.2)
            except Empty:
                self._drain_cancellation()
                continue
            try:
                if job is None:
                    return
                if self._closed:
                    return
                self._drain_cancellation()
                epoch, kind = job[0], job[1]
                if kind == "cancel" or not self._job_current(epoch):
                    continue
                self._job_epoch = epoch
                if kind == "open":
                    self._reply_message_id = job[2]
                    try:
                        self._open_now()
                    finally:
                        self._reply_message_id = ""
                elif kind == "handle":
                    self._reply_message_id = job[5]
                    try:
                        self._handle_now(*job[2:5])
                    finally:
                        self._reply_message_id = ""
                elif kind == "analysis_done":
                    self._finish_analysis(*job[2:])
                elif kind == "poll":
                    self._poll_now(*job[2:])
            except Exception:
                if self._closed:
                    continue
                with self._lock:
                    self._invalidate()
                if self._job_current(self._job_epoch):
                    self._menu(
                        "设备安全操作未确认，请稍后发送「设备安全」重新查看。")
            finally:
                self._job_epoch = None
                if not self._closed:
                    self._drain_cancellation()
                self._jobs.task_done()

    def _enqueue(self, *job):
        with self._lock:
            if self._closed or not self._connected:
                return False
            try:
                self._jobs.put_nowait((self._epoch,) + job)
                return True
            except Full:
                self._invalidate()
                self._menu("设备安全操作繁忙，请稍后重试。")
                return False

    def _job_current(self, epoch):
        with self._lock:
            return (not self._closed and self._connected
                    and epoch == self._epoch)

    def _wake_cancellation(self):
        if self._closed:
            return
        try:
            self._jobs.put_nowait((None, "cancel"))
        except Full:
            # The worker drains pending cancellations after its current job.
            pass

    def _drain_cancellation(self):
        with self._lock:
            codes = tuple(self._cancel_codes)
            commands = tuple(self._cancel_commands)
            service = self._service
        if (not codes and not commands) or service is None:
            return
        for code in codes:
            try:
                service.cancel_pairing(code)
            except Exception:
                continue
            with self._lock:
                self._cancel_codes.discard(code)
        for device_id, command_id in commands:
            try:
                service.store.cancel_command(device_id, command_id)
            except Exception:
                continue
            with self._lock:
                self._cancel_commands.discard((device_id, command_id))

    # ----- service and binding lifecycle ------------------------------------

    def _legacy_registry(self):
        """The old registry can be read without binding its Wi-Fi sockets."""
        with self._lock:
            if self._closed:
                return None
            if self._service is None:
                self._service = self._service_factory()
            return self._service

    def _ensure_service(self):
        with self._lock:
            if self._closed:
                return None
            service = self._service
        if service is not None and service.running:
            try:
                service.refresh_binding()
            except Exception:
                return None
            with self._lock:
                closed = self._closed
            if closed:
                try:
                    service.stop()
                except Exception:
                    pass
                return None
            return service
        try:
            service = self._legacy_registry()
            if service is None:
                return None
            service.start()
            with self._lock:
                closed = self._closed
            if closed:
                try:
                    service.stop()
                except Exception:
                    pass
                return None
            return service
        except Exception:
            return None

    def _invalidate(self, *, cancel_pairing=True):
        pairing = self._pairing[0] if self._pairing else ""
        pending_delivery = self._pending_delivery
        self._active = None
        self._pending_delivery = None
        if cancel_pairing:
            self._pairing = None
        if pending_delivery is not None:
            self._cancel_checks_for_revision(
                pending_delivery.card.revision)
        if cancel_pairing and pairing:
            if self._service is not None:
                self._service.invitation.cancel(pairing)
            self._cancel_codes.add(pairing)

    def _cancel_all_pending_checks(self):
        for device_id, pending in tuple(self._pending_checks.items()):
            self._cancel_commands.add((device_id, pending.command_id))
        self._pending_checks.clear()

    def _cancel_checks_for_revision(self, revision):
        cancelled = 0
        for device_id, check in tuple(self._pending_checks.items()):
            if check.card_revision == revision:
                self._cancel_commands.add(
                    (device_id, check.command_id))
                self._pending_checks.pop(device_id, None)
                cancelled += 1
        return cancelled

    def connect_generation(self, generation):
        """Bind console jobs to one live Feishu connection generation."""
        if type(generation) is not int or generation < 0:
            return False
        with self._lock:
            if self._closed:
                return False
            if (self._connected
                    and self._connection_generation == generation):
                return True
            self._epoch += 1
            self._connected = True
            self._connection_generation = generation
            return True

    def disconnect(self):
        """Invalidate old buttons after a Feishu disconnect or privacy change."""
        with self._lock:
            self._epoch += 1
            self._connected = False
            self._alert_rules.clear()
            self._connection_generation = None
            self._invalidate()
            self._cancel_all_pending_checks()
        self._wake_cancellation()

    def close(self):
        with self._lock:
            self._closed = True
            self._epoch += 1
            self._connected = False
            self._alert_rules.clear()
            self._connection_generation = None
            self._invalidate()
            self._cancel_all_pending_checks()
        deadline = time.monotonic() + 6.0
        while self._worker.is_alive() and time.monotonic() < deadline:
            try:
                self._jobs.put(None, timeout=0.1)
                break
            except Full:
                continue
        if self._worker is not threading.current_thread():
            self._worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            service, self._service = self._service, None
            cancel_codes = tuple(self._cancel_codes)
            cancel_commands = tuple(self._cancel_commands)
        if service is not None:
            for cancel_code in cancel_codes:
                try:
                    service.cancel_pairing(cancel_code)
                except Exception:
                    continue
            for device_id, command_id in cancel_commands:
                try:
                    service.store.cancel_command(device_id, command_id)
                except Exception:
                    continue
            try:
                service.stop()
            except Exception:
                pass

    def binding_for_generation(self, generation):
        """Return a binding only while it belongs to the live connection."""
        with self._lock:
            active = self._active
            if (active is None or active.generation != generation
                    or self._monotonic() >= active.expires):
                return None
            return DeviceBinding(
                active.message_id, active.code, active.revision,
                active.allowed_actions, active.expires)

    def quick_valid(self, payload, generation):
        """Cheap toast check. Commands.take still performs full validation."""
        try:
            event = payload["event"]
            value = event["action"]["value"]
            context = event["context"]
        except (KeyError, TypeError):
            return False
        binding = self.binding_for_generation(generation)
        if (binding is None or not isinstance(value, dict)
                or value.get("version") != DEVICE_VERSION
                or value.get("code") != binding.code
                or value.get("revision") != binding.revision
                or context.get("open_message_id") != binding.message_id):
            return False
        return (value.get("command"), value.get("device")) in binding.allowed_actions

    def _queue_view(
        self, view, *, patch=True, pairing_code="", check_device="",
    ):
        with self._lock:
            stale_epoch = (
                self._job_epoch is not None
                and self._job_epoch != self._epoch)
            if self._closed or not self._connected or stale_epoch:
                if pairing_code:
                    self._cancel_codes.add(pairing_code)
                return False
            self._revision += 1
            if check_device:
                pending_check = self._pending_checks.get(check_device)
                if pending_check is not None:
                    pending_check.card_revision = self._revision
            code = secrets.token_urlsafe(18)
            message_id = (
                self._reply_message_id if patch and self._reply_message_id
                else self._active.message_id if patch and self._active
                else ""
            )
            lifetime = PAGE_TTL.get(view.kind, CARD_TTL_SECONDS)
            card = DeviceCard(
                view=view,
                code=code,
                revision=self._revision,
                patch=bool(patch and message_id),
                message_id=message_id,
                deadline=self._monotonic() + lifetime,
            )
            self._view = view
            self._active = None
            if self._pending_delivery is not None:
                self._cancel_checks_for_revision(
                    self._pending_delivery.card.revision)
            self._pending_delivery = _PendingDelivery(
                card=card,
                allowed_actions=device_allowed_actions(view),
                pairing_code=pairing_code,
            )
            try:
                queued = self._menu(card)
            except Exception:
                queued = False
            if queued is False:
                self._pending_delivery = None
                self._active = None
                if pairing_code:
                    self._cancel_active_pairing()
            return queued is not False

    def mark_delivery(self, card, generation, status, message_id=""):
        """Apply the definite result of the existing Feishu delivery worker."""
        cancel_code = ""
        cancelled_commands = 0
        with self._lock:
            pending = self._pending_delivery
            if pending is None or pending.card != card:
                return
            self._pending_delivery = None
            if card.view.kind == "expired":
                # A collapse is never an interactive card or a lease renewal.
                self._active = None
                return
            if (status == "accepted" and isinstance(message_id, str)
                    and message_id):
                self._active = _ActiveDeviceBinding(
                    message_id=message_id,
                    code=card.code,
                    revision=card.revision,
                    allowed_actions=pending.allowed_actions,
                    expires=self._monotonic() + PAGE_TTL.get(card.view.kind, CARD_TTL_SECONDS),
                    generation=generation,
                )
                return
            self._active = None
            if pending.pairing_code:
                cancel_code = pending.pairing_code
                self._cancel_active_pairing()
            cancelled_commands = self._cancel_checks_for_revision(
                card.revision)
        if cancel_code or cancelled_commands:
            self._wake_cancellation()

    def card_is_current(self, card):
        with self._lock:
            pending = self._pending_delivery
            return pending is not None and pending.card == card

    # ----- device views ------------------------------------------------------

    def _windows_store(self):
        with self._lock:
            if self._windows is not None:
                return self._windows
            factory = self._windows_devices_factory
        try:
            if factory is None:
                WindowsDevices = _load_windows_devices()
                store = WindowsDevices(
                    Path(self._data_dir) / "windows",
                    wall_clock=lambda: self._wall_clock() / 1000.0,
                )
            elif callable(factory):
                store = factory()
            else:
                store = factory
        except Exception:
            store = None
        with self._lock:
            self._windows = store
        return store

    def _windows_snapshot(self):
        store = self._windows_store()
        if store is None:
            return False, []
        try:
            devices = list(store.list_devices())
        except Exception:
            return False, []
        return True, [
            device for device in devices[:MAX_DEVICE_ROWS]
            if isinstance(device, dict)
        ]

    def _legacy_devices(self):
        with self._lock:
            service = self._service
            custom_factory = self._custom_service_factory
        if service is None:
            if (not custom_factory
                    and not (Path(self._data_dir) / "control.sqlite").is_file()):
                return []
            try:
                service = self._legacy_registry()
            except Exception:
                return []
        if service is None:
            return []
        try:
            devices = list(service.store.list_devices())
        except Exception:
            return []
        return [
            device for device in devices[:MAX_DEVICE_ROWS]
            if isinstance(device, dict)
        ]

    def _windows_rows(self):
        return self._list_view(legacy_devices=[]).rows

    def _windows_boot_text(self, value):
        if type(value) is not int or value <= 0:
            return "未知"
        try:
            return datetime.fromtimestamp(
                value / 1000, tz=_BEIJING).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return "未知"

    def _windows_readings(self, metrics):
        return (
            "电脑读数",
            "CPU " + percent(metrics.get("cpu_percent")),
            "内存 " + percent(metrics.get("memory_percent")),
            "系统盘 " + percent(metrics.get("disk_percent")),
            "启动 " + self._windows_boot_text(metrics.get("boot_ms")),
        )

    def _windows_row(self, device, position=1, label=None):
        device_id = device.get("device_id")
        if not _is_windows_id(device_id):
            return None
        checked = device.get("checked_at_ms")
        attempt = device.get("attempt_at_ms")
        checked = checked if type(checked) is int and checked >= 0 else 0
        attempt = attempt if type(attempt) is int and attempt >= 0 else 0
        error = device.get("error", "")
        if error not in _WINDOWS_ERRORS:
            error = "invalid"
        metrics = device.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {}
        with self._lock:
            override = self._windows_errors.get(device_id)
        if not error and attempt > checked:
            error = "invalid"
        if override is not None and not error:
            error, override_attempt = override
            attempt = max(attempt, override_attempt)
        now = self._wall_clock()
        age = now - checked
        within = -WINDOWS_FUTURE_SKEW_MS <= age <= WINDOWS_FRESH_MS
        expired = checked > 0 and not within
        fresh = bool(checked > 0 and within and not error and attempt <= checked)
        if error:
            finding = "unknown"
        elif not checked:
            finding = "never"
        elif not metrics:
            finding = "unknown"
        else:
            values = (
                metrics.get("cpu_percent"),
                metrics.get("memory_percent"),
                metrics.get("disk_percent"),
                metrics.get("boot_ms"),
            )
            finding = "unknown" if any(value is None for value in values) else "clean"
        readings = self._windows_readings(metrics) if metrics else ()
        notes = []
        if checked and age < -WINDOWS_FUTURE_SKEW_MS:
            notes.append("采样时间晚于当前时间，结果待核实")
        elif expired:
            notes.append("结果已过期，请重新检查")
        if label is None:
            label = _direct_label(device, position)
        return DeviceRow(
            device_id=device_id,
            label=label,
            status="direct",
            last_heartbeat_ms=0,
            last_check_ms=checked,
            finding=finding,
            finding_count=0,
            note="；".join(notes)[:220],
            readings=readings,
            alerts=False,
            fresh=fresh,
            direct=True,
            error=error,
            expired=expired,
        )

    def _legacy_row(self, device, label):
        device_id = device.get("device_id")
        pending = self._pending_checks.get(device_id)
        report = device.get("last_report")
        summary = report.get("summary") if isinstance(report, dict) else None
        finding = "never"
        count = 0
        notes = []
        if pending is not None:
            finding = "pending"
        elif isinstance(summary, dict):
            unknown = summary.get("unknown", 0)
            events = summary.get("events", 0)
            if unknown:
                finding = "unknown"
                count = int(events) if type(events) is int else 0
            elif events:
                finding = "events"
                count = int(events) if type(events) is int else 0
            elif summary.get("normal") is True:
                finding = "clean"
        readings = ()
        level = details = advice = ""
        fresh = False
        if isinstance(report, dict):
            readings, level, details, advice = sections(report, device.get("previous_report"))
            fresh = (device.get("online") is True and
                     -5000 <= self._wall_clock() - report["checked_at_ms"] <= 120000)
            if "baseline_missing" in report.get("limitations", []):
                notes.append("本次缺少端口基线，无法对比新增监听端口")
                if finding == "clean":
                    finding = "unknown"
            raw_events = report.get("events")
            if isinstance(raw_events, list):
                for event in raw_events[:2]:
                    if (isinstance(event, dict)
                            and isinstance(event.get("summary"), str)
                            and event["summary"].strip()):
                        notes.append(event_label(event))
        notice = self._device_notices.get(device_id)
        if notice:
            notes.insert(0, notice)
            if notice.startswith("检查超时"):
                finding = "timeout"
                fresh = False
        return DeviceRow(
            device_id=device_id,
            label=label,
            status="online" if device.get("online") is True else "offline",
            last_heartbeat_ms=int(device.get("last_seen_at_ms") or 0),
            last_check_ms=int(device.get("last_checked_at_ms") or 0),
            finding=finding,
            finding_count=count,
            note="；".join(notes)[:220],
            readings=readings, level=level, details=details, advice=advice,
            fresh=fresh, alerts=device_id in self._alert_rules,
        )

    def _list_view(self, *, page=0, direct_devices=None, legacy_devices=None):
        if direct_devices is None:
            _, direct_devices = self._windows_snapshot()
        if legacy_devices is None:
            legacy_devices = self._legacy_devices()
        self._details = {}
        rows = []
        for source, device, label in _assign_device_labels(direct_devices, legacy_devices):
            if source == "direct":
                rows.append(self._windows_row(device, label=label))
            else:
                self._details[device["device_id"]] = device.get("last_report")
                rows.append(self._legacy_row(device, label))
        view = DeviceView.list_view(rows)
        return replace(view, page=max(0, min(page, view.pages - 1)))

    def _selected_row(self, device_id):
        return next((row for row in self._list_view().rows if row.device_id == device_id), None)

    def _detail_view(self, device_id):
        row = self._selected_row(device_id)
        if row is None:
            return None
        return DeviceView.detail_view(row, updated_ms=self._wall_clock())

    def _render_current(self):
        current = self._view
        if current.kind == "list":
            self._queue_view(self._list_view(page=current.page), patch=True)
        elif current.kind == "detail" and current.selected is not None:
            view = self._detail_view(current.selected.device_id)
            self._queue_view(view or self._list_view(), patch=True)
        elif current.kind == "confirm_remove" and current.selected is not None:
            row = self._selected_row(current.selected.device_id)
            self._queue_view(
                DeviceView.confirm_view(row, updated_ms=self._wall_clock())
                if row is not None else self._list_view(),
                patch=True)

    # ----- Feishu actions ----------------------------------------------------

    def dismiss(self):
        """Discard this page and any uncompleted invitation on menu replacement."""
        with self._lock:
            self._epoch += 1
            self._invalidate()
        self._wake_cancellation()

    def open(self, message_id=""):
        """A new entry supersedes any in-flight reply to an older card."""
        with self._lock:
            self._epoch += 1
            self._invalidate()
            self._device_notices.clear()
        queued = self._enqueue("open", message_id)
        if not queued:
            self._wake_cancellation()
        return queued

    def _open_now(self):
        with self._lock:
            self._invalidate()
            self._device_notices.clear()
        direct_ok, direct_devices = self._windows_snapshot()
        legacy_devices = self._legacy_devices()
        if legacy_devices:
            # Keep previously enrolled reporting agents working in mixed setups.
            self._ensure_service()
        try:
            if not direct_ok and not legacy_devices:
                raise RuntimeError("Windows registry unavailable")
            view = self._list_view(
                direct_devices=direct_devices,
                legacy_devices=legacy_devices,
            )
        except Exception:
            with self._lock:
                self._active = None
                self._pending_delivery = None
            if self._job_current(self._job_epoch):
                self._menu("设备安全暂不可用：设备状态读取失败，请稍后重试。")
            return
        self._queue_view(view, patch=bool(self._reply_message_id))

    def _add_computer(self):
        service = self._ensure_service()
        if service is None:
            if self._job_current(self._job_epoch):
                self._menu("设备安全暂不可用：请检查松果 CAM 的私有 Wi-Fi。")
            return
        now = self._wall_clock()
        with self._lock:
            active = self._pairing
            if active is None or active[1] <= now:
                if active:
                    self._cancel_codes.add(active[0])
                self._pairing = None
                needs_pairing = True
            else:
                needs_pairing = False
        if needs_pairing:
            grant = service.create_pairing()
            code = grant["code"]
            with self._lock:
                if not self._job_current(self._job_epoch):
                    self._cancel_codes.add(code)
                    stale = True
                else:
                    self._pairing = (code, grant["expires_at_ms"])
                    stale = False
            if stale:
                try:
                    service.cancel_pairing(code)
                except Exception:
                    pass
                else:
                    with self._lock:
                        self._cancel_codes.discard(code)
                self._wake_cancellation()
                return
        with self._lock:
            active = self._pairing
        if active is None:
            return
        code, expires = active
        self._queue_view(
            DeviceView.pairing_view(expires, updated_ms=now),
            pairing_code=code,
        )

    def _refresh_invitation(self, service):
        with self._lock:
            if (self._active is None or self._pending_delivery is not None
                    or self._pairing is None or self._view.kind != "pairing"):
                return
            code, expires = self._pairing
            status = service.invitation.status(code)
            if status is not None:
                name, approved = status
                if (name, approved) != (self._view.candidate, self._view.approved):
                    self._queue_view(DeviceView.pairing_view(
                        expires, candidate=name, approved=approved, updated_ms=self._wall_clock()),
                        pairing_code=code)
                return
            revision = self._revision
        view = self._list_view()
        with self._lock:
            if self._revision == revision and self._active and self._pairing == (code, expires):
                self._cancel_active_pairing()
                self._queue_view(view)

    def handle(self, command, device_id="", now=None):
        """Execute one already authenticated device card action."""
        if not isinstance(command, str):
            return
        with self._lock:
            reply_message_id = (self._active.message_id
                                if self._active is not None else "")
            self._invalidate(cancel_pairing=command != "允许接入")
        queued = self._enqueue(
            "handle", command, device_id, now, reply_message_id)
        if not queued:
            self._wake_cancellation()
        return queued

    def _handle_now(self, command, device_id="", now=None):
        with self._lock:
            current = self._view
        direct = _is_windows_id(device_id)
        navigates = command in ("刷新状态", "返回列表", "上一页", "下一页")
        if direct or navigates:
            service = self._service
        elif command == "添加电脑":
            self._add_computer()
            return
        else:
            service = self._ensure_service()
            if service is None:
                if self._job_current(self._job_epoch):
                    self._menu("旧版上报暂不可用：请检查松果 CAM 的私有 Wi-Fi。")
                return
        if not self._job_current(self._job_epoch):
            return
        try:
            if command in ("返回详情", "查看分析"):
                row = current.selected
                if not row or row.device_id != device_id or not row.explanation:
                    return
                if command == "查看分析" and current.kind == "detail":
                    self._queue_view(replace(current, kind="analysis"))
                elif command == "返回详情" and current.kind == "analysis":
                    # Keep the sample and answer together even if the PC has
                    # published a newer report in the meantime.
                    latest = self._selected_row(device_id)
                    if latest is None:
                        self._queue_view(self._list_view())
                        return
                    retained = replace(row, label=latest.label,
                                       status=latest.status, alerts=latest.alerts,
                                       last_heartbeat_ms=latest.last_heartbeat_ms,
                                       fresh=latest.fresh and latest.last_check_ms == row.last_check_ms)
                    self._queue_view(DeviceView.detail_view(retained, updated_ms=self._wall_clock()))
                return
            if command == "允许接入":
                with self._lock:
                    if (not self._job_current(self._job_epoch) or not self._pairing
                            or current.kind != "pairing" or not current.candidate):
                        return
                    code, expires = self._pairing
                    if service.invitation.approve(code, current.candidate):
                        self._queue_view(DeviceView.pairing_view(
                            expires, candidate=current.candidate, approved=True,
                            updated_ms=self._wall_clock()), pairing_code=code)
                        return
                    self._cancel_active_pairing()
                self._queue_view(self._list_view())
                return
            if command == "智能分析":
                if direct:
                    return
                self._analyze(current, device_id)
                return
            if command in ("开启提醒", "关闭提醒"):
                if direct:
                    return
                if current.kind != "detail" or current.selected.device_id != device_id:
                    return
                report = self._details.get(device_id)
                with self._lock:
                    if not self._job_current(self._job_epoch):
                        return
                    if command == "开启提醒" and report:
                        self._alert_rules[device_id] = (report["checked_at_ms"], risks(report), 0)
                    else:
                        self._alert_rules.pop(device_id, None)
                self._queue_view(self._detail_view(device_id) or self._list_view())
                return
            if command == "刷新状态":
                self._cancel_active_pairing()
                if current.kind == "detail":
                    self._queue_view(self._detail_view(current.selected.device_id) or self._list_view())
                    return
                self._queue_view(self._list_view(), patch=True)
                return
            if command == "返回列表":
                self._cancel_active_pairing()
                self._queue_view(self._list_view(), patch=True)
                return
            if command in ("上一页", "下一页") and current.kind == "list":
                delta = -1 if command == "上一页" else 1
                self._queue_view(
                    self._list_view(page=current.page + delta), patch=True)
                return
            if command == "选择设备":
                view = self._detail_view(device_id)
                self._queue_view(view or self._list_view(), patch=True)
                return
            if command == "立即检查":
                self._request_check(device_id)
                return
            if command == "移除电脑":
                row = self._selected_row(device_id)
                if row is None:
                    self._queue_view(self._list_view(), patch=True)
                else:
                    self._queue_view(
                        DeviceView.confirm_view(
                            row, updated_ms=self._wall_clock()),
                        patch=True)
                return
            if command == "取消移除":
                view = self._detail_view(device_id)
                self._queue_view(view or self._list_view(), patch=True)
                return
            if command == "确认移除":
                if (current.kind != "confirm_remove" or current.selected is None
                        or current.selected.device_id != device_id
                        or not self._job_current(self._job_epoch)):
                    return
                if direct:
                    store = self._windows_store()
                    with self._lock:
                        self._windows_errors.pop(device_id, None)
                    if store is None or not store.remove(device_id):
                        raise RuntimeError("cannot confirm removal")
                else:
                    service.revoke_device(device_id)
                self._alert_rules.pop(device_id, None)
                self._device_notices.pop(device_id, None)
                self._pending_checks.pop(device_id, None)
                self._queue_view(self._list_view(), patch=True)
                return
        except DeviceNotFound:
            self._queue_view(self._list_view(), patch=True)
        except (DeviceOffline, CommandUnavailable):
            self._device_notices[device_id] = "电脑当前离线或正忙，未发送检查"
            view = self._detail_view(device_id)
            self._queue_view(view or self._list_view(), patch=True)
        except Exception:
            with self._lock:
                self._invalidate()
            if self._job_current(self._job_epoch):
                self._menu(
                    "设备安全操作未确认，请稍后发送「设备安全」重新查看。")

    def _cancel_active_pairing(self):
        with self._lock:
            code = self._pairing[0] if self._pairing else ""
            self._pairing = None
            if code:
                if self._service is not None:
                    self._service.invitation.cancel(code)
                self._cancel_codes.add(code)

    def _cancel_check_command(self, service, device_id, command_id):
        pending = (device_id, command_id)
        with self._lock:
            self._cancel_commands.add(pending)
        try:
            service.store.cancel_command(device_id, command_id)
        except Exception:
            pass
        else:
            with self._lock:
                self._cancel_commands.discard(pending)
        self._wake_cancellation()

    def _request_check(self, device_id):
        if not self._job_current(self._job_epoch):
            return
        if _is_windows_id(device_id):
            self._check_windows(device_id)
            return
        service = self._service
        if service is None:
            return
        if device_id in self._pending_checks:
            view = self._detail_view(device_id)
            self._queue_view(view or self._list_view(), patch=True)
            return
        row = self._selected_row(device_id)
        if row is None:
            self._queue_view(self._list_view(), patch=True)
            return
        if not self._job_current(self._job_epoch):
            return
        command = service.create_command(device_id)
        with self._lock:
            current = self._job_current(self._job_epoch)
            if current:
                self._device_notices.pop(device_id, None)
                self._pending_checks[device_id] = _PendingCheck(
                    command_id=command["command_id"],
                    expires_at_ms=command["expires_at_ms"],
                )
        if not current:
            self._cancel_check_command(
                service, device_id, command["command_id"])
            return
        view = self._detail_view(device_id)
        queued = self._queue_view(
            view or self._list_view(), patch=True, check_device=device_id)
        if queued:
            return
        with self._lock:
            pending = self._pending_checks.get(device_id)
            if (pending is not None
                    and pending.command_id == command["command_id"]):
                self._pending_checks.pop(device_id, None)
                needs_cancel = True
            else:
                needs_cancel = False
        if needs_cancel:
            self._cancel_check_command(
                service, device_id, command["command_id"])

    def _check_windows(self, device_id):
        store = self._windows_store()
        if store is None:
            if self._job_current(self._job_epoch):
                self._menu("Windows 直查模块不可用，请检查安装。")
            return
        if not self._job_current(self._job_epoch):
            return
        result = None
        failed = False
        try:
            result = store.check(device_id)
        except Exception:
            failed = True
            with self._lock:
                self._windows_errors[device_id] = (
                    "invalid", self._wall_clock())
        else:
            with self._lock:
                self._windows_errors.pop(device_id, None)
        if not self._job_current(self._job_epoch):
            return
        if result is None and not failed:
            self._queue_view(self._list_view(), patch=True)
            return
        view = self._detail_view(device_id)
        self._queue_view(view or self._list_view(), patch=True)

    def _analyze(self, current, device_id):
        row = current.selected
        report = self._details.get(device_id)
        if (current.kind != "detail" or not row or row.device_id != device_id or not report
                or row.last_check_ms != report["checked_at_ms"] or not row.fresh
                or row.explanation or row.finding in ("pending", "timeout")):
            return
        device = next((d for d in self._service.store.list_devices()
                       if d["device_id"] == device_id), None)
        if (not device or not device["online"]
                or not -5000 <= self._wall_clock() - row.last_check_ms <= 120000):
            self._queue_view(self._detail_view(device_id) or self._list_view())
            return
        with self._lock:
            if not self._job_current(self._job_epoch):
                return
            if self._analysis_busy or self.model is None:
                text = "已有分析进行中，请稍后刷新。" if self._analysis_busy else "模型不可用，已保留本地结果。"
                self._queue_view(replace(current, kind="analysis", selected=replace(row, explanation=text)))
                return
            self._analysis_busy = True
            epoch, revision = self._epoch, self._revision
            target = self._reply_message_id

        def run():
            try:
                with self._lock:
                    if not self._job_current(epoch) or self._revision != revision:
                        return
                try:
                    result = explain(self.model, report)
                except Exception:
                    result = "分析未完成。已保留本地结果，未自动重试。"
                with self._lock:
                    if self._job_current(epoch) and self._revision == revision:
                        self._enqueue("analysis_done", current, result, target, revision)
            finally:
                with self._lock:
                    self._analysis_busy = False

        try:
            threading.Thread(target=run, name="pc-security-analysis", daemon=True).start()
        except RuntimeError:
            self._analysis_busy = False
            raise

    def _finish_analysis(self, current, result, target, revision):
        with self._lock:
            if self._revision != revision or self._view is not current:
                return
            self._reply_message_id = target
            try:
                self._queue_view(replace(current, kind="analysis",
                                         selected=replace(current.selected, explanation=result)))
            finally:
                self._reply_message_id = ""

    def _alerts(self, devices, wall):
        with self._lock:
            if not self._job_current(self._job_epoch) or not self._alert_rules:
                return
        _, direct_devices = self._windows_snapshot()
        labels = {
            device.get("device_id"): label
            for source, device, label in _assign_device_labels(
                direct_devices, list(devices.values()))
            if source == "legacy"
        }
        with self._lock:
            if not self._job_current(self._job_epoch):
                return
            for key, (stamp, seen, after) in tuple(self._alert_rules.items()):
                device = devices.get(key)
                if not device:
                    self._alert_rules.pop(key, None)
                    continue
                report = device.get("last_report")
                if (not device.get("online") or not report or report["checked_at_ms"] <= stamp
                        or not -5000 <= wall - report["checked_at_ms"] <= 120000):
                    continue
                current = risks(report)
                added = current - seen
                if added and self._monotonic() >= after:
                    names = [event_label(e) for e in report["events"]
                             if risks({"events": [e]}) & added]
                    label = labels.get(key, "未命名电脑")
                    self._menu(f"电脑提醒 · {short_time(report)}\n"
                               + f"{label} 新增 {len(added)} 项待核实\n"
                               + "\n".join(names[:3]) + "\n打开「设备安全」查看详情。")
                    after = self._monotonic() + 300
                self._alert_rules[key] = report["checked_at_ms"], current, after

    # ----- asynchronous result polling --------------------------------------

    def step(self, now_ms=None):
        """Refresh one waiting card after its paired PC reports a new result."""
        with self._lock:
            if (self._active is not None and self._pending_delivery is None
                    and self._monotonic() >= self._active.expires):
                # Only touch the currently bound message. Keep alert subscriptions.
                self._cancel_active_pairing()
                self._details.clear()
                self._queue_view(DeviceView("expired"))
                return
            due = bool(self._alert_rules) and self._monotonic() >= self._next_alert_poll
            if (not self._pending_checks and not self._pairing and not due) or self._pending_delivery is not None:
                return
            now = self._monotonic()
            if now < self._next_poll:
                return
            self._next_poll = now + 0.5
            if due:
                self._next_alert_poll = now + 5
        self._enqueue("poll", now_ms)

    def _poll_now(self, now_ms=None):
        with self._lock:
            if self._pending_delivery is not None:
                return
            service = self._service
            pending_items = list(self._pending_checks.items())
        if service is None:
            return
        self._refresh_invitation(service)
        if not pending_items and not self._alert_rules:
            return
        try:
            devices = {d["device_id"]: d for d in service.store.list_devices()}
        except Exception:
            # A transient store error must not turn an outstanding command into
            # "not found". Keep it pending and retry on a later main-loop tick.
            return
        changed = False
        wall = self._wall_clock() if now_ms is None else int(now_ms)
        self._alerts(devices, wall)
        for device_id, pending in pending_items:
            with self._lock:
                if self._pending_checks.get(device_id) != pending:
                    continue
            device = devices.get(device_id)
            if device is None:
                completed = None
                query_failed = False
            else:
                try:
                    completed = service.store.command_completed(
                        device_id, pending.command_id)
                    query_failed = False
                except Exception:
                    query_failed = True
                    completed = None
            if query_failed:
                continue
            with self._lock:
                if self._pending_checks.get(device_id) != pending:
                    continue
                if completed is None or completed:
                    self._pending_checks.pop(device_id, None)
                    self._device_notices.pop(device_id, None)
                    changed = True
                elif wall > pending.expires_at_ms + CHECK_RESULT_GRACE_MS:
                    self._pending_checks.pop(device_id, None)
                    self._device_notices[device_id] = (
                        "检查超时，结果未知；未自动重试")
                    changed = True
        with self._lock:
            active = self._active is not None
        if changed and active:
            self._render_current()


@dataclass(frozen=True)
class _ActiveDeviceBinding(DeviceBinding):
    generation: int = 0
