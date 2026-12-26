"""Only the local screen can expand grants. Remote controls can pause and resume.

edge-access-1 files (0.3.1) only describe armed-watch capabilities. They load
without widening anything: standby use is off, the two-way reply capability is
off, and a paused 连线 keeps the old implied 喊话 pause. Only local grant
confirmation converts the old video-bound voice grant to independent voice.
Older files (edge-access-1/2) never enable the Feishu web entry: that grant
starts off and needs one local confirmation on the device.
"""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from spiderman.notifications.feishu_input import decode_payload


FEATURES = ("回图", "连线", "喊话", "现场回话")
LEGACY_FEATURES = ("回图", "连线", "喊话")
VERSIONS = ("edge-access-1", "edge-access-2", "edge-access-3")
ACCESS_1_KEYS = {"binding", "version", "allowed", "paused", "privacy"}
ACCESS_2_KEYS = ACCESS_1_KEYS | {"standby", "standby_paused"}
ACCESS_3_KEYS = ACCESS_2_KEYS | {"web", "web_paused"}


@dataclass(frozen=True)
class Policy:
    allowed: tuple = ()
    paused: tuple = ()
    privacy: bool = False
    # 未设防时允许使用: only the local screen can turn this on.
    standby: bool = False
    # Phone pause/resume of standby use, kept separate from armed pauses.
    standby_paused: bool = False
    # Remote pauses and privacy toggles retain the v1 scope across restarts.
    legacy: bool = False
    # Feishu web entry: only the local screen can grant it. The phone may
    # pause or resume an existing grant, but never widen it.
    web: bool = False
    web_paused: bool = False

    @property
    def web_enabled(self):
        return not self.privacy and self.web and not self.web_paused

    def enabled(self, name):
        return (not self.privacy and name in self.allowed and name not in self.paused
                and (name != "现场回话" or ("喊话" in self.allowed and "喊话" not in self.paused)))

    def standby_enabled(self, name):
        return (not self.privacy and self.standby and not self.standby_paused
                and name in self.allowed and name not in self.paused
                and (name != "现场回话" or ("喊话" in self.allowed and "喊话" not in self.paused)))

    def local(self, allowed, standby=None, web=None):
        allowed = tuple(allowed)
        standby = self.standby if standby is None else bool(standby)
        web = self.web if web is None else bool(web)
        return replace(self, allowed=allowed, legacy=False,
                       paused=tuple(k for k in self.paused if k in allowed),
                       standby=standby, standby_paused=standby and self.standby_paused,
                       web=web, web_paused=self.web_paused if web else False)

    def remote(self, name, pause):
        if self.privacy or name not in self.allowed:
            raise PermissionError
        paused = set(self.paused)
        if pause:
            paused.add(name)
        else:
            paused.discard(name)
        return replace(self, paused=tuple(k for k in FEATURES if k in paused))

    def operator_audio(self, enabled):
        """Bind both live-audio directions to the authenticated Feishu operator.

        The local physical privacy stop remains authoritative. Ordinary
        per-feature opening no longer requires a separate visit to the board.
        """
        if type(enabled) is not bool or self.privacy:
            raise PermissionError
        audio = {"喊话", "现场回话"}
        allowed = set(self.allowed)
        paused = set(self.paused)
        if enabled:
            allowed.update(audio)
            paused.difference_update(audio)
        else:
            allowed.difference_update(audio)
            paused.difference_update(audio)
        return replace(self, allowed=tuple(k for k in FEATURES if k in allowed),
                       paused=tuple(k for k in FEATURES if k in paused), legacy=False)

    def remote_audio(self, pause):
        if (type(pause) is not bool or self.privacy
                or "喊话" not in self.allowed or "现场回话" not in self.allowed):
            raise PermissionError
        paused = set(self.paused)
        if pause:
            paused.update(("喊话", "现场回话"))
        else:
            paused.difference_update(("喊话", "现场回话"))
        return replace(self, paused=tuple(k for k in FEATURES if k in paused))

    def remote_standby(self, pause):
        if self.privacy or not self.standby:
            raise PermissionError
        return replace(self, standby_paused=bool(pause))

    def remote_web(self, pause):
        if self.privacy or not self.web:
            raise PermissionError
        return replace(self, web_paused=bool(pause))

    def __post_init__(self):
        if (type(self.legacy) is not bool
                or (self.legacy and (self.standby or "现场回话" in self.allowed
                                     or self.web or self.web_paused))):
            raise ValueError
        for seq, universe in ((self.allowed, FEATURES), (self.paused, FEATURES)):
            if (type(seq) is not tuple or any(k not in universe for k in seq)
                    or len(set(seq)) != len(seq)):
                raise ValueError
        if (type(self.privacy) is not bool or type(self.standby) is not bool
                or type(self.standby_paused) is not bool or type(self.web) is not bool
                or type(self.web_paused) is not bool):
            raise ValueError
        if self.standby_paused and not self.standby:
            raise ValueError
        if self.web_paused and not self.web:
            raise ValueError
        if not set(self.paused).issubset(self.allowed):
            raise ValueError
        # Two-way talk needs the phone-to-site direction; site reply is not a standalone session.
        if "现场回话" in self.allowed and "喊话" not in self.allowed:
            raise ValueError


