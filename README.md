# 抖音「续火花」定时发送工具（Windows 客户端版）

每天固定时间，用你自己电脑上的 **抖音 PC 客户端**，给指定好友各发一条指定文字，用来维持聊天火花。

> **非官方工具，仅限个人账号、自己的好友、每天一次使用。** 界面自动化可能违反平台协议，存在限流、验证或账号受限风险；禁止群发、营销和骚扰。详见 [DISCLAIMER.md](DISCLAIMER.md)。

## 功能

- 到点自动启动/唤醒抖音，不需要提前打开。
- 按昵称找到好友，进入聊天页，清空输入框后输入文字，逐字核对一致才发送。
- 发完一个退回消息列表，再处理下一个；结束后无论开跑前抖音是什么状态（前台开着、最小化、托盘或没开），都**正常关闭抖音**（不最小化）。
- 不依赖固定窗口坐标：UIA 元素查询优先，截图方差和本地 OCR 兜底。
- 稳定性：发送台账防重复、单实例锁、锁屏延后重试、多屏 / DPI、依赖锁定。
- v3.3：全局暂停 / 恢复；暂停期间定时任务直接跳过，不打开抖音；支持暂停 N 天或到指定日期自动恢复。
- v3.3.1：修复演练 / 发送时反复输入删除；输入校验改为全量 Text 元素，演练只输入一次；单好友演练提速约一半。
- v3.3.2：修复失败被当成成功、不触发重试的问题（退出码不再被吞，8 分钟失败重试与锁屏延后真正生效）；说明书示例昵称脱敏；`task_name` 默认值与文档统一。
- v3.3.3：清理被替换的过时代码与文档内容（旧压缩包名、旧文件清单、旧安装路径、废弃的截图目录与无用函数）；`find_window()` 中止时 `last_result.txt` 写明原因。
- v3.3.4：修复右上角「消息」按钮定位错（认错 `douyin_widget.exe` 伴随窗口、排版未稳定就点、`on_video_page()` 被首页「倍速」误判）；真发按回车后必须确认输入框清空 + 聊天区出现新气泡才算成功（日志「已发送并确认」），否则判失败并触发 8 分钟补发；去掉启动时 OCR 预热、UIA 查询带超时、冷启动 11~13 秒 / 已开着时 3~5 秒。
- v3.3.5：收尾改为**正常关闭抖音**（不再最小化）——无论开跑前抖音是什么状态，跑完统一发关闭消息让它自己退出（需抖音 设置→基本设置→关闭设置 选「退出应用」），不再按「开跑前开着就最小化」处理；删除 `minimize_after` 配置项和最小化代码；同时关闭抖音的「性能加速服务」（开机不再后台预热 `douyin.exe`）。

## 工作原理

1. 找/启动抖音：配置路径 → 运行中的进程 → 常见安装位置 → 桌面三层目录。
2. 打开右上角「消息」面板。
3. 在会话列表按昵称找好友（虚拟滚动，找不到就继续翻）。
4. 核对聊天页顶部标题确实是该好友。
5. 清空输入框，粘贴文字，逐字核对。
6. 回车发送，并确认输入框已清空、聊天区出现新气泡（日志「已发送并确认」）才算成功；没发出去会判失败并清空输入框。
7. 退回消息列表，处理下一个。
8. 全部结束后正常关闭抖音（发窗口关闭消息让它退出，不最小化）。

全程不登录网页版、不扫码、不接触账号密码；OCR 在本机运行，截图不上传。

## 环境要求

- Windows 10 / 11，64 位
- 抖音 PC 客户端已登录（开着、最小化、托盘都可以；没启动时程序会尝试拉起）
- 抖音设置：`设置 → 基本设置 → 关闭设置` 选「**退出应用**」（选「最小化到托盘」时，点关闭只会缩进托盘、进程不会退出）；建议同时取消勾选「性能加速服务」，避免开机后 `douyin.exe` 预热进程在后台常驻
- Python 3.10+，推荐 3.12
- 安装依赖时需要网络；日常发送只需抖音能联网
- 磁盘约 300 MB（依赖 + 日志）

## 安装

```powershell
git clone https://github.com/lmzdh/douyin-spark.git
cd douyin-spark\scripts
powershell -ExecutionPolicy Bypass -File setup_windows.ps1
```

无人值守/自动化安装（不等待回车，并跳过覆盖安装时的自动演练）：

```powershell
powershell -ExecutionPolicy Bypass -File setup_windows.ps1 -NonInteractive
```

只想跳过自动演练、保留正常的“按回车关闭”：

```powershell
powershell -ExecutionPolicy Bypass -File setup_windows.ps1 -SkipProbe
```

安装脚本会：

- 检测 Python（低于 3.10 会明确报错）
- 按 `scripts/requirements.txt` 安装锁定版本的依赖
- 默认安装到桌面 `抖音续火花` 文件夹（可用 `-Dir` 指定）
- 生成 `config.json`
- 在桌面创建五个快捷方式：`3_演练不发消息`、`4_设为每天定时`、`5_立即发送一次`、`6_暂停自动发送`、`7_恢复自动发送`

