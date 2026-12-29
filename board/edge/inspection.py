"""Private chat, explicit consent, fresh still, then one bounded MAP observation."""
from dataclasses import dataclass
import secrets
import threading
import time

from spiderman.agent.minicpm import VisualReplyError

if __package__:
    from .camera_quality import PHOTO
    from .map_session import MODEL
else:
    from camera_quality import PHOTO
    from map_session import MODEL


ACTIONS = {"智能巡检", "重新巡检", "取消巡检"}
ADVICE = {
    "整体昏暗": "先检查镜头是否被挡，再核对照明。",
    "疑似遮挡": "检查镜头前方，移除遮挡后复拍。",
    "有明显高亮区域": "核对光源和曝光，换角度复拍。",
    "疑似反光": "调整机位，避开反光面后复拍。",
    "可见发光屏幕": "请人工核对屏幕是否需要关闭。",
    "有火焰状区域": "仅为视觉线索，请立即人工核实。",
    "有烟雾状区域": "仅为视觉线索，请立即人工核实。",
    "静物轮廓可辨": "请人工核对现场，单张图不能排除风险。",
    "单张画面无法判断": "保持待核实，请检查机位与照明。",
}


def is_inspection(text):
    return text in ACTIONS or text.startswith("确认巡检 ")


@dataclass(frozen=True)
class Observation:
    source: str
    task: str
    evidence: str
    observed: int
    finding: str
    light: int
    hazards: tuple


def report(item, prior, elapsed):
    hazard = "、".join(item.hazards) or "未检出烟火候选"
    stamp = time.strftime("%H:%M:%S", time.gmtime(item.observed/1000+8*3600))
    title = ("复查对照" if prior else "智能巡检") + " · " + item.task[:8]
    lines = [title + " · " + stamp + " 北京时间",
             f"板端 · 未检出人员，亮度 {item.light}/255，{hazard}",
             f"{MODEL} · {item.finding} · {elapsed:.2f} 秒"]
    advice = ADVICE[item.finding]
    if prior:
        lines.append(f"上次 {prior.task[:8]} · {prior.finding} · 亮度 {prior.light}/255")
        if (prior.finding in ("整体昏暗", "疑似遮挡") and item.finding == "静物轮廓可辨"
                and not prior.hazards and not item.hazards):
            advice = "新图中静物可辨，请人工确认视野是否恢复。"
        elif item.finding == prior.finding:
            advice = "两次观察相同。" + advice
        else:
            advice = "观察有变化，仍待核实。" + advice
    if item.hazards or (prior and prior.hazards):
        advice = "存在烟火候选，须人工核实，不能依据单帧解除提醒。"
    lines.append("建议 · " + advice)
    if not prior:
        lines.append("处理后发送「重新巡检」，用新照片对照。")
    return "\n".join(lines)


