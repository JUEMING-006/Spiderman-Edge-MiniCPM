<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/branding/logo-dark.svg">
  <img src="assets/branding/logo-light.svg" alt="Spiderman-Edge" width="440">
</picture>

# 工作室巡隙智检

**松果 CAM × MiniCPM × 飞书** · MiniCPM 火种计划 S2 智能硬件赛道

[English](README_EN.md) · [上手指南](docs/installation.md) · [实测与复现](docs/evaluation.md) · [模型贡献](docs/minicpm.md) · [隐私与局限](docs/privacy.md)

工作室关门后，摄像头发现一片像火焰的亮光。等负责人打开手机，画面可能已经恢复正常。Spiderman-Edge 在松果 CAM 上保留异常前后的线索，按授权请 MiniCPM-V 判断画面里有哪些可见依据，再让负责人从飞书核对现场。

**设备独立运行。** 完成安装后，用手机和松果 CAM 即可值守。飞书与云端模型需要互联网。可选的视频与喊话使用同一受控私网，无需电脑中转。

**在现场问小巡。** 回到工作室，轻点屏幕上的蓝鲸龙，或说「你好，小巡」。听到提示后问「最近有什么异常吗？」小巡从最近十分钟的记录里整理简报，板端播音，飞书显示详情。语音需单独开启，限飞书在线、未设防且无其他媒体占用时使用。常见问法在本地匹配，模糊问法可交给 MiniCPM5-1B 选择查询意图。[复现语音问答与查看记录](docs/xiaoxun.md)

**飞书内实时查看。** 未设防时可在现场页选择流畅 640×480、高清 1280×720 或超清 1920×1080。当前 MaixPy 固件的 1080P 输出改用 `FMT_YVU420SP`，完整 YUV 帧直接编码为 1920×1080 JPEG，人员和烟火模型使用降采样后的 RGB888 输入。切换画质时板端先释放旧相机，再等待新规格首帧，晚到的旧规格画面不会显示。值守期间固定高清画面，避免重新打开相机打断监测。相机初始化失败会显示实际启动错误，不再一律提示设备占用。

