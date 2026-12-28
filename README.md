# Course Assistant · 课程助手

一个运行在 Windows 上的安卓辅助答题工具：通过 ADB 读取手机屏幕、识别题目、自动作答并翻页，同时支持把 Word / PDF 作业批量转成答案。

> 仅供个人学习辅助。请遵守所在平台的服务条款和学校规定，不要用于代考、代替他人作答或任何违规用途。

## 宣传片

[观看宣传片（77 秒，1080p）](https://github.com/kipmaze/course-assistant/releases/download/v0.1.1/course-assistant-promo.mp4)

## 功能

- **学习通自动答题**：识别单选、多选、判断、填空、简答，自动点选 / 填写 / 翻页；考试不自动交卷。
- **知到**
  - 问答发布：按课程生成回答、预览后发布，支持逐条确认。
  - 题目作答：在掌握度 / 作业 / 考试页自动作答；作业与掌握度可自动交卷。
- **通用答题**：不绑定平台，只要手机当前屏幕停在一道题上就能作答。
- **文档答题**：读取 `.docx` / `.pdf` / `.txt` / `.md` 作业，自动拆题并逐题给出答案，可导出 Word / PDF。
- **设备工具**：USB 调试分品牌向导、设备检测、ADBKeyboard 中文输入、scrcpy 投屏。
- **记录与计费**：任务历史、题目与解析回看、多选任务自由导出 Word / PDF、删除记录与日志、一键清理本地数据、Token 用量与花费、任务总用时播报。
- **模型与数据**：可接入任意兼容接口（DeepSeek、Kimi、通义千问等），也支持本机 AI 代理；API Key 本地加密保存，数据目录可自定义（重启生效）。

无法直接操作的题型（连线、拖拽、排序、作图、上传文件）不会强行填入，但会显示参考答案并等待手动处理。

## 环境要求

- Windows 10 / 11（64 位）
- Python 3.10+（开发运行）；直接使用打包版则不需要 Python
- 安卓手机，开启 USB 调试并用数据线连接电脑

> Android 的安全限制决定了任何电脑软件都无法在未授权时远程打开 USB 调试。程序内置「开启 USB 调试向导」，会给出各品牌步骤并实时检测「未连接 / 未授权 / 已连接」。

## 快速开始

```powershell
pip install -r requirements.txt
python run.py
```

也可以双击 `启动 Course Assistant.cmd`（优先使用 `pythonw`，不弹控制台）。

首次使用：

1. 打开「设备」页，点「开启 USB 调试向导」按步骤开启调试，再点「刷新设备」。
2. 在「设置」页填写 API Key（默认使用 DeepSeek 接口），保存后可查余额。
3. 在手机上打开题目页，回到对应模块点「开始」。

## 准备内置工具（vendor）

仓库不包含二进制文件，请自行下载后放到项目根目录的 `vendor/` 下：

| 文件 | 来源 | 许可 |
| --- | --- | --- |
| `adb.exe`、`AdbWinApi.dll`、`AdbWinUsbApi.dll` | [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) | Apache-2.0 |
| `scrcpy.exe`、`scrcpy-server`、相关 DLL | [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy/releases) | Apache-2.0 |
| `ADBKeyboard.apk` | [senzhk/ADBKeyBoard](https://github.com/senzhk/ADBKeyBoard) | MIT |

程序会优先在 `vendor/` 查找，也可以在「设置 → 工具路径」中手动指定 `adb.exe` 与 `scrcpy.exe`。

## 打包

```powershell
pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "课程助手" `
  --hidden-import pypdf --hidden-import docx `
  --add-data "config;config" --add-data "vendor;vendor" --add-data "skill;skill" `
  run.py
```

产物为 `dist/课程助手.exe`。运行时会在 exe 同目录创建 `data/`，保存配置、数据库与截图；迁移时连同 `data/` 一起复制。

## 目录结构

```text
app/
  ai/        模型客户端、提示词、计费
  core/      学习通 / 知到 / 通用 / 文档答题流水线
  device/    ADB、输入法、环境自检
  store/     SQLite、加密密钥存储
  ui/        Tkinter 界面与各功能页
config/      默认配置（app.json、chaoxing.json、zhidao.json）
skill/       可选的答题引擎 Skill 定义
tools/       Skill 安装脚本
run.py       入口
```

## 数据与隐私

- 所有数据都保存在本地 `data/`：`course.db`（历史与题目）、`user.json`（设置）、`secrets.dat`（API Key，使用 Windows DPAPI 加密）。
- 程序没有遥测，不会主动上传数据；识别题目时只把当前截图 / 文本发送到你配置的模型接口。
- `data/`、`vendor/`、打包产物与录音备份均已加入 `.gitignore`，不会被提交。

## 第三方组件

Pillow、python-docx、reportlab、pypdf、requests，以及自行放入 `vendor/` 的 adb、scrcpy、ADBKeyboard。它们分别遵循各自的开源许可；重新分发打包版时请一并保留对应的许可与声明。

## 许可

[MITNC-1.1](LICENSE)（MIT + No Capture，非 OSI 开源）
