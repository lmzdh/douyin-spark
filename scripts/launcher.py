# -*- coding: utf-8 -*-
"""抖音续火花 · 稳定启动器

定时任务不再直接指向 douyin_client.py，而是指向这里。好处：
1. 程序文件夹被改名、挪位置，也能自动找到（先读 install.json，再搜桌面）；
2. 第一次没跑成（电脑刚开机、没联网、抖音没起来…），隔 8 分钟自动重试一次；
3. 锁屏时不会白跑：每 5 分钟试一次，最多等 3 小时，解锁后自动补发；
4. 每一步都记到 %LOCALAPPDATA%\\DouyinSpark\\launcher.log，失败不会“无声无息”。

用法（定时任务里就是这么写的）：
    pythonw.exe launcher.py            # 等同于 --once，真发
    pythonw.exe launcher.py --probe    # 演练，不发消息
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
import winreg
from datetime import datetime
from pathlib import Path

APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DouyinSpark"
APP_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH = APP_DIR / "launcher.log"
RESULT_PATH = APP_DIR / "last_result.txt"
INSTALL_INFO = APP_DIR / "install.json"
PAUSE_PATH = APP_DIR / "pause.json"   # 全局暂停开关（暂停时连客户端都不拉起）

RETRY_WAIT_SECONDS = 8 * 60       # 普通失败后隔 8 分钟再试一次
RUN_TIMEOUT_SECONDS = 30 * 60     # 单次最长跑 30 分钟，防止卡死占着任务
LOCK_RETRY_SECONDS = 5 * 60       # 锁屏时每 5 分钟试一次
LOCK_MAX_SECONDS = 3 * 3600       # 锁屏最多等 3 小时，再晚就不打扰了

_MUTEX_NAME = "Local\\DouyinSparkLauncher"
_mutex_handle = None

_k32 = ctypes.windll.kernel32
_k32.CreateMutexW.restype = ctypes.c_void_p
_k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]


def log(msg: str) -> None:
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
            os.replace(LOG_PATH, APP_DIR / "launcher.log.1")
    except Exception:
        pass
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def write_result(ok: bool, note: str) -> None:
    try:
        RESULT_PATH.write_text(
            f"{datetime.now():%Y-%m-%d %H:%M:%S} {'成功' if ok else '失败'} {note}\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def pause_state() -> tuple[bool, str]:
    """读全局暂停开关。返回 (是否暂停中, 人话说明)。

    - 暂停文件不存在 / 已恢复 → (False, "")
    - 设了恢复时间且已到点 → 自动清除暂停，返回 (False, "")
    - 长期暂停 → (True, "长期暂停（未设置恢复时间）")
    """
    try:
        data = json.loads(PAUSE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return False, ""
    if not data.get("paused"):
        return False, ""
    until = data.get("until")
    if until:
        try:
            dt = datetime.fromisoformat(str(until))
        except Exception:
            return True, f"暂停到 {until}"
        if datetime.now() >= dt:
            try:
                data["paused"] = False
                data["resumed_at"] = datetime.now().isoformat(timespec="seconds")
                data["resumed_reason"] = "到期自动恢复"
                PAUSE_PATH.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except Exception:
                pass
            log(f"暂停已到期（{until}），自动恢复")
            return False, ""
        mins = max(int((dt - datetime.now()).total_seconds() // 60), 1)
        if mins >= 60:
            left = f"还剩约 {mins // 60} 小时 {mins % 60} 分钟"
        else:
            left = f"还剩约 {mins} 分钟"
        return True, f"暂停到 {dt:%Y-%m-%d %H:%M}，{left}"
    return True, "长期暂停（未设置恢复时间）"


def acquire_mutex() -> bool:
    """两个启动器同时跑，会各拉起一个客户端、互相抢鼠标。"""
    global _mutex_handle
    try:
        h = _k32.CreateMutexW(None, False, _MUTEX_NAME)
        if not h:
            return True
        if _k32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            _k32.CloseHandle(h)
            return False
        _mutex_handle = h
        return True
    except Exception:
        return True


def desktop_dirs() -> list[Path]:
    """桌面可能被 OneDrive 重定向，从注册表拿真实路径，别只认 %USERPROFILE%\\Desktop。"""
    dirs: list[Path] = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as k:
            v, _ = winreg.QueryValueEx(k, "Desktop")
            dirs.append(Path(os.path.expandvars(v)))
    except Exception:
        pass
    home = Path.home()
    dirs.append(home / "Desktop")
    if os.environ.get("OneDrive"):
        dirs.append(Path(os.environ["OneDrive"]) / "Desktop")
    dirs.append(Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop")

    uniq: list[Path] = []
    for d in dirs:
        if d not in uniq:
            uniq.append(d)
    return [d for d in uniq if d.is_dir()]


def installed_script() -> Path | None:
    try:
        data = json.loads(INSTALL_INFO.read_text(encoding="utf-8"))
        p = Path(str(data.get("script", "")))
        if p.is_file():
            return p.resolve()
    except Exception:
        pass
    return None


def save_install_info(script: Path) -> None:
    try:
        INSTALL_INFO.write_text(json.dumps({
            "script": str(script.resolve()),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def find_script() -> Path | None:
    """1) 安装时写下的绝对路径；2) 桌面浅层搜索（含 OneDrive 重定向/公共桌面）。"""
    hit = installed_script()
    if hit:
        return hit

    found: list[Path] = []
    for root in desktop_dirs():
        try:
            for pattern in ("douyin_client.py", "*/douyin_client.py",
                            "*/*/douyin_client.py", "*/*/*/douyin_client.py"):
                found += list(root.glob(pattern))
        except Exception:
            continue
    found = [p for p in found if p.is_file()]
    if not found:
        return None

    def rank(p: Path) -> tuple[int, float]:
        name_hit = 1 if "douyin" in str(p.parent).lower() else 0
        try:
            mtime = p.stat().st_mtime
        except Exception:
            mtime = 0.0
        return (name_hit, mtime)

    found.sort(key=rank, reverse=True)
    save_install_info(found[0])
    return found[0]


def pythonw() -> Path:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return exe
    cand = exe.with_name("pythonw.exe")
    return cand if cand.exists() else exe


def run_script(script: Path, extra: list[str], tag: str) -> int:
    cmd = [str(pythonw()), str(script)] + extra
    log(f"[{tag}] 启动：{' '.join(cmd)}")
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(script.parent), timeout=RUN_TIMEOUT_SECONDS)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        log(f"[{tag}] 超时（超过 {RUN_TIMEOUT_SECONDS // 60} 分钟），已放弃")
        return 124
    except Exception as exc:
        log(f"[{tag}] 启动失败：{exc!r}")
        return 125
    log(f"[{tag}] 结束：退出码 {code}，用时 {time.time() - t0:.1f} 秒")
    return code


def main() -> int:
    if sys.version_info < (3, 10):
        log(f"Python 版本过低：{sys.version.split()[0]}，需要 3.10 及以上")
        write_result(False, "Python 版本过低")
        return 3

    # 全局暂停：到点连客户端都不拉起，不点鼠标、不动抖音。
    paused, why = pause_state()
    if paused:
        log(f"已暂停，跳过本次：{why}")
        write_result(True, f"已暂停，跳过本次（{why}）")
        return 0

    if not acquire_mutex():
        log("已有一个启动器在运行，本次退出")
        return 0

    extra = sys.argv[1:] or ["--once"]
    real_send = "--once" in extra

    script = find_script()
    if script is None:
        log("找不到 douyin_client.py（install.json 失效且桌面搜索无结果）")
        write_result(False, "找不到 douyin_client.py")
        return 3
    log(f"使用脚本：{script}")

    code = run_script(script, extra, "第一次")

    # 锁屏：客户端返回 75，意思是“界面被安全桌面挡住了，先别算失败”。
    # 这里每 5 分钟叫醒它一次，解锁后同一次任务就能补发，不用等第二天。
    if code == 75 and real_send:
        t_lock = time.time()
        while code == 75 and time.time() - t_lock < LOCK_MAX_SECONDS:
            paused, why = pause_state()
            if paused:
                log(f"锁屏重试期间进入暂停状态，停止重试：{why}")
                write_result(True, f"已暂停，停止重试（{why}）")
                return 0
            left = int((LOCK_MAX_SECONDS - (time.time() - t_lock)) // 60)
            log(f"锁屏中，{LOCK_RETRY_SECONDS // 60} 分钟后再试（最多再等 {left} 分钟）")
            time.sleep(LOCK_RETRY_SECONDS)
            code = run_script(script, extra, "锁屏重试")
        if code == 75:
            log("锁屏持续超过 3 小时，本次放弃")
            write_result(False, "锁屏超过 3 小时未解锁")
            return 1

    if code != 0 and code != 75 and real_send:
        log(f"第一次没成功，{RETRY_WAIT_SECONDS // 60} 分钟后再试一次")
        time.sleep(RETRY_WAIT_SECONDS)
        paused, why = pause_state()
        if paused:
            log(f"等待重试期间进入暂停状态，放弃重试：{why}")
            write_result(True, f"已暂停，放弃重试（{why}）")
            return 0
        code = run_script(script, extra, "重试")

    ok = code == 0
    write_result(ok, f"退出码 {code}")
    log("结果：" + ("成功" if ok else f"失败（退出码 {code}）"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
