# 听澜笔记

为会议、讲座和视频留一份文字笔记。听澜笔记是一款 Windows 桌面应用。

- **双路录制**。同步采集麦克风和系统声音，也可单独使用一路。
- **本地转写与中英同传**。关闭翻译即可在本地转写，并按会话保存、导出文字记录。
- **甘雨悬浮球**。单击开始或暂停录制，右键选择音源、开关翻译或切换中英文字幕。

## 使用

1. 从 [GitHub Releases](https://github.com/Chency-OY/tinglan-notes/releases) 下载 `ZhEnInterpreter.exe` 后双击启动。若从 GitHub 获取源码，请按下方“打包”步骤生成 EXE。
2. 点击齿轮或侧栏底部「设置」。在「录制」选择麦克风，在「翻译服务」填写密钥和调整顺序，在「外观」调整悬浮球显示和不透明度。录制时根据停顿切段，并按保存的 API 顺序处理每个语音段，跳过缺少凭据的服务，失败后尝试下一项。点「上移」调整顺序。Kimi 订阅填写 Kimi Code 控制台生成的 Key，DeepSeek 填写 API Key。点击「测试连接」可验证当前输入的密钥和服务。DeepSeek 会分别测试语音识别和翻译，测试使用一秒静音和固定短句。点击「保存设置」将凭据存入当前 Windows 用户的凭据管理器。字号和悬浮球不透明度即时生效，并记住调整结果。
3. 点击右下角头像开始录制。麦克风在后台启动，启动时再次点击可取消，录制中点击可暂停。原文在短暂停顿或连续讲话约 8 秒时送去识别，识别后立即显示并保存。译文独立累积约 20 秒的原文再翻译，暂停录制时也会翻译最后一段。点击暂停立即停麦，后台继续翻译已录内容，此时可直接点击头像续录。关闭窗口会等待剩余译文保存。DeepSeek 和 Kimi 会参考本会话上一段的原文和译文，以衔接指代和术语。原文与译文中的英文比中文大一号，并连同录制时间保存。拖动标题栏可移动窗口，拖动窗口边缘可调节大小。字幕右上角显示当前字号，点「−」或「＋」即可调整，也可使用 Ctrl + 滚轮。
   Windows 默认选择「内外同时」，一起录制麦克风和默认播放设备，也可以只录其中一路。关闭「翻译」开关可用本地模型生成原文笔记，无需翻译密钥。翻译密钥不可用时会先进行本地转写，在线语音识别失败时也会尝试本地转写。录制中也可切换音源或翻译，程序会自动衔接当前会话。右键点击悬浮球也可选择音源、开关翻译和切换中英文字幕。
4. 左侧栏显示项目与尚未归类的最近会话，点文件夹直接展开项目里的会话。点击侧栏图标或按 Ctrl+B 可以收起或展开侧栏。打开历史会话后可点击头像续录，每次启动默认进入新会话。
5. 会话名称默认为开始时间，例如 11.18 19:30。鼠标移到会话上，点右侧「⋯」可重命名、移入项目、导出、归档或删除。清空名称后按回车可恢复默认名称。打开「设置 → 已归档」查看、打开或恢复归档内容。
6. 点击「导出」打开右侧保存页，选择位置后点击「保存 TXT」。默认保存到桌面。单个 TXT 包含原文、译文和时间戳，每段英文下方显示对应中文。
7. 在左侧「项目」标题旁点「创建项目」。项目右侧「⋯」可以在项目内新建会话、导出或归档整个项目。恢复项目时，原先单独归档的会话会继续留在「已归档」。把现有会话移入项目后，会话显示在项目文件夹下。
8. 点项目右侧「⋯ → 导出项目 ZIP」可将整个项目保存为 ZIP，默认位置为桌面。每个会话各有一个文件夹，里面是带时间戳的「原文.txt」和「译文.txt」。压缩包包含项目内的归档会话，正在录制的会话会导出当时已保存的段落。

翻译开启且配置了 DeepSeek 时优先用其在线语音识别，失败后使用本地 Whisper。也可以在「设置 → 录制 → 语音识别」选「DeepSeek 优先」，关闭翻译时仍使用在线识别。Kimi 的翻译接口只接收识别文本。中文讲座使用本地模型时，可在「设置 → 录制」把本地识别语言选为中文。使用个人订阅交互录制时，接口能否调用取决于订阅权益、客户端许可及剩余额度。服务返回拒绝或限流时会显示状态码并按顺序尝试下一家。DeepSeek 路线使用其语音识别和文字翻译。已有原文时会复用该段原文。

## 从源码运行

在 Windows 上安装 Python 3.13，然后运行：

```powershell
python -m pip install -r requirements.txt
python prepare_whisper.py
python ctk_app.py
```

## 打包

```powershell
python -m pip install pyinstaller
python -m PyInstaller --clean --noconfirm ZhEnInterpreter.spec
```

打包前先运行上面的 prepare_whisper.py 获取固定版本的 Windows x64 组件和多语言模型。生成文件位于 `dist/ZhEnInterpreter.exe`。

## 服务接口

- [Kimi Code 订阅接口](https://www.kimi.com/code/docs/) 和[使用说明](https://www.kimi.com/en/help/kimi-code/community-guidelines)
- [whisper.cpp](https://github.com/ggml-org/whisper.cpp) 和[多语言模型](https://huggingface.co/ggerganov/whisper.cpp)
- [DeepSeek 语音识别](https://api-docs.deepseek.com/guides/asr/) 和 [文字生成](https://api-docs.deepseek.com/api/create-chat-completion/)

文字记录保存在当前 Windows 用户的 `%LOCALAPPDATA%\ZhEnInterpreter\history.sqlite3`。软件不保存音频录音。API Key 不写入源码和日志。
