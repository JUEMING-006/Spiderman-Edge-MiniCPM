"""Offline MaixCAM2 build input. No microphones, user data or MAP calls.

Run build() with the application stopped and the board's full NPU available.
The caller controls the NPU lease. Never run the generator on app startup.
"""
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PHRASES = {
    "ack": "我在，请说。",
    "timeout": "没听清，请再叫我。",
    "unknown": "你可以问我设备状态，或者最近的异常。",
    "dismiss": "好的。",
    "day": "目前只能查最近十分钟的记录。",
    "unavailable": "暂时无法核对，请查看飞书。",
    "disarmed": "目前未设防，相机已关闭。",
    "armed": "正在值守。",
    "recent": "最近十分钟的异常和变化记录，",
    "none": "最近十分钟没有新增异常记录。",
    "people_recent": "本次启动后，近十分钟的人员变化记录，",
    "people_none": "本次启动后，近十分钟没有人员变化记录。",
    "people_off": "人员检测未就绪，无法确认现在有几个人。",
    "people": "画面中检测到有人，身份未确认。",
    "empty": "当前画面没有检出人员。",
    "hazard_off": "烟火检测未就绪，无法判断现场风险。",
    "hazard": "有疑似烟火线索，请到现场核实。",
    "clear": "当前没有检出烟火候选，仍需现场核实。",
    "fire": "最近一条是疑似火焰。",
    "smoke": "最近一条是疑似烟雾。",
    "person": "最近一条是人员变化。",
    "more": "最近一次人数增加。",
    "less": "最近一次人数减少。",
    "cover": "最近一条是疑似遮挡。",
    "up": "最近一次光线变亮。",
    "down": "最近一次光线变暗。",
    "verify": "请核实。",
    "no_inspection": "还没有巡检记录。",
    "inspection": "有巡检记录，详情请查看飞书。",
    "many": "超过十条。",
    **{"n" + str(i): "有" + n + "条。" for i, n in enumerate("一两三四五六七八九十", 1)},
}


def master(pcm):
    """Build-time EQ and level matching for the small 16 kHz speaker."""
    import numpy as np
    x = np.frombuffer(pcm, dtype="<i2").astype(float) / 32768
    if not 3000 < len(x) <= 90000 or np.max(np.abs(x)) < .01:
        raise ValueError("invalid synthesized prompt")
    # Remove rumble, retain vowels and give consonants a modest presence lift.
    n = len(x) + 2048
    f = np.fft.rfftfreq(n, 1/16000)
    db = np.interp(f, [0, 60, 115, 190, 450, 1100, 2200, 3400, 5200, 7500, 8000],
                   [-60, -24, -8, -2, -1, 0, 1.8, 2.2, .6, -5, -12])
    x = np.fft.irfft(np.fft.rfft(x, n) * 10**(db/20), n)[:len(x)]
    # Match the active 20 ms frames, leaving pauses and low-level tails alone.
    # A smooth knee near the peak avoids hard clipping at the DAC.
    target = 10**(-16.5/20)
    gain = 1.
    for _ in range(5):
        y = x*gain
        over = np.abs(y) > .60
        y[over] = np.sign(y[over]) * (.60 + .26*np.tanh((np.abs(y[over])-.60)/.26))
        power = np.mean(y[:len(y)//320*320].reshape(-1,320)**2, axis=1)
        active = power[power >= power.max()*.01]
        gain = min(6., gain*target/np.sqrt(active.mean()))
    return np.rint(y*32768).astype("<i2").tobytes()


def build():
    import numpy as np
    from maix import nn
    model = nn.MeloTTS(model="/root/models/melotts/melotts-zh.mud",
                       speed=1.0, language="zh")
    buf = BytesIO()
    with ZipFile(buf, "w") as bank:
        for key, phrase in PHRASES.items():
            pcm = model.infer(phrase, output_pcm=True)
            raw = np.frombuffer(pcm, dtype="<i2").astype(float)
            # Low pass before converting the 44.1 kHz Mono output to 16 kHz.
            x = np.arange(-23, 24)
            taps = np.sinc(x * .31) * np.hamming(len(x))
            filtered = np.convolve(raw, taps / taps.sum(), mode="same")
            data = np.interp(np.arange(0, len(raw), 44100/16000), np.arange(len(raw)), filtered)
            indices = np.flatnonzero(np.abs(data) > 100)
            data = data[max(0, indices[0]-800):indices[-1]+1440]
            data *= min(3., 26500 / np.max(np.abs(data)))
            if not 3000 < len(data) <= 90000:
                raise ValueError(key)
            bank.writestr(ZipInfo(key), master(data.astype("<i2").tobytes()),
                          compress_type=ZIP_DEFLATED)
    return buf.getvalue()
