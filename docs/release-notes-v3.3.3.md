# v3.3.3 清理过时内容 + 修正说明书

## 这个版本解决什么

对 v3.3.2 做了一次逐文件检查，清掉一批被新版本替换后还残留的内容：

- 说明书里还写着早期的压缩包名「抖音续火花-发给别人.zip」和旧文件清单「使用说明.txt / 使用说明.pdf」。
- 说明书把运行命令的目录写成了「抖音续火花\scripts」；实际安装脚本是把 `douyin_client.py` 直接复制到「抖音续火花」目录，并没有 `scripts` 子目录。
- 排障手册还提到早已废弃的 `screenshots/` 截图目录和旧版 `ui_find(text)` 校验方式，并带着一处本机文件夹名示例。
- 代码里还留着不再被调用的旧函数（`shot` / `read_screen` / `read_foot` / `read_panel` / `panel_left` / `in_panel`），以及 `%LOCALAPPDATA%\DouyinSpark\state` 空目录（发送台账实际在 `sent.json`）。
- `find_window()` 超时中止时，`last_result.txt` 只写「失败 未执行」，看不到具体原因。

## 主要变化

### 清理

- 删除已废弃的旧函数 `shot()`、`read_screen()`、`read_foot()`、`read_panel()`、`panel_left()`、`in_panel()`。
- 删除 `STATE_DIR` 及空 `state` 目录；`mark_sent()` 直接确保 `APP_DIR` 存在，台账仍写 `sent.json`。
- 修正 `close_douyin()`（等待 1.6 秒）和 `open_panel()` 的过期注释。

### 修复

- `main()` 的异常兜底改为捕获 `BaseException` 并记录摘要：`find_window()` 超时等 `SystemExit("...")` 中止时，`last_result.txt` 写入「异常退出：<原因>」，不再只写「失败 未执行」；退出码仍为 1，照常触发启动器的 8 分钟重试。

### 文档

- 说明书：解压步骤改用当前压缩包名 `抖音续火花-v3.3.3.zip`（GitHub 附件名 `douyin-spark-v3.3.3.zip`）；压缩包文件清单按实际内容重写；暂停 / 强制重发命令的目录改为「抖音续火花」；补充说明演练只输入 1 次、真实发送最多重试 3 次。
- 排障手册：去掉已废弃的 `screenshots/` 截图目录与旧版 `ui_find(text)` 校验描述；本机文件夹名示例脱敏；补齐标题空行；新增「十二、过时内容清理（v3.3.3）」。
- README、CHANGELOG、SKILL.md 同步到 v3.3.3。

## 升级方式

覆盖安装即可：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_windows.ps1
```

- 已有 `config.json` 会保留。
- 覆盖后建议双击一次「4_设为每天定时」，让固定启动器 `%LOCALAPPDATA%\DouyinSpark\launcher.py` 更新并重写任务。
- 升级后先跑一次 `py -3.12 douyin_client.py --probe`，确认日志出现「演练通过」。

## 已知限制

- 只支持纯文字/数字；图片、表情、语音不在范围内。
- 暂停是全局的，不支持按好友暂停。
- 仅支持 Windows 10/11 和抖音 PC 客户端；客户端界面大改可能导致脚本失效。
- 平台可能将界面自动化视为非人工操作，存在限流、验证或账号受限风险。

## 文件

- `抖音续火花-v3.3.3.zip`：完整包（源码 + 文档）；GitHub Release 附件名为 `douyin-spark-v3.3.3.zip`
- `使用说明_v3.3.3.pdf`：排版版使用说明；GitHub Release 附件名为 `douyin-spark-manual-v3.3.3.pdf`
- 附件 SHA256 见 Release 正文「附件校验」一节

## 仓库清理

- 仓库和 GitHub Release 只保留 v3.3.3 的说明书与安装包；v3.3.2 的文档、zip、旧 Release 与 tag 已删除。
- 历史版本仍可在 git 提交历史中查看。