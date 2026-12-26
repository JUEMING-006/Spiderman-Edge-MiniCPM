# 从板端到手机

独立应用以松果 CAM 为采集和执行端。主循环管理相机、触屏、现场授权及任务切换。飞书长连接负责接收命令和发送结果。本机演练、桌面工具和安卓客户端属于可选入口。

| 模块 | 责任与代码 |
| --- | --- |
| 硬件与应用 | [程序入口](../board/edge/main.py) 装配设备、凭据、模型及通知适配器。[主循环](../board/edge/service.py) 负责取景、动作执行、互斥和恢复 |
| 检测 | [NPU 检测器](../board/edge/detectors.py) 处理原始帧。[相机采样](../board/edge/camera_watch.py) 分开记录检测分数与颜色指标，颜色只用于过滤已有火焰候选。[值守规则](../spiderman/app/watch.py) 确认持续变化 |
| 事件 | [自动事件](../board/edge/auto_events.py) 管理告警、图像、投递、复拍与人工状态。[本地档案](../board/edge/incident_archive.py) 记录短暂烟火线索和前后对照 |
| 模型 | [MAP 会话](../board/edge/map_session.py) 控制请求与回退。[MiniCPM 适配器](../spiderman/agent/minicpm.py) 校验模型输出。[命令路由](../board/edge/command_agent.py) 只接受已定义动作 |
| 用户操作 | [卡片](../spiderman/notifications/watch_card.py)（`event-v1` / `edge-v3` / `history-v1`）、[私网页面](../board/edge/lan_demo.html)、[播报](../board/edge/announcer.py) 和 [触屏](../board/edge/panel.py) |
| 设备安全 | [板端控制台](../board/edge/security_console.py) 管理电脑身份、订阅和原卡更新。[局域网代理](../spiderman/security/lan/agent.py) 只读采集本机资源、网关、监听端口和连接数。[规则与智能体适配](../spiderman/security/rules.py) 生成 `security-v1` 事件并接入现有 `Agent.observe()` |
| 权限 | [长期权限](../board/edge/permissions.py) 与 [自动策略](../board/edge/auto_grants.py) 独立维护，所有外发动作均受当前现场许可约束 |

## 两条时间线

**告警与处置。** 候选出现通常要连续至少 3 帧且跨度达 450 毫秒。普通人员、光线、遮挡文字按组冷却 15 秒。火焰与烟雾提示不受该冷却限制。符合条件的火焰事件可走自动回图和模型通道。启动模型时先排入卡片，释放相机，等待结果后按策略播报并尝试恢复取景。取景暂停期间有监测空档。恢复失败需明确检查设备。

**本地回看。** 允许留图时，事前缓存覆盖最近 2 秒，最多 4 帧、2 MiB。首次候选绑定真实采集时刻及证据编号。短暂线索未达到告警条件也可记录。候选消退后观察 5 秒再按条件得到恢复帧，标注对比是否可靠。缺帧、未完成校准或检测器异常可能使对比无效。幕后写入使用有界队列，空间不足时可能缺图。

## 接口边界

[共享消息 v0.1](../spiderman/protocol/v0.1.schema.json) 定义跨模块任务与观察。板端档案和卡片各自有版本与绑定校验。平台接收、手机实收、人工接手、复查和人工确认是不同状态。模型只能返回候选，不能直接写设备配置或结案。历史记录不充当新拍照片。

设备安全报告使用独立的 `security-v1` 契约，电脑身份、心跳、检查指令和报告由 `lan-security-v1` 约束。板端与电脑先通过 UDP 专用发现消息定位，再以 HTTPS 证书指纹完成双向确认。首次身份由两端人工核对，后续复用设备令牌。采集失败、超时和缺基线都保留为 `unknown`，不能解释成正常或入侵。自动封禁、防火墙修改、任意命令和外部网段扫描不属于当前接口。MiniCPM 只解释脱敏摘要，不能创建或清除事件。详见[设备安全控制台](security-feishu-center.md)。

## 触控、语音和录像

[桌宠](../board/edge/pet_panel.py)复用原面板授权。独立进程运行关键词检测，主循环在短句识别前释放视觉资源。语音和文字查询复用[只读问答](../board/edge/wake_assistant.py)。[语音接口](../spiderman/agent/voice.py)预留全模态扩展，当前未启用全双工或 MiniCPM-o。[录像控制器](../board/edge/recording.py)检查绑定、权限、超时和文件状态，[编码后端](../board/edge/recording_backend.py)持有采集资源。录像暂停实时预览。
