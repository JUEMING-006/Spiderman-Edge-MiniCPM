# Windows USB 直连与重启验证步骤

**重启验收尚未执行。** 以下步骤供单台已授权电脑的独立试验使用。试验需要松果独立供电，不更换正式应用，不开启摄像头、麦克风或飞书连接。记录仅保存在板端私有目录和管理电脑的 `.spiderman/windows/usb-trial`。

## 先核对接入环境

1. 确认管理电脑就是目标电脑，已经通过项目配置固定松果 USB SSH 主机密钥。核实 Windows 到松果的路由确实经过 USB 网卡，确认板端回程使用相同链路。两端校时，保证重启时松果不断电。
2. 由设备管理员核对 [Windows 直查前提](windows-direct.md)。WinRM 服务需在重启后启动。HTTPS 监听只选本机 USB IPv4，证书包含该 IP。防火墙必须实际生效，仅允许来自松果 USB 地址、到本机 USB 地址的受限流量。不能仅按“公用”或“专用”网络类别授权。动态分配地址如有变化，应停下来重新核对。
3. 运行 `python -m tools.windows_usb_trial prepare`。通过固定 SSH 接入，在松果 `/root/.spiderman-edge/windows-usb-trial/code` 写入四个已指定模块，独立生成证书，私钥留在板端。若已经完成生成，仅需重新获取公钥可运行 `python -m tools.windows_usb_trial identity`。
4. 核对私有目录内 `client.pem` 及 `pending.json` 中的 SHA256 指纹。由管理员按[授权说明](windows-direct.md)办理限定的客户端证书映射，服务器公钥输出到同一目录的 `server.pem`。执行 `python -m tools.windows_usb_trial bind` 从板端试读。绑定后凭据保存在松果私有设备目录，正式应用文件保持原样。

## 排查首次试读

- 若 TLS 1.3 握手成功但 WinRM 返回空 HTTP 503，核对板端 Python 与 OpenSSL 是否支持[握手后客户端认证](https://docs.python.org/3/library/ssl.html#ssl.SSLContext.post_handshake_auth)。探针已在可用时启用该功能。503 只表示本次服务不可用，不能据此断言证书无效。保留服务器证书固定、主机名校验和客户端证书认证。
- 若另外三项有效而 CPU 为空，核对专用账户的[性能计数器读取权限](https://learn.microsoft.com/en-us/windows/win32/perfctrs/restricting-access-to-performance-extension--dlls)。本次使用 Windows 内置的“性能监视器用户”组。该组可读取多种性能计数器，权限范围大于 CPU 一项。变更后需重新建立登录会话。本次在确认没有其他连接后重启 WinRM 服务，再用原查询验证。撤销时一并移除本次增加的组成员关系。

## 重启前后如何区分缓存和新查询

- 确认没有运行 `Connect.cmd` 或项目采集代理。在本机执行 `python -m tools.windows_reboot start`。命令只为松果启动一个独立于 SSH 的限时进程。它每次主动检查后等待 20 秒，持续约 20 分钟，设备移除后停止。电脑端不创建任务计划、服务或开机脚本。
- 第一条板端记录须包含 CPU、内存、系统盘和启动时间，并与本机原生启动时间一致。**只有看到基线保存成功的提示才可手动重启。** 请先保存工作，选择 Windows 的“重启”，不要仅休眠或退出登录。
- 电脑重启后先不要运行项目程序。等待 USB 网络和系统服务恢复，再等待至少 90 秒。在观察时段内回到项目执行 `python -m tools.windows_reboot verify`。该命令只核对本机启动时间、WinRM 与代理状态，读取既有板端记录，不触发新查询。
- 验收要求同一轮记录的基线未变化，Windows 启动时间已前进。松果在新系统启动后、电脑端核验开始至少 10 秒前，已有两次间隔至少 15 秒的成功查询，四项有效，启动时间与 Windows 相差不超过 2 秒。失败重试所附缓存、旧启动时间、只成功一次或缺项均不能通过。
- 电脑端进程检查只覆盖开始和结束两个时点。仍需现场确认没有启动代理，核对 Windows 只读权限、两端时间、实际读数及防火墙限制。观察进程结束不会撤销已保留配对。撤销需先在 Windows 取消映射、清理专属证书信任，再由板端按绑定编号移除对应身份。