**带声短片与现场音频（实验）。** 用户可在待机查看页主动选择 15、30 或 60 秒录像，校验通过后发送到绑定私聊。预览会在录像时暂停。网页收听与喊话互斥，实测出现过断续、无法起讲和录音噪声。[权限、操作和已知限制](docs/xiaoxun.md#现场音频与录像)

**设备安全状态。** 飞书私聊的「状态 → 设备安全」可在原卡添加和管理同一可信 Wi-Fi 内的电脑。电脑双击 [Connect.cmd](Connect.cmd)，按两端名称确认后复用设备身份。板端展示 CPU、内存、系统盘、网关、监听端口、TCP 连接数和服务可达性，由确定性规则生成事件，再通过现有 `Agent.observe()` 接口交给自建 Python 智能体框架。只有用户点击「分析」时才把脱敏摘要交给 MiniCPM 文本接口解释，可能计费。监测严格只读，不自动封禁、不改防火墙、不扫描外部网络。局域网发现消息没有鉴权，只应在受控私网演示。详见[飞书设备安全控制台](docs/security-feishu-center.md)与[轻量安全监测](docs/security-monitor.md)。

**在桌宠上问小巡。** 点按「点按对话」，问「工作室现在该先核对什么？」官方 MiniCPM-O5 可查询当前值守状态、近期异常、烟火留证和电脑最近一份报告。遮挡发生后两分钟内开启对话，首句可提醒核实。现场点按才建立官方会话，语音和脱敏摘要会送往官方服务，可能消耗额度。详见[纯语音入口](docs/models/o5-integration.md)和[综合查询](docs/models/o5-coordination.md)。

## 从第一帧到复核

| 现场发生了什么 | 系统怎样处理 |
| --- | --- |
| 人数变化或镜头被遮挡 | 板端发送文字提醒。检测不确定时保留未知状态 |
| 烟火候选只闪过一瞬 | 启用本地留证后记录短暂线索，标明尚未确认 |
| 疑似火焰持续出现 | 先发事件预警。检查人员、时效和授权后才可发图或请求模型分析 |
| 画面里有一块显示器 | MiniCPM-V 核对屏幕、边框等可见线索。证据不足时保留「无法判断」 |
| 异常消退 | 按授权取同源新帧对照。负责人核实，模型不能自动清除预警 |

## 系统如何工作

```mermaid
flowchart LR
    A[松果 CAM 实时取景] --> B[板端 NPU 与画面指标]
    B --> C[候选确认与事件编号]
    B --> D[可选本地留证]
    C --> E[飞书事件卡]
    C --> F{可上传新图吗}
    F -->|通过检查| G[释放相机后请求 MiniCPM-V]
    F -->|受限| H[保留文字与原因]
    G -->|模型观察| E
    G --> I[恢复取景并重新校准]
    D --> J[历史与恢复对照]
    E --> K[负责人核实]
    J --> K
```

[板端架构与源码入口](docs/architecture.md) · [飞书配置](docs/feishu-bot.md) · [部署与硬件](docs/hardware.md)

## 快速复现

从仓库根目录运行，使用 Python 3.12–3.14。以下命令只处理合成样例，无需设备、账号或模型密钥。

**Windows PowerShell**

```powershell
git clone https://github.com/JUEMING-006/Spiderman-Edge-MiniCPM.git
Set-Location Spiderman-Edge-MiniCPM
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m spiderman demo
```

**Linux / macOS**

```sh
git clone https://github.com/JUEMING-006/Spiderman-Edge-MiniCPM.git
cd Spiderman-Edge-MiniCPM
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m spiderman demo
```

预期输出含 `"state": "succeeded"`。这一步验证模拟协议。想直接检查值守功能，请运行[事件留证与自动分析测试](docs/evaluation.md)。想在浏览器体验交互，请使用[本机合成演练](docs/installation.md)。

要读取本机真实资源与网络状态，再安装可选安全采集依赖并执行只读检查。`security-lab` 只创建回环连接，事件会明确标记为合成来源。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-security.txt
.\.venv\Scripts\python.exe -m spiderman security-check
.\.venv\Scripts\python.exe -m spiderman security-lab --connections 30
```

## 验证范围

- **真机分项验证**　独立供电下的飞书设防、遮挡提醒与撤防，按需回图，受控私网内的真实视频与早期单向喊话，MiniCPM 静物巡检。B 版现场页已确认浅色布局、飞书底栏隐藏、视频随物品变化和结束后关闭相机。板端安装后的 1080P YUV 链路已直接探测取帧、JPEG 编码、人员与烟火模型输入和相机释放。一次屏幕回放触发的火焰事件记录到平台接收卡片和模型返回。
- **语音与电脑分项实测**　现场已听到点按和语音唤醒后的回答。飞书实机卡片显示过资源超阈值及基线外监听端口。该提示不能证明发生入侵。
- **官方智能体接入实测**　P3 合成只读工具返回的随机数字与官方 O5 实际回答一致，关闭工具后得到失败对照；P4 设备、异常和电脑摘要三项查询通过；P5 飞书、电脑心跳与纯语音共存通过；P5.2 在受控无人静物短测中取得 341 帧、约 2.45 帧/秒并记录一次遮挡状态。早期手动验证见[工具](docs/models/o5-readonly.md)、[后台共存](docs/models/o5-coexist.md)和[相机共存](docs/models/o5-camera.md)。
- **[P6 真机验证](docs/models/o5-online-validation.md)**　在 30 分钟持续值守中完成 5 次官方语音会话，验证了遮挡提示、过期及再次提醒。部分回答有断字。
- **仍需验证**　唤醒进程隔离后的长期误唤醒率、同一版本的完整现场录像、跨场景误报和漏报统计、双模型实机调用与持续运行，以及官方语音的完整性、全天运行和断网重连。详见[实测记录](docs/evaluation.md)。
- **使用边界**　屏幕回放只验证视觉线索。单纯暖色不再触发火焰候选，复杂背景仍可能误判。该原型仅辅助人工核实，不具备消防报警认证。云端推理会暂停取景，可能产生费用。演示网页采用局域网明文 HTTP。

## 开源与许可

本项目包含实时画质切换、设备安全、小巡语音与桌宠、官方 O5 只读查询、实验性现场音频和带声录像。保留原始代码、测试及许可，参赛文档单独维护。见[变更记录](CHANGELOG.md)、[Apache-2.0](LICENSE)、[版权声明](NOTICE)与[第三方许可](THIRD_PARTY_NOTICES.md)。
