# 验证记录与复现实验

## 已有哪些证据

以下为研发期间不同版本的分项记录。最新应用包有安装回读记录，完整流程仍需在同一版本重新验证。

| 路径 | 已观察到的结果 | 仍待核实 |
| --- | --- | --- |
| 独立运行 | 独立供电后，原私聊收到状态、遮挡提醒并能撤防 | 长时间稳定性与断电边界 |
| 远程拍照 | 未设防时三次移动静物，手机收到对应新图，结束后相机关闭 | 更多环境下的延迟分布 |
| 飞书内视频及单向喊话 | 个人热点下画面随物品变化。早期按住喊话版本听清整句，松开停止 | 当前页面控件、网络抖动和音量回归 |
| 手动巡检 | 一次新图亮度 203/255，1B 观察到明显高亮，耗时 1.03 秒，提示检查曝光和机位。另有一次返回无法核对 | 该耗时仅属单次观测。更早的无灯场景曾出现桌灯误判 |
| 火焰屏幕回放 | 一次事件记录显示平台接收卡片且 MAP 返回。曾出现候选漏检、普通屏幕误报及播报中断 | 手机端完整复核、新版连续播报、模型是否正确辨别屏幕及双模型实际调用 |
| 本地留证 | 板端隔离目录合成测试覆盖写入、结果回填、历史查询和清空。调试期间观察到真实短暂候选条目 | 断电恢复、容量耗尽和完整现场对照 |

## 可复现的反例

[颜色逻辑](../board/edge/camera_watch.py) 会在强暖色与亮核占比达到阈值时补充火焰候选，并把记录值抬高到至少 0.6。合成测试中，灰底橙黄色矩形在模拟 NPU 返回空集合时也能触发该分支。这个数值包含规则影响，不能作为 NPU 原始置信度或识别准确率。以下脚本只使用内存中的合成样本，需安装 `requirements-camera.txt`。

```python
from PIL import Image
from board.edge.camera_watch import (
    FIRE_STRONG_CORE, FIRE_STRONG_WARM, fire_color_metrics,
)

for color in [(240, 170, 40), (70, 90, 180)]:
    image = Image.new("RGB", (640, 480), (80, 80, 80))
    image.paste(color, (80, 80, 240, 200))
    warm, core = fire_color_metrics(image)
    print(color, warm >= FIRE_STRONG_WARM and core >= FIRE_STRONG_CORE)
```

预期橙黄色为 True，蓝色为 False。此处只测颜色分支。合成画面不代表真机误报率。

## 离线复现

从根目录运行。先按[安装说明](installation.md)安装可选依赖。

```sh
python -m unittest discover -s tests -p "test_edge_incident_archive.py" -v
python -m unittest discover -s tests -p "test_edge_auto_integration.py" -v
python -m unittest discover -s tests -v
python -m spiderman demo
python -m pip check
```

参赛快照在 Windows、Python 3.13、含可选主机依赖且可使用 JDK 与 OpenSSL 的环境发现 749 项，746 项通过，3 项因缺少锁定板端 SDK wheel、桌面烟火权重和 YOLOX 权重跳过。仓库不分发这些本机依赖。完整测试发现需要 Pillow 和 websockets，最小测试环境请安装 `requirements-test.txt`，按可选依赖情况跳过部分用例。`python tools/verify_release.py` 要求干净提交，会检查归档、许可和离线示例。其自动生成的桌灯报告仅覆盖早期合成场景。

## 同一版本的真机复测方法

1. 只用有权使用的屏幕回放或静物，隐藏账号、通知与个人信息。记录版本、机位、屏幕亮度和授权范围。
2. 先测普通桌面与橙黄色干扰，再分别播放可见屏幕边框和看不到边框的烟火片段。另测极短片段和人员候选。每类至少三轮，保留完整分母。
3. 每轮分别核对本地档案、平台接收、手机实收、模型观察、实际账单、取景空档、语音和停止后的相机状态。复核时检查来源、新任务和新证据。
4. 公开材料标明「屏幕回放，松果 CAM 实时取景」。将误报、漏报和无法判断分别计数。不要把屏幕实验解读为现场火灾识别准确率。