class Inspection:
    def __init__(self, model, monotonic=time.monotonic):
        self.model, self.clock = model, monotonic
        self.pending = self.last = self.worker = self.job = None
        self.revision = 0

    def cancel(self):
        if self.pending or self.last or self.job:
            self.revision += 1
        self.pending = self.last = self.job = None

    def busy(self):
        return self.job is not None or bool(self.worker and self.worker.is_alive())

    def ready(self, m):
        return bool(not m._official_voice_busy() and m.access and m._photo_allowed()
                    and m._web_online()
                    and m.watch is None and m.live is None and m.request is None and not m._web_view)

    def prompt(self, m, summary, prior, at, seconds=90):
        self.revision += 1
        code = f"{secrets.randbelow(1000000):06d}"
        deadline = self.clock()+seconds
        self.pending = (code, deadline, at, prior)
        notice = ("\n仅限获准的无人静物。确认后拍摄并上传一张新图至面壁 MAP，可能计费。"
                  f"请在 {seconds} 秒内确认。")
        if m.menu:
            action = "确认复拍并分析" if prior else "确认拍摄并分析"
            m.inspection_card(summary + notice, (action, "取消巡检", "状态"), code, deadline)
        else:
            m.send(summary + notice + f"\n同意请发「确认巡检 {code}」，放弃请发「取消巡检」。")

    def command(self, m, text, now, at):
        if text == "取消巡检":
            self.cancel()
            m.send("巡检已取消，已发出的请求不能撤回。")
            return
        if self.busy():
            m.send("上一轮巡检正在处理，请稍候。")
            return
        if m._official_voice_busy():
            self.pending = None
            m.send("官方语音运行中，请先结束对话。")
            return
        if not self.ready(m):
            self.pending = None
            m.send("请先撤防并结束查看、通话，确认设备已允许「待机使用」和「回图」。")
            return
        if text in ("智能巡检", "重新巡检"):
            self.pending = None
            prior = self.last if text == "重新巡检" else None
            if text == "重新巡检" and (not prior or prior.source != m.source
                                      or not 0 < now-prior.observed <= 600000):
                m.send("没有十分钟内的同设备巡检，请先发送「智能巡检」。")
                return
            try:
                left = self.model.check()
            except Exception:
                m.send("巡检未配置有效的 MAP 临时密钥（或旧会话已失效），请在板端重新配置。未拍照。")
                return
            target = "，对照 " + prior.task[:8] if prior else ""
            remaining = "" if left is None else f" · 旧版授权余 {left} 次"
            self.prompt(m, text+target+remaining, prior, at)
            return
        pending, self.pending = self.pending, None
        self.revision += 1
        if (not pending or self.clock() >= pending[1] or at <= pending[2]
                or (pending[3] and not 0 < now - pending[3].observed <= 600000)
                or text != "确认巡检 " + pending[0]):
            m.send("确认已失效或不匹配，未拍照。请重新申请。")
            return
        self.job = dict(prior=pending[3], start=now, grant=m.policy_version, epoch=m.epoch,
                        deadline=self.clock()+5, phase="capture")
        m.send("已确认，正在采集新画面。")

    def _capture(self, m, job, clock):
        m.request_epoch, m.request_grant = job["epoch"], job["grant"]
        try:
            m._open_camera(PHOTO)
            sample = m._read_camera(PHOTO)
        except Exception:
            return "取景失败，请检查设备占用。"
        finally:
            if m.owner is not None:
                m._close_camera()
        if m.fault or m.owner is not None or m.lease_owner is not None:
            return "无法确认相机已释放。"
        reason = m._photo_reason(sample, job["start"], clock(), getattr(sample,"boxes",()), False)
        if reason:
            return reason
        frame, prior = sample.frame, job["prior"]
        if not frame.task_id or not frame.evidence_id or (prior and (
                prior.source != frame.source_id or frame.task_id == prior.task
                or frame.evidence_id == prior.evidence or frame.observed_at_ms <= prior.observed)):
            return "新图来源或时间不符。"
        if not self.ready(m) or self.clock() >= job["deadline"]:
            return "授权变化或采集超时。"
        hazards = tuple(label for kind,label in (("fire","疑似火焰"),("smoke","疑似烟雾"))
                        if kind in sample.hazards)
        job.update(phase="analysis", observed=frame.observed_at_ms,
                   began=self.clock(), deadline=self.clock()+15)

        def valid():
            return (self.job is job and m.epoch == job["epoch"] and m.policy_version == job["grant"]
                    and self.ready(m) and self.clock() < job["deadline"]
                    and 0 <= clock()-frame.observed_at_ms < 2000)

        def analyze():
            try:
                if not valid():
                    raise TimeoutError
                finding = self.model.inspect(sample.jpeg, valid)
                if finding not in ADVICE:
                    raise ValueError
                job["result"] = Observation(frame.source_id, frame.task_id, frame.evidence_id,
                                            frame.observed_at_ms, finding, round(sample.mean), hazards)
            except PermissionError:
                job["error"] = "请检查个人 MAP 密钥和模型权限。"
            except TimeoutError:
                job["error"] = "取图或模型请求超时。"
            except VisualReplyError as exc:
                job["error"] = str(exc) + "。"
            except ValueError:
                job["error"] = "服务响应解码或本地参数校验失败。"
            except Exception:
                job["error"] = "模型服务请求失败，请检查网络或模型账户状态。"
        self.worker = threading.Thread(target=analyze, daemon=True)
        self.worker.start()

    def step(self, m, clock):
        job = self.job
        if not job:
            return
        if not self.ready(m) or job["grant"] != m.policy_version or job["epoch"] != m.epoch:
            self.cancel()
            return
        if job["phase"] == "capture":
            if clock() <= job["start"] and self.clock() < job["deadline"]:
                return
            try:
                error = "采集超时" if self.clock() >= job["deadline"] else self._capture(m, job, clock)
            except Exception:
                error = "取图或校验失败"
            if error:
                self.job = None
                m.send("巡检未上传 · " + error)
            return
        if self.clock() >= job["deadline"] or not 0 <= clock()-job["observed"] < 17000:
            self.job = None
            m.send("结果过期，仍待核实。未自动重试。")
            return
        if self.worker.is_alive():
            return
        self.job = None
        if "result" not in job:
            m.send("巡检待核实 · " + job.get("error", "未取得观察。") + "未自动重试。")
            return
        self.last = job["result"]
        summary = report(self.last, job["prior"], self.clock()-job["began"])
        if not m.menu:
            m.send(summary)
            return
        summary = summary.removesuffix("\n处理后发送「重新巡检」，用新照片对照。")
        try:
            left = self.model.check()
        except Exception:
            left = 0
        if left is None or left:
            remaining = "" if left is None else f" · 旧版授权余 {left} 次"
            self.prompt(m, summary+"\n\n处理后可直接复拍"+remaining, self.last, job["start"])
        else:
            m.inspection_card(summary+"\n旧版临时授权次数已用完，请在本机重新配置。", ("状态",))
