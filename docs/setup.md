# 安装与可选模型

先按 [主页](../README.md) 安装通用插件。如果从源码目录安装，在包含 `.agents` 和 `huimeng` 的仓库根目录运行以下命令。

```powershell
codex plugin marketplace add .
codex plugin add huimeng@huimeng-plugins
codex plugin list -m huimeng-plugins
```

启动方式为在 Codex 对话中说「打开绘梦」。桌面插件需要当前对话的标识，请勿在多个对话之间手动复用同一个标识。播放器由本机服务提供，默认只监听回环地址。

## 运行环境

- Windows 10 / 11，建议使用 64 位 Python 3.11 或 3.12。基础环境需要 Pillow、NumPy、SoundFile。示例安装命令见主页。
- 请把 FFmpeg 与 FFprobe 加入运行 Codex 的环境变量 PATH。剪辑导出需要 FFmpeg 的 libx264 和 AAC 编码器。透明视频还需要 ProRes，兼容预览需要 VP9。
- 字效渲染使用 Windows 的微软雅黑粗体，字体文件为 `msyhbd.ttc`。面板自带圆体与其分开。
- `HUIMENG_HOME` 是数据目录，需为可写的绝对路径。默认指向用户目录下的 `Videos\绘梦`。更改目录不会迁移原有文件。
- `HUIMENG_AI_PYTHON` 可选，指向单独的 Python 解释器的完整路径，供扫码、硬字幕修补、台词识别和抠图任务使用。留空会沿用插件当前的 Python。子进程可能以隔离模式启动，请把依赖安装到该解释器的环境内。
- 改动环境变量后重开 Codex。若已有本机面板在运行，重新打开新对话检查配置。

## 按功能准备依赖

下表模型文件位置均相对于绘梦数据目录。只安装需要的部分。请从项目本身获取权重和配套代码，使用前核对各自的许可和使用条件。

| 功能 | 安装位置与依赖 | 需要的资源 |
| --- | --- | --- |
| 平板配对 | 任务 Python，OpenCV，含 QRCodeEncoder 和 QRCodeDetector | 可信局域网，电脑端开启配对 |
| 三轨分离 | 主 Python，NumPy、SciPy、SoundFile、ONNX Runtime | [audiojs MRX](https://huggingface.co/audiojs/mrx) 的 `模型/MRX/mrx.int8.onnx`。程序会核对文件摘要，具体值见 [stems.py](../huimeng/skills/huimeng-review/scripts/stems.py) |
| 识别台词 | 任务 Python，faster-whisper、NumPy、PyAV | `模型/Whisper/small/` 需包含 [faster-whisper small](https://huggingface.co/Systran/faster-whisper-small) 模型完整文件，含 model.bin，先完成分轨 |
| 主体抠图与跟踪 | 任务 Python，PyTorch、OpenCV、NumPy、[SAM 2 推理包及其依赖](https://github.com/facebookresearch/sam2) | [SAM 2.1 Hiera Tiny](https://huggingface.co/facebook/sam2.1-hiera-tiny) 权重放入 `模型/SAM2/sam2.1_hiera_tiny.pt` |
| 硬字幕修补 | 任务 Python，OpenCV、NumPy、PyAV | 先选字幕区域和时间再预览 |
| 声音和透明素材对轴 | 主 Python，NumPy、SoundFile，FFmpeg | 同工程内保留了来源时间的素材 |

主 Python 需要三轨分离时可执行 `python -m pip install scipy onnxruntime`。如任务 Python 与主环境相同，可执行 `python -m pip install opencv-python av faster-whisper` 准备扫码、字幕修补和台词识别。PyTorch 和 SAM 2 需按本机硬件另行配置。

## 常见情况

- **启用后找不到面板**　检查插件列表及桌面端是否可用，再新开对话。服务启动失败可查数据目录下对应对话的 `service.log`。分享日志前先移除本机路径、地址和私有信息。
- **平板无画面**　两端需要能在可信局域网直连。检查电脑所选网络地址，过期后重新配对。当前画板使用 HTTP，未提供公网服务。
- **标记准确，主体轮廓不理想**　先缩短到同一个镜头，在跟丢的帧补一个锚点，再检查边缘。混合声音分轨也可能串音。
- **准备提问题**　请提供系统版本、复现动作和已脱敏的错误说明。不要提交真实工程、媒体、配对地址和模型权重。
