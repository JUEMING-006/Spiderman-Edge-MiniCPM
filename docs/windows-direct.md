# 松果主动检查 Windows

在已绑定的飞书私聊打开「设备安全」，选中 Windows 直查设备后点「检查」。松果向这台电脑发起 HTTPS 查询，读取 Windows 本机名称、CPU 负载、物理内存占用、系统盘占用和最近启动时间。列表和详情只读缓存。每台电脑独立授权。同名电脑在卡片上用简短序号区分。电脑无需启动 `Connect.cmd`、运行 Python 或安装本项目后台服务。

**接入条件**　Windows 必须能提供经授权的原生管理接口。首次配置需要管理员和已核验的松果 SSH 连接。普通新电脑仅连接 Wi-Fi 或经过旧版「添加」仍无法直查。本版提供已有受限 WinRM HTTPS 环境的证书配对工具，未自动搭建 Windows 远程管理环境。状态为开发验证，尚未在两台实体电脑上验收。

## 配对前请管理员核对

- 松果已安装支持 Windows 直查的独立应用，板端有 OpenSSL 命令行和正确的时钟。两端使用可信私网和固定地址或 DHCP 保留地址。目标为单个 RFC 1918 IPv4，端口为 5986，路径为 `/wsman`。
- Windows 在重启后提供 [WinRM HTTPS](https://learn.microsoft.com/en-us/troubleshoot/windows-client/system-management-components/configure-winrm-for-https)。服务器证书由可信机构签发，具有 Server Authentication 用途、匹配计算机名称，并在 SAN 中包含待绑定的 IP 地址。管理员检查所有监听器和防火墙规则，仅允许指定松果来源访问此入口，禁止通配入站。不要为此打开 Basic、明文传输、通用 PowerShell 远程执行或通配信任。
- 管理员已允许 [WinRM 客户端证书认证](https://learn.microsoft.com/en-us/windows/win32/winrm/authentication-for-remote-connections)。为该设备准备独立的非管理员本地账户，仅允许通过 WMI 插件读取 `root/cimv2`，核实命名空间读取和远程启用权限。不要授予方法执行、写入权限或登录管理终端的权限。系统策略可能授予额外权限，务必检查有效权限。客户端固定查询的指标和主机名字段不代表 Windows 把该账户的权限限制到了这些字段。
- 配对使用每台电脑独有的自签客户端证书，期限 365 天。Windows 需要信任该证书并把它映射到上述本地账户。映射凭据由 Windows 管理。导入本机根信任存储是系统级变更，应先核对指纹、用途与本机策略。禁止向飞书、代码仓库或模型提交凭据。若组织禁止此类信任变更，请停止配对。参阅[客户端证书、UPN 与映射说明](https://docs.ansible.com/ansible/latest/os_guide/windows_winrm_certificate.html)。

## 每台电脑仅首次执行

在已有项目环境和松果 SSH 主机密钥绑定的管理电脑上运行以下命令。可用同一台管理电脑为多个目标办理授权。每台目标从头执行一次，使用独立的配对编号。

```powershell
python -m tools.windows_pair prepare
```

松果生成私钥并留在板端，仅返回客户端公钥证书、配对编号和 SHA256 指纹。把公钥证书与 [Windows 授权工具](../tools/WindowsReadOnly.ps1) 送至目标 Windows，在受信的另一条渠道核对指纹。以下是管理员 Windows PowerShell 5.1 模板。请将示例值替换为实际值，保留公钥文件与指纹供撤销使用。账户密码只在本机凭据窗口输入。服务器证书输出路径须为新文件。脚本要求确认信任时，请再次核对指纹和专用账户。

```powershell
$client = '.\0123456789abcdef.pem'
$fingerprint = '<管理电脑显示的完整 SHA256>'
.\WindowsReadOnly.ps1 -Action Grant -ClientCert $client -Fingerprint $fingerprint -UserName 'DedicatedReader' -ServerCert '.\server.pem'
```

把导出的服务器公钥证书经可信渠道带回管理电脑，按本次编号和目标地址试读。示例地址和编号为合成数据。正式设备资料留在 `.spiderman` 目录。

```powershell
python -m tools.windows_pair bind 0123456789abcdef --label '工作室一号' --host 192.168.123.45 --server .\.spiderman\windows\server.pem
```

只有试读返回可用指标才保存绑定。试读用于验证接入，首次展示数据需在飞书点「检查」。完成后可关闭管理电脑上的工具。Windows 继续运行系统自带 WinRM。列表里旧版「添加」仍供 [Connect.cmd 主动上报](security-feishu-center.md) 使用，已有上报身份与直查记录分别保留。

## 使用与撤销

- 松果通过 [WinRM WMI](https://learn.microsoft.com/en-us/windows/win32/winrm/windows-remote-management-and-wmi) 查询处理器、操作系统和本地磁盘。P7.3 从操作系统查询的 `CSName` 同时获取主机名。缺失时保留已知名称。卡片优先显示 Windows 主机名，未取得主机名时使用「电脑 1」等简单序号。卡片时间来自松果，启动时间来自 Windows。采样失败时仅展示历史数据或未知状态，无法联系不能推断关机。直查不提供端口基线、自动订阅、模型分析、远程命令、关机或断电。小巡的电脑历史工具仍仅读原有上报数据库。
- 证书更新或过期、电脑重装、地址或账户变化时核对身份并重新配对。授权失败请先查证书映射、服务、只读权限和两端时间。不要关闭证书校验。若首次绑定过程中止，用 `python -m tools.windows_pair cancel 0123456789abcdef` 清理松果待配对密钥。
- **完整撤销需要两端操作。** 先在目标电脑用下方 Revoke 命令撤销精确的 WinRM 映射。该命令保留证书存储中的信任。管理员须核对证书指纹，确认没有其他用途后，在本地计算机的 TrustedPeople 和 Root 中分别清理本次添加的证书。再在飞书核对名称后点「移除」并确认，删除松果上的凭据和缓存。若松果遗失，先从电脑侧撤销。由管理员单独停用不再使用的专用账户，清理专属防火墙规则并复核其他服务的依赖。

```powershell
.\WindowsReadOnly.ps1 -Action Revoke -ClientCert $client -Fingerprint $fingerprint
```

## 更新和回退

P7.3 继续读写 P7.2 后期使用的 `windows-device-2`，读取旧记录后在下次保存时迁移。退出应用并做私有备份后，使用本版更新工具回退至支持当前记录格式的安装包。工具在替换前检查兼容性。已有第二版记录时，不能使用只认识第一版记录的旧包。请勿直接覆盖应用目录或恢复曾撤销的身份。

## 验收范围

[回环测试](../tests/test_windows_pair.py)使用临时证书和合成 WS-Man 应答，测试真实双向 TLS、试读、重载、重新采样、拒绝访问和移除。不会启动 Windows 服务。

研发版 P7.3 在一台通过 USB 直连的 Windows 电脑上完成了手机飞书验收。用户确认卡片显示与操作正常，板端一次查询约 1.36 秒，取得 CPU、内存、系统盘和启动时间。刷新和返回列表后，检查时间未变化。该次耗时仅供参考。多台实体电脑、独立撤销、休眠恢复和 [Windows 重启后的复查](windows-usb-trial.md)仍待现场验证。
