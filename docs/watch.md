# 电脑值守与回放

独立参赛演示从[松果 CAM 安装](installation.md)开始。以下为保留的 Windows 辅助路径。

1. 在根目录使用项目虚拟环境运行 `python -m pip install -r requirements-watch.txt`。
2. [Replay.cmd](../Replay.cmd) 可打开合成回放。回放与现场分开保存。
3. 如需电脑端本地人数估计，可运行 `python -m spiderman.agent.people` 下载并校验 YOLOX-Tiny 权重。电脑端 OpenCV 及可选烟火模型与松果 CAM 的 NPU 检测链路分开。外部权重不包含在源码中，使用前核对许可。
4. 完成[机位配置](hardware.md)后，停止板端值守，按需开启 [Camera.cmd](../Camera.cmd) 或 [Watch.cmd](../Watch.cmd)，一次只运行一个相机程序。停止后确认释放，再回到独立应用。
