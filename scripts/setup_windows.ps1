# 抖音续火花：一键安装（复制程序 + 依赖 + 桌面快捷方式）
# 用法：powershell -ExecutionPolicy Bypass -File setup_windows.ps1
#      想装到别的位置：-Dir "D:\tools\douyin-spark"
#      快捷方式不放桌面：-ShortcutDir "D:\tools"
#      无人值守安装：-NonInteractive（不等待回车，并跳过自动演练）
#      保留交互但跳过自动演练：-SkipProbe
param(
    [string]$Dir = (Join-Path ([Environment]::GetFolderPath("Desktop")) "抖音续火花"),
    [string]$ShortcutDir = [Environment]::GetFolderPath("Desktop"),
    [switch]$NonInteractive,
    [switch]$SkipProbe
)

$ErrorActionPreference = "Stop"

# 判断当前是否适合弹出“按回车关闭”的暂停：
# - 显式 -NonInteractive 时不暂停；
# - 输入被重定向（CI、定时任务、管道）时不暂停；
# - 普通双击/终端运行仍然暂停，方便看错误。
$script:CanPrompt = $true
if ($NonInteractive) {
    $script:CanPrompt = $false
} else {
    try {
        if ([Console]::IsInputRedirected) { $script:CanPrompt = $false }
    } catch {
        $script:CanPrompt = $false
    }
}

function Pause-IfInteractive {
    param([string]$Prompt = "按回车关闭")
    if ($script:CanPrompt) {
        Read-Host $Prompt
    }
}

$skillRoot = Split-Path $PSScriptRoot -Parent
$srcScript = Join-Path $PSScriptRoot "douyin_client.py"
$srcLauncher = Join-Path $PSScriptRoot "launcher.py"
$srcCfg = Join-Path $skillRoot "assets\config.template.json"
$srcLog = Join-Path $skillRoot "assets\查看今天的日志.bat"

Write-Host "安装到：$Dir"
New-Item -ItemType Directory -Force $Dir | Out-Null
Copy-Item $srcScript $Dir -Force
Write-Host "已复制 douyin_client.py"
if (Test-Path $srcLauncher) {
    Copy-Item $srcLauncher $Dir -Force
    Write-Host "已复制 launcher.py（定时任务用它启动，程序文件夹改名/挪位置也不受影响）"
} else {
    Write-Host "⚠️ 没找到 launcher.py，定时任务可能装不上" -ForegroundColor Yellow
}
if (Test-Path $srcLog) {
    Copy-Item $srcLog $Dir -Force
    Write-Host "已复制 查看今天的日志.bat（双击即可用记事本看日志）"
}

$cfg = Join-Path $Dir "config.json"
$fresh = $false
if (-not (Test-Path $cfg)) {
    $fresh = $true
    if (Test-Path $srcCfg) {
        Copy-Item $srcCfg $cfg
        Write-Host "已生成 config.json（记得改好友昵称和发送时间）"
    } else {
        Write-Host "⚠️ 没找到 config.template.json，请手动创建 config.json" -ForegroundColor Yellow
    }
} else {
    Write-Host "config.json 已存在，保留你原来的设置"
}

# 1) 找 Python（程序要求 3.10 及以上，优先 3.12）
$py = $null
$verArgs = @()
$probe = "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"
if (Test-Path "C:\Windows\py.exe") {
    foreach ($v in @("-3.12", "-3")) {
        & "C:\Windows\py.exe" $v -c $probe 2>$null
        if ($LASTEXITCODE -eq 0) {
            $py = "C:\Windows\py.exe"
            $verArgs = @($v)
            break
        }
    }
}
if (-not $py) {
    $cand = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if ($cand) {
        & $cand -c $probe 2>$null
        if ($LASTEXITCODE -eq 0) { $py = $cand; $verArgs = @() }
    }
}
if (-not $py) {
    Write-Host "❌ 没找到可用的 Python（需要 3.10 或更新，推荐 3.12）" -ForegroundColor Red
    Write-Host "   请到 https://www.python.org/downloads/ 装 Python 3.12，安装时勾选 Add python.exe to PATH，装完重开这个窗口"
    Pause-IfInteractive
    exit 1
}
Write-Host "Python：$py $($verArgs -join '')"