class Access:
    """Atomic private file, independent of the app package and login secrets."""
    def __init__(self, home, config):
        self.path = home / "access.json"
        binding = [config[k] for k in ("source_id", "app_id", "tenant_key", "chat_id", "open_id")]
        self.binding = sha256(json.dumps(binding).encode()).hexdigest()
        self.error = ""
        try:
            self.policy = self.load()
        except (OSError, ValueError, TypeError, KeyError):
            self.policy = Policy(privacy=True)
            self.error = "授权无效，请在本机重新设置"

    @property
    def migrated(self):
        return self.policy.legacy

    def load(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return Policy()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 2048
                or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise ValueError
        data = decode_payload(self.path.read_bytes())
        if data.get("binding") != self.binding or data.get("version") not in VERSIONS:
            raise ValueError
        version = data["version"]
        if version == "edge-access-1":
            if data.keys() != ACCESS_1_KEYS:
                raise ValueError
            allowed, paused, privacy = data["allowed"], data["paused"], data["privacy"]
            if not isinstance(allowed, list) or not isinstance(paused, list):
                raise ValueError
            if any(k not in LEGACY_FEATURES for k in allowed + paused):
                raise ValueError
            # 0.3.1 tied 喊话 to 连线: keep a paused 连线's implied 喊话 pause so
            # migration never turns voice on for an old installation.
            if "喊话" in allowed and "连线" in paused and "喊话" not in paused:
                paused = list(paused) + ["喊话"]
            return Policy(tuple(allowed), tuple(paused), privacy, legacy=True)
        if data.keys() != (ACCESS_2_KEYS if version == "edge-access-2" else ACCESS_3_KEYS):
            raise ValueError
        for key in ("allowed", "paused"):
            if not isinstance(data[key], list):
                raise ValueError
        if version == "edge-access-2":
            # Old grants do not widen the new web entry.
            return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"],
                          data["standby"], data["standby_paused"], web=False, web_paused=False)
        return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"],
                      data["standby"], data["standby_paused"],
                      web=data["web"], web_paused=data["web_paused"])

    def save(self, policy):
        data = asdict(policy)
        legacy = data.pop("legacy")
        if legacy:
            del data["standby"], data["standby_paused"], data["web"], data["web_paused"]
        data.update(version="edge-access-1" if legacy else "edge-access-3", binding=self.binding)
        tmp = None
        try:
            with NamedTemporaryFile("w", encoding="utf8", dir=self.path.parent, delete=False) as f:
                tmp = Path(f.name)
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError:
            self.error = "保存失败，重启前请检查授权"
            self.policy = Policy(privacy=True)
            return False
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        self.policy = policy
        self.error = ""
        return True