> 覆盖安装/升级且安装目录里已有 `config.json` 时，脚本默认会先跑一次 `--probe` 自检（只输入不发送）。无人值守或输入被重定向时自动跳过；也可以显式加 `-SkipProbe` 跳过。自检失败只提示，不会阻断安装。

## 配置

打开安装目录里的 `config.json`：

```json
{
  "time": "23:59",
  "random_delay_seconds": [0.6, 1.2],
  "task_name": "DouyinSpark",
  "douyin_exe": "",
  "messages": [
    { "nickname": "好友昵称A", "text": "续火花" },
    { "nickname": "好友昵称B", "text": "续火花" }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `time` | 每天几点跑，24 小时制 `HH:MM` |
| `random_delay_seconds` | 两个好友之间的随机停顿（秒），默认 `[0.6, 1.2]` |
| `task_name` | Windows 计划任务名称，默认 `DouyinSpark` |
| `douyin_exe` | 可留空；抖音装在非默认目录且没运行时，填 `douyin.exe` 绝对路径（反斜杠写两个） |
| `messages` | 按顺序处理的好友，`nickname` 是抖音里显示的完整昵称，`text` 是要发的文字 |

注意：`config.json` 含好友昵称，已经写进 `.gitignore`，**不要提交到 GitHub**。仓库里的 `assets/config.template.json` 才是模板。

## 使用

第一次务必先演练：

```powershell
py -3.12 douyin_client.py --probe
```

日志出现「本轮结束，全部成功」后再真发：

```powershell
py -3.12 douyin_client.py --once
```

设为每天定时：

```powershell
py -3.12 douyin_client.py --install-task
```

### 暂停 / 恢复

临时不想发（出差、考试、旅游），不用删除计划任务：

```powershell
py -3.12 douyin_client.py --pause            # 一直暂停
py -3.12 douyin_client.py --pause 7          # 暂停 7 天，到点自动恢复
py -3.12 douyin_client.py --pause-until 2026-12-22
py -3.12 douyin_client.py --status           # 查看当前状态
py -3.12 douyin_client.py --resume           # 立即恢复
```

也可以双击「6_暂停自动发送」「7_恢复自动发送」。暂停只拦定时任务，手动演练 / 立即发送不受影响；正在跑的那一轮不会被打断。

也可以直接双击安装脚本生成的快捷方式。命令行参数：

- `--probe`：只输入不发送（演练）
- `--once`：真发一轮
- `--force`：忽略 12 小时去重记录强制重发
- `--install-task` / `--uninstall-task`：建/删计划任务
- `--pause [天数]` / `--pause-until 日期` / `--resume` / `--status`：暂停、恢复、查看暂停状态

## 项目结构

```text
douyin-spark/
├─ README.md
├─ LICENSE
├─ CHANGELOG.md
├─ DISCLAIMER.md
├─ SKILL.md
├─ scripts/
│  ├─ douyin_client.py
│  ├─ launcher.py
│  ├─ setup_windows.ps1
│  └─ requirements.txt
├─ assets/
│  ├─ config.template.json
│  └─ 查看今天的日志.bat
├─ references/
│  └─ troubleshooting.md
├─ docs/
│  ├─ 使用说明_v3.3.5.txt
│  ├─ 使用说明_v3.3.5.pdf
│  └─ release-notes-v3.3.5.md
└─ release/
   └─ 抖音续火花-v3.3.5.zip
```

`release/` 里的 zip 是完整包（源码 + 文档），方便不想用 git 的人直接下载；压缩包内不再包含 `release/` 自身。仓库只保留当前版本的说明书和安装包，历史版本可在 git 历史中查看。

## 日志与排障

- 当天日志：安装目录 `logs\YYYY-MM-DD-client.log`
- 最近一次结果：`%LOCALAPPDATA%\DouyinSpark\last_result.txt`
- 定时任务日志：`%LOCALAPPDATA%\DouyinSpark\launcher.log`
- 暂停状态：`%LOCALAPPDATA%\DouyinSpark\pause.json`
- 详细排障：[references/troubleshooting.md](references/troubleshooting.md)
- 完整说明：[docs/使用说明_v3.3.5.txt](docs/使用说明_v3.3.5.txt) / [PDF](docs/使用说明_v3.3.5.pdf)

## 隐私与合规

- 所有数据都在本机，不上传。程序不读取、不保存抖音账号密码。
- `config.json`、`sent.json`、`logs/*.log` 含好友昵称或发送内容，分享前请删除。
- 抖音没有开放个人私信接口，本工具是界面自动化，平台可能视为非人工操作，存在限流、要求验证甚至账号受限的风险。
- 仅限个人账号、自己的好友、每天一次、少量发送；禁止陌生人群发、营销引流、骚扰。
- 本项目非官方产品，与抖音官方无关；使用风险由使用者自行承担。

## 安全

- 依赖扫描：`pip-audit -r scripts/requirements.txt` 无已知漏洞；Pillow 固定为 `>=13.0.0,<14`。
- 静态扫描：Bandit 无中/高危；低危提示集中在异常兜底和 `subprocess` 调用。
- 这是基础安全检查，不等于完整代码审计；下载后请自行核对 Release 附件和 SHA256。

## 更新记录

见 [CHANGELOG.md](CHANGELOG.md)。

## License

[MIT](LICENSE)