# 2) 装依赖：优先按 requirements.txt 的锁定版本装，避免最新版把环境搞崩
Write-Host "正在安装依赖（首次约 1~3 分钟，请稍等）..."
$req = Join-Path $PSScriptRoot "requirements.txt"
if (Test-Path $req) {
    & $py @verArgs -m pip install --disable-pip-version-check -r $req
} else {
    Write-Host "⚠️ 没找到 requirements.txt，按默认清单安装（版本可能变化）" -ForegroundColor Yellow
    & $py @verArgs -m pip install --disable-pip-version-check pywinauto pyperclip rapidocr-onnxruntime opencv-python pillow numpy
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "❌ 依赖安装失败，请检查网络后重试" -ForegroundColor Red
    Pause-IfInteractive
    exit 1
}
& $py @verArgs -c "import pywinauto, pyperclip, rapidocr_onnxruntime, cv2, PIL, numpy" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "❌ 依赖装上了但导入失败，请把上面的报错发出来" -ForegroundColor Red
    Pause-IfInteractive
    exit 1
}

# 3) 已经填过好友的话，先演练一次确认能认到窗口（不发送任何消息）
#    无人值守（-NonInteractive / 输入被重定向）或显式 -SkipProbe 时跳过：
#    自动演练会还原抖音窗口并模拟点击/粘贴，脚本环境里既没人看结果，也可能卡住。
if (-not $fresh -and -not $SkipProbe -and $script:CanPrompt) {
    Write-Host "正在自检（只会读取界面，不会发消息）..."
    Push-Location $Dir
    try {
        & $py @verArgs douyin_client.py --probe
        if ($LASTEXITCODE -ne 0) {
            Write-Host "⚠️ 自检未通过（退出码 $LASTEXITCODE），安装已完成；建议手动双击「3_演练不发消息」排查。" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "⚠️ 自检出错：$($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "   安装已完成；建议手动双击「3_演练不发消息」排查。" -ForegroundColor Yellow
    } finally {
        Pop-Location
    }
}

# 4) 快捷方式
New-Item -ItemType Directory -Force $ShortcutDir | Out-Null
$shell = New-Object -ComObject WScript.Shell
$items = @(
    @{ Name = "3_演练不发消息.lnk"; Arg = "--probe" },
    @{ Name = "4_设为每天定时.lnk"; Arg = "--install-task" },
    @{ Name = "5_立即发送一次.lnk"; Arg = "--once" },
    @{ Name = "6_暂停自动发送.lnk"; Arg = "--pause" },
    @{ Name = "7_恢复自动发送.lnk"; Arg = "--resume" }
)
foreach ($it in $items) {
    $lnkPath = Join-Path $ShortcutDir $it.Name
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = $py
    $lnk.Arguments = (($verArgs + @("`"$(Join-Path $Dir 'douyin_client.py')`"", $it.Arg)) -join " ")
    $lnk.WorkingDirectory = $Dir
    $lnk.IconLocation = "$env:SystemRoot\System32\shell32.dll,13"
    $lnk.Description = "抖音续火花"
    $lnk.Save()
    Write-Host "已创建快捷方式：$lnkPath"
}

Write-Host ""
Write-Host "✅ 装好了，程序在：$Dir" -ForegroundColor Green
Write-Host "1) 打开 $cfg，把好友昵称和发送时间改成你自己的（用记事本）"
Write-Host "2) 双击「3_演练不发消息」确认一遍——只在输入框里打字，不会发出去"
Write-Host "3) 日志出现「本轮结束，全部成功」后，双击「5_立即发送一次」真发一次"
Write-Host "4) 双击「4_设为每天定时」注册每天自动发送"
Write-Host "5) 要停几天：双击「6_暂停自动发送」（默认一直暂停）；恢复双击「7_恢复自动发送」"
Write-Host "   想暂停固定天数：py -3.12 douyin_client.py --pause 7，或 --pause-until 2026-12-22"
Write-Host ""
Pause-IfInteractive
