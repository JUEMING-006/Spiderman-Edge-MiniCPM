# Spiderman-Edge

Studio Patrol Vision Inspection (工作室巡隙智检)

[中文](README.md) · MiniCPM Spark Program S2 · Smart Hardware

A studio supervisor may open a notification after a brief incident has already disappeared. Spiderman-Edge keeps time-stamped observations on a PineaCAM, optionally asks MiniCPM-V to interpret an eligible frame, and brings the evidence to a human reviewer through Feishu.

The board handles camera access, NPU inference, local event history and the Feishu connection. After provisioning, no desktop relay is needed. The optional live view and phone-to-board voice demo require a controlled private network. Version B of the in-Feishu live page was verified with real video, the mobile bottom bar hidden, and camera release after ending the view. The experimental audio controls have exhibited dropouts, talk-start failures and noise in recordings.

With the device disarmed, Feishu online and microphone access enabled locally, tap the whale-dragon or say “你好，小巡” to ask about the last ten minutes. SenseVoice transcribes one short question on the board. Familiar requests use local rules. An optional MiniCPM5-1B call can select a read-only intent from ambiguous text. Local speech clips summarize the recorded facts. The live page also supports opt-in 15, 30 or 60 second recordings with audio, pausing preview while it records. [Setup and limitations](docs/xiaoxun.md).

The disarmed live page offers three capture profiles: 640×480, 1280×720 and 1920×1080. The current MaixPy firmware cannot create a 1920×1080 RGB888 camera output, so full-HD capture uses `FMT_YVU420SP`. The complete YUV frame is encoded directly as a 1920×1080 JPEG, while the person and fire/smoke models receive a downsampled RGB888 input. Switching profiles releases the old camera before waiting for a frame from the new profile, and late frames from the previous profile are rejected. Active watch mode remains at 720p so the camera is not reopened during monitoring.

The Feishu **Device security** entry adds and manages computers on the same trusted Wi-Fi. On Windows, double-click [Connect.cmd](Connect.cmd) and confirm the matching name on both ends. The board shows CPU, memory, disk, gateway, listening ports, TCP connections and configured service reachability. Deterministic rules produce structured events and pass them through the existing `Agent.observe()` interface into the project's Python agent framework. MiniCPM text analysis runs only after an explicit **Analyze** action and may incur a charge. Monitoring is read-only and never bans a host, changes a firewall or scans an external network. Discovery is unauthenticated and is intended only for a controlled private network. See the [device security console](docs/security-feishu-center.md) and [monitoring scope](docs/security-monitor.md).

## Run the offline example

Use Python 3.12–3.14 in a virtual environment, from the repository root.

```sh
python -m pip install -r requirements-test.txt
python -m spiderman demo
python -m unittest discover -s tests -v
```

The demo uses synthetic observations. A successful run reports `"state": "succeeded"`. Some test suites need optional dependencies. See [installation](docs/installation.md) and [evaluation](docs/evaluation.md) for the hardware path and test scope.

For real local resource and network readings, install the optional collector dependencies and run the read-only check. The loopback laboratory creates synthetic events and does not represent attack-detection accuracy.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-security.txt
.\.venv\Scripts\python.exe -m spiderman security-check
.\.venv\Scripts\python.exe -m spiderman security-lab --connections 30
```

## Why use a vision-language model?

The board spots a possible flame. The model examines the surrounding scene for evidence such as a display bezel or interface elements. Missing or conflicting evidence can leave the observation unresolved. An optional larger model can examine the same image if the first response is inconclusive. Each call can incur a charge. An operator retains the final decision.

This experimental assistant can miss events or mistake warm colors for flames. It has no fire-alarm certification. Cloud analysis interrupts capture. The LAN demo uses plaintext HTTP. Only use authorized, non-sensitive scenes. No credentials, field recordings or proprietary board weights are included.

[Architecture](docs/architecture.md) · [Model behavior](docs/minicpm.md) · [Privacy](docs/privacy.md) · [Apache-2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
