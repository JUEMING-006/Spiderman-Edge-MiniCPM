# 轻量设备与网络安全状态监测

该模块提供独立的 `security-v1` 安全域，采集结果可以作为 `Agent.observe(task)` 的结构化观察进入
项目现有 Python 智能体框架。它不依赖松果 CAM、飞书或 MAP 密钥，也不执行自动封禁、端口扫描、
防火墙修改或系统配置变更。

## 当前范围

- 读取本机 CPU、内存、磁盘和运行时间。
- 发现默认网关，使用固定参数的 ICMP 探测确认当前连通性。
- 汇总在线网卡数量、TCP 监听端口和连接数量。
- 对用户显式配置的本机 TCP 服务做短超时连通性检查。
- 使用端口基线识别新增监听端口。
- 在规则层识别高资源占用、网络接口断开、网关不可达、配置服务不可达和新监听端口。
- 通过只绑定 `127.0.0.1` 的有界连接实验验证“疑似连接突增”事件。
- 可选把已经脱敏的规则事件交给 `MiniCPM-V-4.7-1B` 文本接口解释。

采集器不读取浏览器数据、文件内容、键盘、剪贴板、进程命令行、用户名或原始日志。默认不保存
网关地址、远端地址、PID 和原始系统命令输出。默认网关发现会调用系统自带的只读查询工具
（Windows 的 PowerShell `Get-NetRoute`、`route print` 和 `ping`，Linux/macOS 对应的
`ip`、`route` 和 `ping`）；参数固定、禁用 shell 展开，不执行用户输入。

## 安装可选依赖

基础协议和离线规则不依赖第三方采集库。读取真实电脑与网络状态需要：

```powershell
python -m pip install -r requirements-security.txt
```

缺少 `psutil` 时，检查结果会把对应采集器标为 `unknown`，不会当成正常或攻击。

## 运行

```powershell
# 只读检查；首次没有端口基线时只建立报告，不把全部现有端口判为新端口
python -m spiderman security-check

# 用户明确确认当前监听端口可以作为本机基线后保存
python -m spiderman security-check --save-baseline

# 检查一个明确配置的本机服务
python -m spiderman security-check --service studio-api=127.0.0.1:18761

# 只在显式允许后检查非回环地址
python -m spiderman security-check --service router-admin=192.168.1.1:443 --allow-remote

# 使用项目已配置的 MODELBEST_API_KEY 解释脱敏事件；不开启时不会上传
python -m spiderman security-check --explain

# 回环地址、固定上限的实验；事件明确标记 synthetic
python -m spiderman security-lab --connections 30

# 使用现有 v0.1 observation 协议返回只读观察
python -m spiderman security-observe examples/task.json
```

基线默认保存在 `.spiderman/security/baseline.json`，只包含版本、保存时间和监听端口集合。
`--save-baseline` 是显式覆盖操作，普通检查不会修改基线。

## 局域网配对演示

需要从另一台设备查看或触发电脑检查时，可运行[局域网电脑安全代理演示](security-lan-demo.md)。
主控端使用 `lan-control`，目标电脑使用 `lan-agent` 主动连接。代理支持一次性配对、独立设备令牌、
心跳、在线状态、`security.check` 指令、报告回传和撤销。独立松果 CAM 应用可通过原绑定飞书
私聊发送「设备安全」，在卡片中生成配对码、选择多台电脑、立即检查并确认移除设备。板端使用
专用端口 `18770`，不与相机、音频或网页演示共用服务。桌面 `lan-control` 演示使用可信私网
HTTP，板端飞书控制台使用专用发现、HTTPS 和证书指纹确认，两者都不应暴露到公网。

版本化报告格式见
[`security-v1.schema.json`](../spiderman/security/security-v1.schema.json)，最小样例见
[`security-report.json`](../examples/security/security-report.json)。规则生产端会在返回前校验报告，
不合法的事件不会进入现有智能体观察接口。

## 结果解释

- `suspected` 表示规则观察到值得人工核实的现象，不等于已确认攻击。
- `unknown` 表示采集失败、权限不足、超时或信息不足，不能解释为正常。
- 网关连续探测失败可能来自断网、路由变化或 ICMP 策略阻止。
- 新监听端口可能来自正常服务启动或配置变化，应核对对应进程和绑定范围。
- `security-lab` 只验证事件规则和受控回环链路，不代表真实攻击检测准确率。

MiniCPM 只能返回摘要、可能原因、检查步骤和不确定原因。它不能创建事件、修改严重度、清除
预警或返回封禁、隔离和 shell 等执行动作。模型失败时保留本地规则报告。

## 与官方资料的关系

项目当前运行的是自建 Python 智能体框架，没有把 O5/CPM Harness 作为依赖。官方 PineCAM
手册中的 MAP API、自定义 HTTP 工具和 Streamable HTTP MCP 工具契约可作为后续兼容接口参考。
未来可以把只读安全快照暴露为独立工具，但当前没有修改板端 Harness 配置，也不能声称已经
运行在 O5 Harness 上。

## 不在最小版本中

- 真实路由器管理员接口或完整 NetFlow 接入。
- 服务器 SSH、认证日志、端口暴露或进程行为采集。
- 真实漏洞扫描、口令尝试、外部网段扫描或攻击流量。
- 自动封禁、终端隔离、服务暂停和防火墙修改。
- 多轮持续守护、系统自启动和长期事件存储。
