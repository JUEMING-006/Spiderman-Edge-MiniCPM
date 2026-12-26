# Third-party runtime notices

This file records the six pinned Python runtime packages reviewed on 2026-12-12.
The default package license files are preserved from the installed distributions, including
their copyright and disclaimer text. These notices apply to the respective
third-party material. They do not license the Spiderman-Edge source code.

| Package | Version | Declared license | Full bundled text |
| --- | --- | --- | --- |
| attrs | 26.1.0 | MIT | [LICENSE](third_party/licenses/attrs/LICENSE) |
| jsonschema | 4.26.0 | MIT | [COPYING](third_party/licenses/jsonschema/COPYING) |
| jsonschema-specifications | 2025.9.1 | MIT | [COPYING](third_party/licenses/jsonschema-specifications/COPYING) |
| referencing | 0.37.0 | MIT | [COPYING](third_party/licenses/referencing/COPYING) |
| rpds-py | 2026.6.3 | MIT | [LICENSE](third_party/licenses/rpds-py/LICENSE) |
| typing_extensions | 4.16.0 | PSF-2.0 | [LICENSE, including historical terms](third_party/licenses/typing_extensions/LICENSE) |

See the [runtime inventory](third_party/runtime-inventory.json) for package sources, metadata and license file hashes. No external model weights or vendor firmware are distributed here.

## Optional camera preview

[requirements-camera.txt](requirements-camera.txt) adds Pillow 12.3.0 for local JPEG decoding, statistics and Tk rendering. Pillow is distributed separately under the [MIT-CMU license](https://github.com/python-pillow/Pillow/blob/12.3.0/LICENSE). Its distribution includes notices for the bundled image codecs.

## Optional local watch

[requirements-watch.txt](requirements-watch.txt) adds separately installed NumPy 2.5.5 and opencv-python-headless 4.13.0.92. See the installed distributions for NumPy's BSD license, OpenCV's Apache 2.0 license, the Python packaging license and notices for bundled components.

The watch application runs [YOLOX-Tiny](https://github.com/Megvii-BaseDetection/YOLOX/tree/main/demo/ONNXRuntime) using OpenCV DNN, with OpenCV HOG as a fallback. The [YOLOX project](https://github.com/Megvii-BaseDetection/YOLOX/blob/main/LICENSE) uses Apache 2.0. The optional installer fetches yolox_tiny.onnx from the upstream 0.1.1rc0 release. No additional model weights are distributed in this repository.

The optional [fire/smoke ONNX export](https://huggingface.co/tanzfisch/fire-smoke-yolov8n-onnx/tree/209a8de93ad707768a2ed86a90fe99593b562ab5) by tanzfisch is derived from [rabahdev/fire-smoke-yolov8n](https://huggingface.co/rabahdev/fire-smoke-yolov8n), trained on D-Fire. The export is separately distributed under [AGPL-3.0](https://huggingface.co/tanzfisch/fire-smoke-yolov8n-onnx/blob/209a8de93ad707768a2ed86a90fe99593b562ab5/LICENSE). The installer verifies a pinned download. The source archive includes neither model weights nor dataset images. Review the upstream terms before distribution or hosted use.

## Optional Feishu integration

On Windows, [pywin32-ctypes 0.2.3](https://pypi.org/project/pywin32-ctypes/0.2.3/) provides access to the current user's Credential Manager. This separately installed package uses the BSD 3-Clause license.

[requirements-feishu.txt](requirements-feishu.txt) adds the [official lark-oapi 1.9.0 SDK](https://pypi.org/project/lark-oapi/1.9.0/) under the MIT license, copyright 2023 Lark Technologies Pte. Ltd. The SDK and its transitive dependencies are installed separately from the package index. Their distributions contain the relevant license notices. The inventory above covers the default offline installation.

The optional standalone installer builds a modified IM-only import archive from the pinned lark-oapi wheel. It removes unused service exports and event registrations. The generated `edge-im.zip` retains the original copyright and license at `licenses/lark_oapi/LICENSE`. The source checkout does not include the archive.

## Optional media rehearsal

[requirements-media.txt](requirements-media.txt) adds PyAV 19.1.0 (BSD-3-Clause), aiortc 1.18.0 (BSD-3-Clause) and aiohttp 3.14.5 (Apache-2.0 AND MIT). These packages and their transitive dependencies are installed separately. Consult the installed distributions for full notices, including the FFmpeg libraries and codecs in the selected PyAV build. No media binaries or recorded samples are included in the source archive.

## Optional device security collectors

[requirements-security.txt](requirements-security.txt) adds psutil 7.2.2 (BSD-3-Clause) and urllib3 2.8.1 (MIT). They are installed separately and provide optional local resource readings and bounded HTTP transport. The collectors do not package browser data, credentials, field reports or command output.

## Local Mandarin alert audio

The four committed PCM clips in `board/edge/alert_audio/` are speech output produced by the local Windows Microsoft Huihui Desktop voice through [the offline generator](tools/generate_alert_audio.py). The script, project licence and dependency notices do not grant rights to the voice output or its distribution. The machine-readable release inventory checks approved bytes and PCM format, not a legal clearance or speech fidelity. Re-confirm the applicable synthesis terms and human-audition regenerated or distributed clips separately from the source-code licence. The source archive ships no speech engine or OS voice pack.

## XiaoXun interface and prompts

The project owner supplied the whale-dragon illustration used for the compressed panel background (`board/edge/pet_bg.jpg`) and approved its inclusion in this snapshot. The 40 short prompts in `board/edge/wake_audio.bank` were synthesized with the board's MeloTTS Chinese model using [the build script](tools/generate_wake_audio.py). The bank contains speech, with no user recordings. Model weights, voice engines and audition files are excluded. Check the applicable asset and model terms separately before reuse.
