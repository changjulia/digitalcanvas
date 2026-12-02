# Digital Canvas

面向短剧带货制作的本地视频创作画布。前端使用 React Flow，n8n 用内置节点编排任务，Python 处理素材和供应商调用，FFmpeg 合成视频与字幕。

## 创作流程

1. **对标原片与拆解**。上传有权使用的本地视频，或粘贴公网视频直链。按镜头输出时间码和八项观察，可在画布里修订。
2. **带货改稿**。输入商品、卖点和剧情要求，生成或手工编辑台词、语气、分镜和提示词。修改口播时保留编辑记录。
3. **角色与场景**。登记纯背景和角色三视图，另上传商品包装图并绑定需要展示商品的镜头。所有分镜引用同一套角色、场景资产。
4. **配音与时间轴**。选择豆包音色，生成可试听、下载的整段口播及逐镜音频。长句按实测口播时长排镜。
5. **逐镜生成**。Seedance 按镜头接收人物、背景和对应的口播音频。可选择先生成首镜，预览确认后再提交剩余镜头。画布记录供应商回执和 Request ID。
6. **合成与人工验收**。按时间轴拼接镜头，使用已校准的口播和字幕。验收通过后可以导出 MP4、SRT 和 WAV。

仓库包含 n8n 工作流 JSON、生成脚本、原创调试样例生成器和无供应商费用的回归测试。示例媒体由本地脚本生成。

## 本地启动

需要 macOS、Node.js 24 与 npm、Python 3.11+、`curl`、`lsof`、FFmpeg 和 ffprobe。FFmpeg 需要支持 `libx264`、`libx264rgb` 与 `libass`。请将这些命令放在 `PATH` 上，或在本地配置中填写 FFmpeg 和 ffprobe 的可执行路径。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p .runtime
cp local.env.example .runtime/local.env
./scripts/local.sh install
./scripts/local.sh build
./scripts/local.sh import
./scripts/local.sh up
```

打开 [创作画布](http://127.0.0.1:8786/) 或 [n8n 编辑器](http://127.0.0.1:5679/)。两个服务绑定本机回环地址。停止服务时运行 `./scripts/local.sh down`。调整画布后重新执行 `build` 并刷新浏览器。改动 n8n 节点定义后，运行 `.venv/bin/python scripts/build-workflows.py`，关停服务，重新 `import` 后再 `up`。

## 配置生成服务

首次启动可使用空密钥配置浏览画布和导入工作流。实际生成前，在 `.runtime/local.env` 中配置自己的 `LAB_ARK_API_KEY`、已开通的 `LAB_SEEDANCE_MODEL` 和 `LAB_DOUYIN_TTS_KEY`。方舟密钥供视频理解、新稿和 Seedance 使用。豆包语音密钥供口播合成使用。请使用自己有权使用的输入素材与声音。

本地配置、缓存、素材、任务历史和输出都保存在 Git 忽略目录中。生成服务按各自账号和模型计费。遇到提交状态未知时，使用供应商回执核对任务后再重试。

- [方舟视频理解](https://docs.volcengine.com/docs/ark/video-understanding?lang=zh)
- [Seedance 视频生成接口](https://docs.volcengine.com/docs/ark/create-video-generation-task-api?lang=zh)
- [豆包语音合成接口](https://docs.volcengine.com/docs/doubao-voice/unidirectional-streaming-text-to-speech-http?lang=zh)

## 本地验证

```sh
.venv/bin/python -m unittest discover -s tests -v
./scripts/local.sh demo
```

`demo` 生成原创调试素材，用于 n8n 中「短剧带货创作 SOP」的手动调试入口。
