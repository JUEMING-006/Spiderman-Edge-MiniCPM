# 安装与复现

从[首页](../README.md)完成克隆、建虚拟环境和基础安装。下文用已激活的项目环境运行。Windows 未激活时，用 `.\.venv\Scripts\python.exe` 替换各条命令中的 `python`。

在非中文 Windows 终端运行测试前，可执行 `$env:PYTHONUTF8 = "1"`，让 Python 按 UTF-8 处理中文输出。

## 本机合成演练

```sh
python -m pip install -r requirements-test.txt -r requirements-media.txt -r requirements-feishu.txt -r requirements-watch.txt
python -m spiderman.app.center
```

浏览器打开本机演练页。按页面提示从模拟私聊查看合成画面、拍照、处理与复拍，再用 Ctrl+C 停止服务。演练使用本地回环、模拟收件箱与合成媒体，不登录真实账号。若只需验证检测事件，使用[离线用例](evaluation.md)即可。桌面备用入口说明见[电脑值守](watch.md)。

## 松果 CAM 独立应用

本项目验证过的安装路径是 Windows、Git for Windows、Python 3.13 和装有 MaixPy 的 ARM64 松果 CAM。设备需要独立联网。先完成[硬件准备](hardware.md)，再按[飞书配对](feishu-bot.md)绑定一个测试私聊，关闭电脑端长连接与预览，设备留在系统首页。

1. 安装主机依赖，下载板端锁定的 CPython 3.13 依赖。仅适用于上述架构与解释器。
2. 通过安装器传输应用与专用配置。首次安装会以板端私有文件保存用于长连接的应用凭据，需确认设备归属和保存权限。工具会检查来源及已有安装。
3. 部署烟火检测所需的四类文本特征。编码器在独立环境下载，生成特征后回到主环境执行最后一步。

```powershell
python -m pip install -r requirements-camera.txt -r requirements-feishu.txt
python -m pip download --only-binary=:all: --require-hashes --platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 --platform manylinux2014_aarch64 --python-version 3.13 --implementation cp --abi cp313 -r board/edge/requirements.txt -d .spiderman/board-wheels
python -m tools.install_edge --install-with-team-login --include-sdk
python -m venv .spiderman/world-env
.\.spiderman\world-env\Scripts\python.exe -m pip install yolo-world-utils==1.0.2 requests
.\.spiderman\world-env\Scripts\python.exe -m tools.edge_world
python -m tools.install_edge --install-features
```

在板端启动「工作室巡隙智检」。连接后私聊发「状态」，确认处于未设防。先检查自动设置、隐私与音量，再在获准的无人静物场景发「开启值守」。验证一次遮挡提醒后发「关闭值守」。

## 设备安全与电脑代理

飞书私聊的「状态 → 设备安全」用于管理同一可信 Wi-Fi 内的电脑。电脑端还需安装安全采集依赖，然后在项目根目录双击 `Connect.cmd`。首次接入由板端和电脑分别显示名称，两端确认一致后才保存独立设备身份。后续启动复用原身份，不再输入一次性配对码。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-security.txt
.\Connect.cmd
```

发现消息本身没有鉴权，通道只用于受控私网演示。电脑代理只读采集资源、网关、监听端口和连接数，不执行任意命令、不封禁主机、不修改防火墙。详细步骤、身份撤销、原卡收起和多设备升级见[设备安全控制台](security-feishu-center.md)。

## 选装和更新

撤防、停止查看、退出到首页后再更新。选择一条符合需求的命令。

| 目标 | 命令 |
| --- | --- |
| 更新基础应用 | `python -m tools.install_edge --update-app` |
| 加入私网网页演示 | `python -m tools.install_edge --update-app --lan-demo` |
| 加入网页和临时 MAP 授权 | `python -m tools.install_edge --update-app --lan-demo --map-demo` |

首次打包私网页面需要联网获取通过摘要校验的飞书 JS SDK。每次需要保留私网页面时带上 `--lan-demo`。个人密钥仅在掩码窗口输入。临时密钥重启失效。已配置的持久密钥优先，更新应用不会删除它。使用 `--map-persist` 前阅读[授权与费用](privacy.md)。升级会校验运行锁并备份应用。遇到占用或版本不匹配时停止操作，保留现场配置，确认设备与旧版本后再按对应源码恢复。

## 小巡与带声录像

[小巡操作说明](xiaoxun.md)列出了模型、权限和互斥条件。板端唤醒默认关闭。只体验飞书文字查询时无需开麦。带声录像需要私网页面、FFmpeg 和飞书资源权限。
