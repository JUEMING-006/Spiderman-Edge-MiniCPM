# 硬件准备

[安装指南](installation.md) · [相机接入代码](../spiderman/device_adapter/camera_ssh.py) · [板端入口](../board/edge/main.py)

1. 准备可管理的松果 CAM，确认板端时钟、供电、Wi-Fi、USB 数据线和 SSH。独立应用使用固件的 MaixPy、Pillow、PyYAML 和预装模型。设备型号或固件变化需要重新核对。参考[松果 CAM 开发手册](https://github.com/TheNight-Watch/pineacam-docs)。
2. 在 Windows 主机创建项目本地目录 `.spiderman`。通过受信任途径核对板端 SSH Ed25519 主机公钥指纹。USB 模式将已确认的主机公钥条目以 OpenSSH known_hosts 格式保存到 `.spiderman/pineacam.known_hosts`，地址须与 USB 私网地址一致。勿关闭主机密钥校验。
3. 创建 `.spiderman/camera.local.json`，使用下列示例结构，自行替换为已核验的设备信息。来源编号由 1–80 位字母、数字、下划线或中划线组成，首位必须为字母或数字。SSH 别名方式可用 `ssh_host` 替代 `usb_host`，要求已配置非交互登录。
4. 在板端登录用户的主目录中创建 `spiderman-pineacam`，将同一来源编号作为唯一一行写入 `source_id.txt`。可将 [main.py](../board/pineacam/main.py) 与 [preview.py](../board/pineacam/preview.py) 放在该目录供桌面调试。切勿覆盖系统文件或已有设备绑定。

```json
{"source_id":"studio-demo-01","usb_host":"192.168.50.2"}
```

示例地址不代表设备出厂地址。应用安装路径为 `/maixapp/apps/spiderman_edge`。板端数据位于 `/root/.spiderman-edge`，不随源码发布。人员模型使用 `/root/models/yolo11n.mud`，烟火检测使用 `/root/models/yolo-world_4_class.mud` 和本地生成的文本特征。缺少检测器时检查设备提示，不能将检测不可用视为现场无人或异常消失。

## 资源冲突

关闭 MaixVision、其他预览程序及相机应用。同一时间只允许一个会话持有相机。模型分析前须先释放相机。停止后等待应用退出并回到系统首页，断电前用系统菜单正常关机。更新器报告忙碌时先排查持有者，不直接删除运行标记。
