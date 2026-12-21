#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
抖音客户端版「续火花」—— 看图操作版
====================================
特点：
1. 抖音可以最小化/缩在托盘放在后台，程序自己还原/最大化窗口，做完再把它正常关闭（不最小化）。
2. 不按窗口大小算坐标，全部靠截屏 + OCR 找到「消息」「好友昵称」「发送消息」
   这些文字的真实位置再点击，窗口拉大拉小都能用。
3. 进入聊天后必须核对顶部标题就是这个人，否则绝不输入，避免发错人。

用法：
    py -3.12 douyin_client.py --probe          # 只输入不发送（演练）
    py -3.12 douyin_client.py --once           # 真正发送一轮
    py -3.12 douyin_client.py --install-task   # 设为每天定时
    py -3.12 douyin_client.py --uninstall-task # 取消定时
    py -3.12 douyin_client.py --pause 7        # 暂停 7 天（不带数字 = 一直暂停）
    py -3.12 douyin_client.py --pause-until 2026-12-22  # 暂停到某天自动恢复
    py -3.12 douyin_client.py --resume         # 恢复每天自动发送
    py -3.12 douyin_client.py --status         # 查看当前是否暂停
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import math
import os
import queue
import random
import subprocess
import sys
import threading
import time
from ctypes import wintypes as wt
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np
import pyperclip
from PIL import Image, ImageGrab
from pywinauto import Desktop

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
LOG_DIR = BASE / "logs"
# 固定目录：程序文件夹被改名/挪走，日志和运行结果也不会丢，定时任务也靠这里找程序
APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DouyinSpark"
SENT_PATH = APP_DIR / "sent.json"     # 谁最近发过，重试时跳过，防止重复发消息
DEDUPE_HOURS = 12                     # 12 小时内发过的人不再重发（跨午夜重试也不会重复）
INSTALL_INFO = APP_DIR / "install.json"
PAUSE_PATH = APP_DIR / "pause.json"   # 全局暂停开关：定时任务到点先看它，暂停中直接跳过

__version__ = "3.3.5"

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32

# 句柄是 64 位指针，别用默认的 c_int 接（截断后 CloseHandle 会失败）
k32.CreateMutexW.restype = wt.HANDLE
k32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
k32.CloseHandle.argtypes = [wt.HANDLE]
u32.OpenInputDesktop.restype = wt.HANDLE
u32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
u32.CloseDesktop.argtypes = [wt.HANDLE]
# 进程路径查询要显式声明类型：HANDLE 是 64 位指针，不声明会按 c_int 截断
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.QueryFullProcessImageNameW.restype = wt.BOOL
k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
# 异步版本不会等目标窗口的线程处理消息：对方界面线程卡住时也不会把我们卡死
u32.ShowWindowAsync.restype = wt.BOOL
u32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]


def _init_dpi() -> None:
    """按显示器分别感知 DPI（Win10 1703+）。多屏不同缩放时，
    旧的 SetProcessDPIAware 会让窗口坐标和截图对不上，点偏。"""
    try:
        u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))   # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)           # PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass


_init_dpi()

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77


def grab_rect(x1: int, y1: int, x2: int, y2: int):
    """跨显示器截图：按虚拟桌面取图再裁剪，副屏的负坐标也能正确截到。
    旧写法 ImageGrab.grab(bbox=...) 只认主屏，抖音放副屏会截出全黑。"""
    try:
        vx = u32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = u32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        img = ImageGrab.grab(all_screens=True)
        return img.crop((int(x1) - vx, int(y1) - vy, int(x2) - vx, int(y2) - vy))
    except TypeError:                     # 老版本 Pillow 没有 all_screens 参数
        return ImageGrab.grab(bbox=(int(x1), int(y1), int(x2), int(y2)))


VK_CTRL, VK_A, VK_V, VK_RETURN, VK_ESC = 0x11, 0x41, 0x56, 0x0D, 0x1B
SW_MAXIMIZE, SW_RESTORE, SW_SHOW = 3, 9, 5
WM_CLOSE = 0x0010
CREATE_NO_WINDOW = 0x08000000

_ocr = None


def ocr_engine():
    global _ocr
    if _ocr is None:
        # 延迟导入：RapidOCR + onnxruntime 光 import 就要 1~2 秒，
        # 放到真正要用的时候再加载，脚本启动快一截
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    return _ocr


# --------------------------------------------------------------------------- #
# 基础
# --------------------------------------------------------------------------- #
def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    handlers = [
        # utf-8-sig：新日志文件开头写 BOM，Windows PowerShell 5.1 的 Get-Content
        # 默认就能正确显示中文（否则会按 GBK 解码成乱码）
        logging.FileHandler(LOG_DIR / f"{datetime.now():%Y-%m-%d}-client.log", encoding="utf-8-sig"),
        logging.StreamHandler(sys.stdout),
    ]
    # 再往固定目录追加一份总账：哪天文件夹被挪走/改名，运行历史也还在。
    # 用轮转句柄，避免 history.log 无限长。
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            APP_DIR / "history.log", maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8"))
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )


def write_result(ok: bool, note: str = "") -> None:
    """把最近一次运行结果写到固定目录，给「查看今天的日志.bat」和排查用。"""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        (APP_DIR / "last_result.txt").write_text(
            f"{datetime.now():%Y-%m-%d %H:%M:%S} {'成功' if ok else '失败'} {note}\n",
            encoding="utf-8",
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 单实例 / 锁屏 / 发送台账
# --------------------------------------------------------------------------- #
_MUTEX_NAME = "Local\\DouyinSparkClient"
_mutex_handle = None


def acquire_single_instance() -> bool:
    """同一时间只允许一个实例。两个进程同时抢鼠标和前台窗口，轻则点乱，
    重则把消息发给错误的人，所以第二个实例必须直接退出。"""
    global _mutex_handle
    try:
        h = k32.CreateMutexW(None, False, _MUTEX_NAME)
        if not h:
            return True
        if k32.GetLastError() == 183:          # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False
        _mutex_handle = h
        return True
    except Exception:
        return True


def session_locked() -> bool:
    """锁屏 / 远程桌面断开时，系统把输入和截屏挡在安全桌面之外，
    这时候硬跑只会“看起来跑了、其实什么都没点到”。"""
    try:
        h = u32.OpenInputDesktop(0, False, 0x0100)   # DESKTOP_SWITCHDESKTOP
        if h:
            u32.CloseDesktop(h)
            return False
        return True
    except Exception:
        return False


def _load_sent() -> dict:
    """{昵称: {"at": ISO时间, "text": 当时发的内容}}，超过 7 天的自动丢弃。"""
    try:
        raw = json.loads(SENT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    cutoff = datetime.now().timestamp() - 7 * 86400
    clean = {}
    for nick, v in raw.items():
        try:
            if isinstance(v, str):                 # 兼容旧格式
                v = {"at": v, "text": ""}
            if datetime.fromisoformat(v["at"]).timestamp() >= cutoff:
                clean[str(nick)] = {"at": v["at"], "text": str(v.get("text", ""))}
        except Exception:
            continue
    return clean


def sent_recently(nick: str, text: str) -> bool:
    entry = _load_sent().get(nick)
    if not entry:
        return False
    if str(entry.get("text", "")) != text:        # 内容改了就要重新发
        return False
    try:
        age = (datetime.now() - datetime.fromisoformat(entry["at"])).total_seconds()
        return age < DEDUPE_HOURS * 3600
    except Exception:
        return False


def mark_sent(nick: str, text: str) -> None:
    data = _load_sent()
    data[nick] = {"at": datetime.now().isoformat(timespec="seconds"), "text": text}
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SENT_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SENT_PATH)                # 原子替换，崩溃也不会写坏台账
    except Exception:
        logging.exception("写发送记录失败（不影响本次发送）")


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 暂停 / 恢复
# 暂停状态放固定目录（%LOCALAPPDATA%\DouyinSpark\pause.json）：
# 程序文件夹改名、重装、覆盖升级都不会把暂停状态弄丢。
def _write_pause(paused: bool, until: datetime | None, reason: str) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "paused": paused,
        "until": until.isoformat(timespec="seconds") if until else None,
        "reason": reason,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    tmp = PAUSE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, PAUSE_PATH)               # 原子替换，断电也不会写出半个文件


def read_pause() -> dict | None:
    """返回仍然有效的暂停信息；到期的暂停会自动清除并返回 None。"""
    try:
        data = json.loads(PAUSE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not data.get("paused"):
        return None
    until = data.get("until")
    if until:
        try:
            if datetime.now() >= datetime.fromisoformat(str(until)):
                _write_pause(False, None, "暂停到期，自动恢复")
                logging.info("暂停已到期（%s），自动恢复", until)
                return None
        except Exception:
            pass
    return data


def pause_status_text() -> str:
    data = read_pause()
    if not data:
        return "当前状态：正常（未暂停），每天到点会自动发送。"
    until = data.get("until")
    if until:
        try:
            dt = datetime.fromisoformat(str(until))
            mins = max(int((dt - datetime.now()).total_seconds() // 60), 1)
            if mins >= 60:
                left = f"还剩约 {mins // 60} 小时 {mins % 60} 分钟"
            else:
                left = f"还剩约 {mins} 分钟"
            return (
                f"当前状态：已暂停\n"
                f"恢复时间：{dt:%Y-%m-%d %H:%M}（{left}）\n"
                f"暂停原因：{data.get('reason') or '未注明'}\n"
                f"恢复方法：双击「7_恢复自动发送」，或运行 --resume"
            )
        except Exception:
            pass
    return (
        f"当前状态：已暂停（长期，未设置恢复时间）\n"
        f"暂停原因：{data.get('reason') or '未注明'}\n"
        f"恢复方法：双击「7_恢复自动发送」，或运行 --resume"
    )


def do_pause(days: str) -> None:
    try:
        n = float(str(days).replace("天", "").strip())
    except Exception:
        n = 0
    if not math.isfinite(n):
        n = 0                                  # --pause 不带天数时是 inf → 长期暂停
    n = min(n, 3650)
    if n > 0:
        until = datetime.now() + timedelta(days=n)
        _write_pause(True, until, f"手动暂停 {n:g} 天")
        print(f"✅ 已暂停每天的自动发送，到 {until:%Y-%m-%d %H:%M} 自动恢复。")
    else:
        _write_pause(True, None, "手动暂停（未设置恢复时间）")
        print("✅ 已暂停每天的自动发送，直到你手动恢复。")
    print("   暂停只拦定时任务；「3_演练不发消息」「5_立即发送一次」仍可手动使用。")


def do_pause_until(text: str) -> None:
    raw = str(text).strip().replace("/", "-")
    dt = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        print("❌ 日期格式不对。示例：--pause-until 2026-12-22 或 --pause-until \"2026-12-22 08:00\"")
        return
    _write_pause(True, dt, f"暂停到 {dt:%Y-%m-%d %H:%M}")
    print(f"✅ 已暂停每天的自动发送，到 {dt:%Y-%m-%d %H:%M} 自动恢复。")


def do_resume() -> None:
    _write_pause(False, None, "手动恢复")
    print("✅ 已恢复每天的自动发送，下一个定时点会正常执行。")


def maybe_pause() -> None:
    try:
        if sys.stdin and sys.stdin.isatty():
            input("\n按回车键关闭窗口...")
    except Exception:
        pass


def click(x: int, y: int) -> None:
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    u32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.06)
    u32.mouse_event(0x0004, 0, 0, 0, 0)


def key(vk: int) -> None:
    u32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.03)
    u32.keybd_event(vk, 0, 2, 0)


def hotkey(mod: int, vk: int) -> None:
    u32.keybd_event(mod, 0, 0, 0)
    time.sleep(0.03)
    u32.keybd_event(vk, 0, 0, 0)
    u32.keybd_event(vk, 0, 2, 0)
    time.sleep(0.03)
    u32.keybd_event(mod, 0, 2, 0)


def paste_text(text: str) -> None:
    """复制 → Ctrl+V → 再把用户原来的剪贴板还回去。"""
    old = None
    try:
        old = pyperclip.paste()
    except Exception:
        pass
    pyperclip.copy(text)
    time.sleep(0.08)
    hotkey(VK_CTRL, VK_V)
    time.sleep(0.22)
    if old is not None:
        try:
            pyperclip.copy(old)
        except Exception:
            pass


def wheel(delta: int, pause: float = 0.35) -> None:
    u32.mouse_event(0x0800, 0, 0, delta, 0)
    time.sleep(pause)


def foreground_title() -> str:
    h = u32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(h, buf, 256)
    return buf.value


# --------------------------------------------------------------------------- #
# 窗口：找窗口 / 还原 / 关闭
# --------------------------------------------------------------------------- #
def _class_of(h: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(h, buf, 256)
    return buf.value


def _title_of(h: int) -> str:
    n = u32.GetWindowTextLengthW(h)
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(h, buf, n + 1)
    return buf.value


def _pid_of(h: int) -> int:
    pid = wt.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


_EXE_CACHE: dict[int, str] = {}


def _exe_of_pid(pid: int) -> str:
    if pid in _EXE_CACHE:
        return _EXE_CACHE[pid]
    name = ""
    try:
        k32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
        if handle:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                name = buf.value
            k32.CloseHandle(handle)
    except Exception:
        name = ""
    _EXE_CACHE[pid] = name
    return name


def _is_douyin_title(h: int) -> bool:
    t = _title_of(h).strip().lower()
    return t in ("抖音", "douyin") or t.startswith("抖音") or t.startswith("douyin")


def _looks_like_main(h: int) -> bool:
    """主窗口的特征：Chromium 窗口 + 面积够大（标题可能是「抖音」，也可能是 douyin）。
    注意：最小化时系统给的是 -32000 这种假坐标，不能拿尺寸判断，否则会漏掉最小化的窗口。"""
    if not _class_of(h).startswith("Chrome_WidgetWin"):
        return False
    if u32.IsIconic(h):
        return True
    r = wt.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    return (r.right - r.left) > 900 and (r.bottom - r.top) > 600


def _is_douyin_window(h: int) -> bool:
    """必须是 douyin.exe 进程自己的窗口。
    抖音 8.8.1 启动时会伴生一个 douyin_widget.exe 的「抖音-记录美好生活」窗口：标题同样以「抖音」开头、
    界面几乎一模一样（图标坐标差 20~30px）。只按标题认窗口会把它当成主窗口，点「消息」必然点空。"""
    exe = _exe_of_pid(_pid_of(h)).lower()
    if exe:
        return exe.endswith("\\douyin.exe")
    return _is_douyin_title(h)          # 查不到进程路径时才退回看标题


def _window_cands() -> list[int]:
    """所有像抖音主窗口的句柄，按「有标题 / 可见 / 没最小化 / 主窗口类 / 面积大」排序。"""
    cands: list[int] = []

    def cb(h, _):
        if _looks_like_main(h) and _is_douyin_window(h):
            if not u32.IsWindowVisible(h) and not _title_of(h).strip():
                return True             # 隐藏且无标题的空壳窗口，不是主界面
            cands.append(h)
        return True

    u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(cb), 0)

    def rank(h: int) -> tuple[int, int, int, int, int]:
        r = window_rect(h, refresh=True)
        return (1 if _is_douyin_title(h) else 0,
                1 if u32.IsWindowVisible(h) else 0,
                0 if u32.IsIconic(h) else 1,
                1 if _class_of(h) == "Chrome_WidgetWin_1" else 0,
                (r[2] - r[0]) * (r[3] - r[1]))

    cands.sort(key=rank, reverse=True)
    return cands


def _main_page_loaded(h: int) -> bool:
    """主窗口的页面已经画出来了：UIA 能查到顶部搜索框 /「精选」/「推荐」/右上角「消息」之一。
    只用来判断「窗口可以接手了」，排版是否稳定由后面的 wait_ui_ready() 再确认。"""
    if not u32.IsWindowVisible(h):
        return False
    if _msg_icon(h) is not None:
        return True
    wr = window_rect(h, refresh=True)
    for e in ui_find(h, "搜索", max_n=4):
        if e.top < wr[1] + 120:
            return True
    return bool(ui_find(h, "精选", max_n=1)) or bool(ui_find(h, "推荐", max_n=1))


def _widget_window_visible() -> bool:
    """抖音启动时伴生的 douyin_widget.exe 窗口（「抖音-记录美好生活」）是不是还在显示。
    它显示期间主窗口排版会先摆一版临时的（图标位置差 20 多像素），它一隐藏排版才定格。"""
    found = [False]

    def cb(w, _):
        try:
            if u32.IsWindowVisible(w) and _exe_of_pid(_pid_of(w)).lower().endswith("\\douyin_widget.exe"):
                found[0] = True
                return False
        except Exception:
            pass
        return True

    try:
        u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(cb), 0)
    except Exception:
        pass
    return found[0]


def _spawn(base: Path) -> None:
    """分离进程启动：不带控制台，脚本退出、窗口关掉都不会牵连它。"""
    subprocess.Popen([str(base)], cwd=str(base.parent),
                     creationflags=0x00000008 | 0x00000200,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True)


def _activate(reason: str) -> bool:
    """再执行一次 douyin.exe：已有实例会收到激活请求，把主窗口显示出来。
    托盘里只剩预热进程（没有任何窗口）时，这是唯一能把界面叫出来的办法。"""
    exe = find_douyin_exe()
    if exe is None:
        return False
    try:
        _spawn(exe)
        logging.info(reason)
        return True
    except Exception:
        return False


def find_window(timeout: float = 75.0) -> int:
    """找真正的抖音客户端主窗口，并等页面元素画出来；等不到就明确报错。
    只认 douyin.exe 的 Chrome_WidgetWin_1 主窗口——启动时伴生的 douyin_widget.exe
    「抖音-记录美好生活」窗口布局不同，绝不能拿来操作。
    冷启动分三段处理：
      1) 进程都没有 → 拉起来；
      2) 进程在、但没有可用窗口（缩在托盘/只剩预热实例）→ 再点一次让它显形；
      3) 窗口有了但页面还没出来 → 继续等（超时 75 秒明确报错）。
    """
    t0 = time.time()
    launched = False
    activates = 0
    last_activate = 0.0
    last_note = 0.0
    last_ocr = 0.0
    relaunch_count = 0
    visible_since: dict[int, float] = {}
    hidden_since: dict[int, float] = {}
    woken_at: dict[int, float] = {}

    while True:
        cands = _window_cands()

        # 最小化 / 托盘里的窗口：还原一次（还原后界面元素树才会恢复）
        if cands and not launched:
            top = cands[0]
            hidden = (not u32.IsWindowVisible(top)) and bool(_title_of(top).strip())
            if (is_minimized(top) or hidden) and not _RESTORED.get(top):
                logging.info("抖音窗口在后台（最小化/托盘），先还原")
                u32.ShowWindowAsync(top, SW_RESTORE)
                u32.ShowWindowAsync(top, SW_SHOW)
                _RESTORED[top] = True
                time.sleep(0.2)

        for h in cands:
            if _main_page_loaded(h):
                if launched or activates:
                    logging.info("冷启动完成：界面就绪，用时 %.1f 秒", time.time() - t0)
                return h

        # 进程拉起来了，但主窗口一直藏着不显示（抖音有时先把界面画在 douyin_widget 伴随窗口里，
        # 主窗口本身不可见）：1.2 秒还不可见就主动显示并最大化把它请出来。
        # 注意用 ShowWindowAsync：ShowWindow 会同步等对方界面线程处理消息，对方卡住时我们也会被卡死。
        now = time.time()
        if cands:
            top = cands[0]
            if not u32.IsWindowVisible(top) and not is_minimized(top):
                first_hidden = hidden_since.setdefault(top, now)
                if now - first_hidden > 1.2 and now - woken_at.get(top, 0.0) > 4.0:
                    logging.info("主窗口一直隐藏着，主动显示并最大化")
                    u32.ShowWindowAsync(top, SW_SHOW)
                    restore(top, focus=False)
                    woken_at[top] = time.time()
            else:
                hidden_since.pop(top, None)

        # 主窗口出来了、却迟迟不把界面元素建出来（有时先由 douyin_widget 窗口显示界面，
        # 主窗口要等被激活/最大化后才加载）：等 3 秒还没内容就主动还原/最大化把它叫醒。
        now = time.time()
        if cands:
            h0 = cands[0]
            if u32.IsWindowVisible(h0):
                first = visible_since.setdefault(h0, now)
                last_wake = woken_at.get(h0, 0.0)
                if now - first > 3.0 and now - last_wake > 6.0 and len(woken_at) < 4:
                    logging.info("主窗口还没加载出界面，先还原/最大化把它激活")
                    restore(h0, focus=False)
                    woken_at[h0] = time.time()

        waited = time.time() - t0

        # 抖音自己启动卡住（进程在、主窗口一直隐藏或界面迟迟不出来，通常是快速重启时偶发）：
        # 14 秒还这样说明这次启动废了，结束进程重新拉起（最多 2 次），别干等 75 秒。
        if (launched and relaunch_count < 2 and _SPAWN_AT[0]
                and time.time() - _SPAWN_AT[0] > 14.0):
            logging.warning("抖音启动卡住了（窗口/界面一直没出来），结束进程重新拉起（第 %d 次）", relaunch_count + 1)
            _kill_douyin_processes()
            time.sleep(0.8)
            exe = find_douyin_exe()
            if exe is not None:
                _spawn(exe)
                _SPAWN_AT[0] = time.time()
                relaunch_count += 1
                visible_since.clear()
                hidden_since.clear()
                woken_at.clear()
                _RESTORED.clear()
                time.sleep(0.2)
                continue

        # 等了 12 秒还查不到界面元素时，用截图识别兜底确认界面已经画出来（UIA 偶发不给数据）
        if cands and waited > 12.0 and waited - last_ocr > 3.0 and u32.IsWindowVisible(cands[0]):
            last_ocr = waited
            h0 = cands[0]
            if pick(read_icons(h0), "消息") is not None or pick(read_rail(h0), "精选") is not None:
                logging.info("界面元素接口查不到内容，用截图识别确认界面已就绪")
                if launched or activates:
                    logging.info("冷启动完成：界面就绪，用时 %.1f 秒", waited)
                return h0
        pids = douyin_pids()

        if not pids:
            if not launched and waited >= 0.3:
                exe = find_douyin_exe()
                if exe is None:
                    raise SystemExit("找不到抖音客户端窗口，请先打开抖音（或在 config.json 里填 douyin_exe）")
                logging.info("没有抖音进程，启动客户端：%s", exe)
                _spawn(exe)
                launched = True
                _LAUNCHED[0] = True
                _SPAWN_AT[0] = time.time()
        elif not launched and waited > 8.0 and activates < 3 and time.time() - last_activate > 4.0:
            # 进程本来就在（托盘预热实例），但一直没有窗口：点它一下把界面叫出来
            if _activate("抖音在托盘里没有窗口，再点一次让它显示出来"):
                activates += 1
                last_activate = time.time()

        if waited > timeout:
            if cands:
                raise SystemExit("抖音窗口起来了，但界面一直没画出来（等了 %.0f 秒）。"
                                 "先手动打开一次抖音，再重新运行本脚本。" % waited)
            raise SystemExit("抖音进程在，但没有窗口（等了 %.0f 秒）。"
                             "请手动点开抖音，或在 config.json 里调大 timeout。" % waited)

        if waited - last_note > 8.0 and waited > 1.0:
            last_note = waited
            logging.info("等待抖音界面…已等 %.0f 秒（候选窗口 %d 个，可见 %d 个）", waited,
                         len(cands), sum(1 for x in cands if u32.IsWindowVisible(x)))

        time.sleep(0.15 if waited < 6 else 0.4)


def find_douyin_exe() -> Path | None:
    """找抖音客户端的 douyin.exe：先看 config.json 里写的，再看正在运行的进程，最后扫常见目录。"""
    try:
        cfg_path = CONFIG_PATH
        if cfg_path.exists():
            p = str(json.loads(cfg_path.read_text(encoding="utf-8")).get("douyin_exe", "")).strip()
            if p and Path(p).exists():
                return Path(p)
    except Exception:
        pass
    for pid in douyin_pids():
        exe = _exe_of_pid(pid)
        if exe and Path(exe).exists():
            return Path(exe)

    home = Path.home()
    fixed = [
        Path(r"C:\Program Files\douyin\douyin.exe"),
        Path(r"C:\Program Files (x86)\douyin\douyin.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "douyin" / "douyin.exe",
    ]
    for p in fixed:
        try:
            if p.exists():
                return p
        except Exception:
            continue

    # 桌面下限定三层深度，不再全盘递归（几千个文件能扫好几秒，冷启动最怕这个）
    desktop = home / "Desktop"
    for pattern in ("*/douyin.exe", "*/*/douyin.exe", "*/*/*/douyin.exe"):
        try:
            for p in desktop.glob(pattern):
                if p.is_file():
                    return p
        except Exception:
            continue
    return None


_RECT: dict[int, tuple[int, int, int, int]] = {}


def window_rect(h: int, refresh: bool = False) -> tuple[int, int, int, int]:
    """窗口位置尺寸（缓存，还原/最大化后刷新一次即可，避免每步都问系统）。
    缓存里如果是最小化时那种 -32000 的假坐标，就重新取一次。"""
    if not refresh:
        cached = _RECT.get(h)
        if cached and cached[0] > -10000 and (cached[2] - cached[0]) > 900:
            return cached
    r = wt.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    _RECT[h] = (r.left, r.top, r.right, r.bottom)
    return _RECT[h]


def is_minimized(h: int) -> bool:
    return bool(u32.IsIconic(h))


def restore(h: int, focus: bool = True) -> None:
    """还原并最大化，顺便抢到前台（focus=False 时只管把窗口拉大，不抢前台）。
    界面是否稳定由 wait_ui_ready() 再确认。
    用 ShowWindowAsync 而不是 ShowWindow：后者会等目标窗口的界面线程处理消息，
    抖音界面线程一旦卡住就会把我们也卡死在这里。"""
    if is_minimized(h):
        u32.ShowWindowAsync(h, SW_RESTORE)
        time.sleep(0.15)
    u32.ShowWindowAsync(h, SW_MAXIMIZE)
    time.sleep(0.1)
    window_rect(h, refresh=True)
    if not focus:
        return
    if u32.GetForegroundWindow() != h:
        fg = u32.GetForegroundWindow()
        tid_fg = u32.GetWindowThreadProcessId(fg, None)
        tid_me = k32.GetCurrentThreadId()
        u32.AttachThreadInput(tid_me, tid_fg, True)
        u32.SetForegroundWindow(h)
        u32.BringWindowToTop(h)
        u32.AttachThreadInput(tid_me, tid_fg, False)
    if u32.GetForegroundWindow() != h:
        u32.keybd_event(0x12, 0, 0, 0)
        u32.keybd_event(0x12, 0, 2, 0)
        u32.SetForegroundWindow(h)
    time.sleep(0.08)
    if u32.GetForegroundWindow() != h:
        logging.warning("没能把抖音切到前台（当前是：%s），点击可能落空", foreground_title())


def _same_app(h1: int, h2: int) -> bool:
    try:
        return _pid_of(h1) == _pid_of(h2)
    except Exception:
        return False


def ensure_foreground(h: int) -> bool:
    """确认抖音在前台（或前台就是它自己的窗口）；不在就抢回来，免得字打到别的窗口里。
    特别注意 Windows 的「搜索/开始」浮层：它一旦挡在前面，粘贴就会跑到搜索框里去。"""
    for attempt in range(3):
        fg = u32.GetForegroundWindow()
        if fg == h or _same_app(fg, h):
            return True
        if attempt == 0 and "CoreWindow" in _class_of(fg):   # 搜索/开始菜单浮层，先按 Esc 关掉
            key(VK_ESC)
            time.sleep(0.2)
            fg = u32.GetForegroundWindow()
        tid_fg = u32.GetWindowThreadProcessId(fg, None)
        tid_me = k32.GetCurrentThreadId()
        u32.AttachThreadInput(tid_me, tid_fg, True)
        u32.SetForegroundWindow(h)
        u32.BringWindowToTop(h)
        u32.AttachThreadInput(tid_me, tid_fg, False)
        if u32.GetForegroundWindow() != h:
            u32.keybd_event(0x12, 0, 0, 0)
            u32.keybd_event(0x12, 0, 2, 0)
            u32.SetForegroundWindow(h)
        time.sleep(0.08)
        fg = u32.GetForegroundWindow()
        if fg == h or _same_app(fg, h):
            return True
        time.sleep(0.08)
    return False


def wait_ui_ready(h: int, timeout: float = 20.0) -> bool:
    """等主窗口界面真的画完、排版稳定，才能开始点。
    刚还原/最大化时抖音会先按「临时布局」摆一版（右上角图标比最终位置偏左 20 多像素），
    伴随的 douyin_widget.exe 窗口一隐藏、排版才定格。判据：
      1) douyin_widget.exe 的窗口已经消失；
      2) 能查到右上角「消息」图标（ListItem 图标框或 Text）；
      3) 连续两次读到的窗口矩形 + 图标矩形完全一致。"""
    t0 = time.time()
    last = None
    ocr_checked = 0.0
    while time.time() - t0 < timeout:
        if not u32.IsWindowVisible(h) or _widget_window_visible():
            last = None
            time.sleep(0.1)
            continue
        wr = window_rect(h, refresh=True)
        e = _msg_icon(h)
        cur = None if e is None else (wr, e.ct, e.left, e.top, e.right, e.bottom)
        if cur is not None and cur == last:
            return True
        last = cur
        now = time.time()
        if cur is None and now - t0 > 6.0 and now - ocr_checked > 1.5:
            # UIA 迟迟查不到（偶发的无障碍树不给数据）：用截图识别兜底确认图标已经在，
            # 后面 open_panel 自己会走截图定位那条路。
            ocr_checked = now
            lines = read_icons(h)
            if any(ln.text == "消息" and ln.cy < wr[1] + 140 and wr[2] - 620 < ln.x1 < wr[2] - 330
                   for ln in lines):
                return True
        time.sleep(0.09)
    return False


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def douyin_pids() -> list[int]:
    """当前所有 douyin.exe 的 PID。
    用 Toolhelp 快照，毫秒级；原来调 tasklist 要 200ms 以上，冷启动时每一步都拖时间。"""
    TH32CS_SNAPPROCESS = 0x00000002
    k = ctypes.windll.kernel32
    k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k.Process32FirstW.restype = wt.BOOL
    k.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    k.Process32NextW.restype = wt.BOOL
    k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]

    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    pids: list[int] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == "douyin.exe":
                pids.append(int(pe.th32ProcessID))
            ok = k.Process32NextW(snap, ctypes.byref(pe))
    except Exception:
        pass
    finally:
        k.CloseHandle(snap)
    return pids


def douyin_running() -> bool:
    """抖音到底有没有在跑（托盘里只剩隐藏窗口也算在跑，所以查进程而不是查窗口）。"""
    return bool(douyin_pids())


def _kill_douyin_processes() -> None:
    """强杀抖音客户端及其伴随进程（重启卡死的抖音、收尾兜底时用）。"""
    for img in ("douyin.exe", "douyin_widget.exe"):
        try:
            subprocess.run(["taskkill", "/IM", img, "/T", "/F"],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass


def close_douyin(h: int = 0) -> None:
    """收尾把抖音正常关闭：像点窗口右上角「×」一样给主窗口发 WM_CLOSE，让抖音自己退出，不再最小化。
    配合抖音设置「设置 → 基本设置 → 关闭设置」里的「退出应用」：选它时点关闭 = 整个抖音退出；
    出厂默认是「最小化到托盘」，那样点关闭只会缩进托盘、进程还在。
    这里发 WM_CLOSE 后等最多 2.5 秒看它退不退：退了就结束；没退再补发一次；
    仍不退（关闭设置被改回「最小化到托盘」等）才结束进程树兜底，并提示去改设置。"""
    _CLOSED[0] = True
    if not douyin_running():
        logging.info("抖音已关闭")
        return

    def _win() -> int:
        if h and u32.IsWindow(h):
            return h
        cands = _window_cands()
        return cands[0] if cands else 0

    w = _win()
    pid = _pid_of(w) if w else 0
    logging.info("收尾：关闭抖音（正常关闭，不最小化）")
    t0 = time.time()
    for attempt in range(2):
        if w:
            try:
                u32.PostMessageW(w, WM_CLOSE, 0, 0)
            except Exception:
                pass
        deadline = time.time() + (2.5 if attempt == 0 else 1.5)
        while time.time() < deadline:
            time.sleep(0.1)
            if pid:
                if pid not in douyin_pids():
                    logging.info("抖音已关闭（正常退出，用时 %.2f 秒）", time.time() - t0)
                    return
            elif not douyin_running():
                logging.info("抖音已关闭（正常退出，用时 %.2f 秒）", time.time() - t0)
                return
        if not w:
            w = _win()
            if w and not pid:
                pid = _pid_of(w)

    # 正常关闭没能让抖音退出：多半是抖音「关闭设置」还是「最小化到托盘」（点关闭只是缩进托盘），
    # 或窗口已经不在了但进程还在。兜底结束进程树，并把原因写进日志。
    logging.warning("发关闭消息后抖音仍未退出（检查抖音：设置 → 基本设置 → 关闭设置 选「退出应用」），改为结束进程兜底")
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        t1 = time.time()
        while time.time() - t1 < 0.8:
            if pid not in douyin_pids():
                break
            time.sleep(0.1)
    if douyin_running():
        for img in ("douyin.exe", "douyin_widget.exe", "douyin_tray.exe"):
            subprocess.run(["taskkill", "/IM", img, "/T", "/F"],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        t2 = time.time()
        while time.time() - t2 < 0.8:
            if not douyin_running():
                break
            time.sleep(0.1)
    logging.info("抖音已关闭" if not douyin_running() else "抖音仍未关闭")


# --------------------------------------------------------------------------- #
# 截图 + OCR
# --------------------------------------------------------------------------- #
class Line:
    __slots__ = ("text", "x1", "y1", "x2", "y2")

    def __init__(self, text, x1, y1, x2, y2):
        self.text, self.x1, self.y1, self.x2, self.y2 = text, x1, y1, x2, y2

    @property
    def cx(self):
        return (self.x1 + self.x2) // 2

    @property
    def cy(self):
        return (self.y1 + self.y2) // 2

    def __repr__(self):
        return f"<{self.text!r} ({self.x1},{self.y1})-({self.x2},{self.y2})>"


OCR_SCALE = 0.8          # 识别前把图缩小一点，速度明显更快，中文标签仍能认准


def read_img(img, ox: int, oy: int) -> list[Line]:
    """识别一张图，坐标换算成屏幕坐标。"""
    if OCR_SCALE != 1.0:
        img = img.resize((max(1, int(img.width * OCR_SCALE)),
                          max(1, int(img.height * OCR_SCALE))), Image.LANCZOS)
    res, _ = ocr_engine()(np.array(img))
    lines = []
    for box, text, _score in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        lines.append(Line(
            str(text).strip(),
            int(min(xs) / OCR_SCALE) + ox, int(min(ys) / OCR_SCALE) + oy,
            int(max(xs) / OCR_SCALE) + ox, int(max(ys) / OCR_SCALE) + oy,
        ))
    return lines


def _grab(h: int, x1: int, y1: int, x2: int, y2: int) -> list[Line]:
    img = grab_rect(x1, y1, x2, y2)
    return read_img(img, int(x1), int(y1))


def read_head(h: int, height: int = 250) -> list[Line]:
    """面板顶部一小块：标题、搜索框、聊天标题（占屏幕面积很小，识别快）。"""
    l, t, r, b = window_rect(h)
    return _grab(h, r - 640, t, r, t + height)


def read_icons(h: int) -> list[Line]:
    """右上角那一排图标：充钻石 / 壁纸 / 通知 / 消息 / 投稿。"""
    l, t, r, b = window_rect(h)
    return _grab(h, r - 900, t, r, t + 170)


def read_rail(h: int) -> list[Line]:
    """左侧导航栏（判断是不是停在首页，看「精选」）。"""
    l, t, r, b = window_rect(h)
    return _grab(h, l, t + 60, l + 340, t + 460)


def wait_for(fn, timeout: float = 2.5, step: float = 0.18):
    """一直试到 fn() 为真，或者超时；比固定 sleep 快得多也稳得多。"""
    end = time.time() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.time() >= end:
            return v
        time.sleep(step)


def pick(lines: list[Line], text: str, min_y: int = 0, max_y: int = 10 ** 9,
         exact: bool = True) -> Line | None:
    """找一行文字，返回最靠上的一处。"""
    cands = []
    for ln in lines:
        if min_y <= ln.cy <= max_y:
            if (ln.text == text) if exact else (text in ln.text):
                cands.append(ln)
    if not cands:
        return None
    cands.sort(key=lambda l: l.cy)
    return cands[0]


# --------------------------------------------------------------------------- #
# 界面动作
# --------------------------------------------------------------------------- #
def ensure_feed(h: int) -> bool:
    """万一抖音停在「壁纸」「个人主页」这类全屏子页面，先点左上角返回回到首页。"""
    l, t, r, b = window_rect(h)
    for _ in range(3):
        lines = read_rail(h)
        if pick(lines, "精选") is not None:
            return True
        if len(lines) < 3:
            # 几乎一个字都没识别到：多半是窗口还没画好，别乱点左上角，等一会再看
            time.sleep(0.6)
            continue
        logging.info("当前不在首页（可能在壁纸/主页等子页面），点左上角返回")
        click(l + 60, t + 48)
        time.sleep(1.0)
    return pick(read_rail(h), "精选") is not None


def wait_open(h: int, timeout: float = 5.0) -> bool:
    """点完轮询面板是否打开。「正在加载」也算打开——接着等列表就行，
    绝不能再点一次「消息」（那是个开关，再点就把面板关了）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if panel_is_open(h) or panel_loading(h):
            return True
        time.sleep(0.05)
    return False


def wait_list_ready(h: int, timeout: float = 10.0) -> bool:
    """等会话列表真的加载完：面板开了但还在转圈时列表是空的，点谁都没用。
    冷启动第一屏要拉网络，6 秒经常不够；等久一点比“关掉重开”快得多。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if list_visible(h) and not panel_loading(h):
            return True
        if not (panel_is_open(h) or panel_loading(h)):
            return False
        time.sleep(0.15)
    return list_visible(h)


def open_panel(h: int) -> bool:
    """打开消息面板。
    右上角「消息」是个开关：面板已经开着、或正在转圈加载时再点一下反而会关掉，所以：
      1) 点之前确认面板确实关着；
      2) 每次点击前都重新查一遍「消息」图标的当前位置（窗口刚还原时排版会变，旧坐标会点空）；
      3) 点完最多等 1 秒，没打开就按最新坐标补点，最多 4 次；UIA 一直拿不到元素才退回截图识别。"""
    if panel_is_open(h):
        return True
    if panel_loading(h):
        # 面板已经在拉了，只是列表还没出来：等它，别碰「消息」
        if wait_open(h, 10.0) and wait_list_ready(h, 10.0):
            return True
        if panel_is_open(h):
            return True

    if on_video_page(h):
        logging.info("当前停在视频详情页，先按 Esc 退回首页")
        back_from_video(h)

    if _LAUNCHED[0] and _SPAWN_AT[0]:
        # 冷启动后前 ~7.5 秒是启动动画，右上角这排图标点了没反应（实测 7.9~8.3 秒才可点）：
        # 与其提前白点几次，不如直接等到可点时刻再点第一下。
        remain = _SPAWN_AT[0] + STARTUP_CLICKABLE_DELAY - time.time()
        if remain > 0:
            time.sleep(remain)

    if not ensure_foreground(h):
        restore(h)
        time.sleep(0.15)

    # 1) 界面元素定位：只认右上角图标区里的「消息」（ListItem 图标框优先，其次 Text）
    last_pt = None
    fails = 0
    moved = 0
    t0 = time.time()
    while fails < 4 and time.time() - t0 < 7.0:
        if panel_is_open(h) or panel_loading(h):
            return True
        e = _msg_icon(h)
        if e is None:
            break
        cx, cy = _msg_click_point(h, e)
        if last_pt is not None and abs(cx - last_pt[0]) + abs(cy - last_pt[1]) > 8:
            # 排版还在动（图标位置变了）：先别点，等它稳定下来按新坐标点
            last_pt = (cx, cy)
            moved += 1
            if moved > 6:
                break
            time.sleep(0.12)
            continue
        last_pt = (cx, cy)
        logging.info("点右上角「消息」图标(%d,%d)", cx, cy)
        click(cx, cy)
        if wait_open(h, 1.0):
            return True
        fails += 1
        time.sleep(0.15)

    # 2) 截图识别兜底（UIA 查不到元素时）
    for _ in range(2):
        if panel_is_open(h) or panel_loading(h):
            return True
        wr = window_rect(h, refresh=True)
        lines = read_icons(h)
        cands = [
            ln for ln in lines
            if ln.text == "消息" and ln.cy < wr[1] + 140
            and wr[2] - 620 < ln.x1 < wr[2] - 330
        ]
        if not cands:
            break
        ln = cands[0]
        # 识别到的是图标下面的文字，可点区域是文字上面那个图标
        logging.info("点右上角「消息」图标(%d,%d)（截图定位）", ln.cx, ln.y1 - 15)
        click(ln.cx, ln.y1 - 15)
        if wait_open(h, 2.5):
            return True

    logging.warning("点「消息」后面板没打开")
    return False


# --------------------------------------------------------------------------- #
# 界面元素（UIA）：放到专用线程里查，带超时，避免偶发的 COM 卡死把整个流程拖住
# --------------------------------------------------------------------------- #
class UiaTimeout(Exception):
    pass


class El:
    """界面元素的纯数据快照（不持有 COM 引用，跨线程安全）。"""
    __slots__ = ("ct", "name", "left", "top", "right", "bottom")

    def __init__(self, ct: str, name: str, left: int, top: int, right: int, bottom: int):
        self.ct, self.name = ct, name
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    @property
    def cx(self) -> int:
        return (self.left + self.right) // 2

    @property
    def cy(self) -> int:
        return (self.top + self.bottom) // 2

    def __repr__(self):
        return f"<{self.ct} {self.name!r} ({self.left},{self.top})-({self.right},{self.bottom})>"


_UIA_TLS = threading.local()
_UIA_Q: "queue.Queue | None" = None
_UIA_LOCK = threading.Lock()
_RAISE = object()


def _uia_wrapper(h: int):
    """当前线程里缓存的窗口 wrapper（同一个线程内复用；COM 对象不跨线程传递）。"""
    dlg = getattr(_UIA_TLS, "dlg", None)
    if dlg is None:
        dlg = {}
        _UIA_TLS.dlg = dlg
        _UIA_TLS.desktop = Desktop(backend="uia")
    w = dlg.get(h)
    if w is None:
        w = _UIA_TLS.desktop.window(handle=h)
        dlg[h] = w
    return w


def _uia_worker_loop(q: "queue.Queue") -> None:
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass
    while True:
        item = q.get()
        if item is None:
            return
        fn, box, ev = item
        try:
            box["v"] = fn()
        except BaseException as exc:      # noqa: BLE001
            box["e"] = exc
        finally:
            ev.set()


def uia_call(fn, timeout: float = 2.5, default=_RAISE):
    """在专用线程里执行 UIA 查询；超时就丢掉这个卡死的线程，下次自动换新线程继续。"""
    global _UIA_Q
    with _UIA_LOCK:
        if _UIA_Q is None:
            _UIA_Q = queue.Queue()
            threading.Thread(target=_uia_worker_loop, args=(_UIA_Q,), daemon=True,
                             name="uia-worker").start()
        q = _UIA_Q
    box: dict = {}
    ev = threading.Event()
    q.put((fn, box, ev))
    if not ev.wait(timeout):
        with _UIA_LOCK:
            if _UIA_Q is q:
                _UIA_Q = None
        if default is _RAISE:
            raise UiaTimeout("界面元素查询超时")
        return default
    if "e" in box:
        if default is _RAISE:
            raise box["e"]
        return default
    return box.get("v")


def _snap(el) -> El:
    ei = el.element_info
    r = el.rectangle()
    return El(ei.control_type or "", (ei.name or "").strip(),
              int(r.left), int(r.top), int(r.right), int(r.bottom))


def ui_find(h: int, title: str, max_n: int = 4) -> list[El]:
    """按名字找界面元素（比截图识别快 5 倍以上）。异常/超时返回空列表。"""
    def job():
        out: list[El] = []
        try:
            for el in _uia_wrapper(h).descendants(title=title):
                try:
                    out.append(_snap(el))
                except Exception:
                    continue
                if len(out) >= max_n:
                    break
        except Exception:
            return []
        return out

    return uia_call(job, timeout=2.0, default=[])


def ui_wait(h: int, title: str, timeout: float = 2.0, max_n: int = 8) -> list[El]:
    """等界面元素出现：刚还原窗口时元素树是空的，轮询几次比直接去截图快得多。"""
    t0 = time.time()
    while True:
        got = ui_find(h, title, max_n)
        if got or time.time() - t0 > timeout:
            return got
        time.sleep(0.1)


def panels_search_el(h: int) -> El | None:
    """面板里的搜索框（左边那个是顶部全局搜索，要排除）。"""
    wr = window_rect(h)
    for e in ui_find(h, "搜索", max_n=6):
        if e.left > wr[2] - 640 and e.top > wr[1] + 60:
            return e
    return None


def chat_input_uia(h: int) -> El | None:
    """聊天页底部的输入框（占位文字「发送消息」）。"""
    wr = window_rect(h)
    for e in ui_find(h, "发送消息", max_n=6):
        if e.bottom > wr[3] - 260 and e.left > wr[2] - 700:
            return e
    return None


def is_chat_page(h: int) -> bool:
    """聊天页：底部有「发送消息」输入框。"""
    return chat_input_uia(h) is not None


def list_visible(h: int, settle: float = 0.0) -> bool:
    """会话列表页：面板顶部有搜索框，且不是聊天页。
    settle>0 时允许等一小会儿：刚做完返回动画的那一瞬间，界面元素会短暂消失。"""
    if panels_search_el(h) is not None and not is_chat_page(h):
        return True
    if settle <= 0:
        return False
    t0 = time.time()
    while time.time() - t0 < settle:
        time.sleep(0.06)
        if panels_search_el(h) is not None and not is_chat_page(h):
            return True
    return False


def panel_is_open(h: int) -> bool:
    """面板开着：要么列表页有搜索框，要么聊天页有输入框。"""
    return chat_input_uia(h) is not None or panels_search_el(h) is not None


_LOADING_CACHE: dict[int, tuple[float, bool]] = {}


def _has_loading_text(h: int, budget: float = 0.8) -> bool:
    """窗口里有没有「私信加载中…」这类元素（结果缓存 0.5 秒）。
    0.6.9 版 pywinauto 的 descendants(title_re=...) 会直接抛异常，所以改成
    遍历元素名做子串匹配。"""
    now = time.time()
    hit = _LOADING_CACHE.get(h)
    if hit and now - hit[0] < 0.5:
        return hit[1]
    wr = window_rect(h)

    def job():
        try:
            for el in _uia_wrapper(h).descendants():
                try:
                    nm = el.element_info.name or ""
                    if "加载中" in nm:
                        r = el.rectangle()
                        if r.left > wr[2] - 700 and r.top < wr[1] + 260:
                            return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    found = bool(uia_call(job, timeout=budget + 0.6, default=False))
    _LOADING_CACHE[h] = (now, found)
    return found


def panel_loading(h: int) -> bool:
    """面板拉出来了、但会话列表还在转圈（「私信加载中…」）。
    这时候界面往往还没有搜索框，光看 panel_is_open 会误判成“没点开”。"""
    if panel_is_open(h):
        return False
    return _has_loading_text(h)


def _msg_icon(h: int) -> El | None:
    """右上角图标区里的「消息」元素：优先 ListItem 图标框（高约 65px），其次文字 Text。"""
    wr = window_rect(h, refresh=True)
    best = None
    for e in ui_find(h, "消息", max_n=8):
        if e.name != "消息":
            continue
        if e.left < wr[2] - 700 or e.top > wr[1] + 160 or e.right > wr[2] + 5:
            continue              # 排除左侧导航/其它区域的「消息」
        if e.ct == "ListItem" and (e.right - e.left) >= 30 and (e.bottom - e.top) >= 30:
            return e
        if e.ct == "Text" and best is None:
            best = e
    return best


def _msg_click_point(h: int, e: El) -> tuple[int, int]:
    """「消息」图标的落点：图标框点正中；只有文字时点文字正上方（图标中心）。
    最后再夹到右上角图标区里，防止任何异常元素把点击带到别处。"""
    wr = window_rect(h)
    if e.ct == "ListItem" or (e.bottom - e.top) > 40:
        cx, cy = e.cx, e.cy
    else:
        cx, cy = e.cx, e.top - 12
    cx = min(max(cx, wr[2] - 560), wr[2] - 360)
    cy = min(max(cy, wr[1] + 20), wr[1] + 70)
    return cx, cy


def on_video_page(h: int) -> bool:
    """是不是误进了视频详情页：面板没开、右上角没有「消息」图标、左侧也没有「精选」。
    注意：首页播放器底部本来就带「倍速」「发一条友好的弹幕吧」，不能拿这些当视频页判据。"""
    if panel_is_open(h) or panel_loading(h):
        return False
    if _msg_icon(h) is not None or ui_find(h, "精选", max_n=1):
        return False
    lines = read_rail(h)
    if len(lines) < 3:                 # 界面还没画好/识别不到，不下结论
        return False
    return pick(lines, "精选") is None


def back_from_video(h: int) -> None:
    """从视频详情页退回首页：先 Esc，不行再点左上角返回。"""
    key(VK_ESC)
    time.sleep(0.5)
    if _msg_icon(h) is None and not ui_find(h, "精选", max_n=1) and pick(read_rail(h), "精选") is None:
        ensure_feed(h)


def chat_header_line(h: int, nickname: str) -> Line | None:
    """聊天页顶部标题那一行（对方昵称）。"""
    wr = window_rect(h)
    for e in ui_find(h, nickname, max_n=8):
        if e.name != nickname:
            continue
        if e.top < wr[1] + 200 and e.left > wr[2] - 640:
            return Line(e.name, e.left, e.top, e.right, e.bottom)
    return None


def chat_header(h: int, nickname: str) -> bool:
    """确认现在正停在这个好友的聊天页（顶部标题是他就行）。"""
    return chat_header_line(h, nickname) is not None

ARROW_DX = (-120, -86, -112, -83)   # 兜底用的相对标题偏移


def arrow_points(h: int, head: Line | None = None) -> list[tuple[int, int]]:
    """聊天页左上角「‹」的候选落点，按可靠度排序。
    消息面板固定贴在窗口右边，返回箭头就钉在窗口右边缘内约 495px 处，
    和昵称长短、有没有等级徽章都无关——比"标题左边 N 像素"稳得多。"""
    wr = window_rect(h)
    cy = head.cy if head is not None else wr[1] + 131
    pts = [(wr[2] - 495, cy), (wr[2] - 488, cy), (wr[2] - 502, cy)]
    if head is not None:
        pts += [(head.x1 + dx, cy) for dx in ARROW_DX]
    return pts


def _header_rows(h: int) -> list[Line]:
    """聊天页顶部那一行（对方昵称），用来定位左边的「‹」。"""
    wr = window_rect(h)
    cand = [
        ln for ln in read_head(h, height=200)
        if ln.x1 > wr[2] - 620 and wr[1] + 80 < ln.cy < wr[1] + 190
        and len(ln.text) >= 2 and ln.text not in ("消息",)
    ]
    cand.sort(key=lambda l: l.cy)
    return cand


def back_to_list(h: int, nickname: str | None = None) -> bool:
    """从聊天页退回消息列表：点左上角「‹」，点完立刻扫，返回动画一结束就往下走。
    落点用"窗口右边缘固定距离"算（见 arrow_points），不随昵称长短漂移；
    点完 0.6 秒内没回到列表就换下一个候选点，已经离开聊天页则立刻停手。"""
    head = chat_header_line(h, nickname) if nickname else None
    if head is None:
        if list_visible(h):
            return True
        return ensure_list(h, nickname)
    for x, y in arrow_points(h, head):
        click(x, y)
        for _ in range(18):           # 每 0.05 秒看一眼，最多等 0.9 秒
            if panels_search_el(h) is not None:
                logging.info("已退回消息列表")
                return True
            time.sleep(0.05)
        head = chat_header_line(h, nickname)
        if head is None:              # 已经不在聊天页了（点偏进了别人的主页），别再乱点
            break
    return ensure_list(h, nickname)


def ensure_list(h: int, nickname: str | None = None) -> bool:
    """保证停在会话列表页：在聊天页就点「‹」退回，面板关了或跑偏就重新打开。"""
    if list_visible(h, settle=0.6):   # 刚返回的那一瞬间元素会闪一下，等一下再判定
        return True
    for _ in range(4):
        if list_visible(h):
            return True
        if is_chat_page(h):
            head = chat_header_line(h, nickname) if nickname else None
            if head is not None:
                heads = [(head.cy, head.x1)]
            else:
                heads = [(ln.cy, ln.x1) for ln in _header_rows(h)]
            moved = False
            for cy, x1 in heads[:1]:
                pts = arrow_points(h, Line("", x1, cy, x1, cy))
                for x, y in pts[:3]:
                    for dy in (0, -12):
                        click(x, y + dy)
                        time.sleep(0.5)
                        if list_visible(h):
                            logging.info("已点左上角「‹」回到会话列表")
                            return True
                        if not is_chat_page(h):
                            moved = True
                            break
                    if moved:
                        break
        # 不是列表也不是聊天：可能面板被关掉，或者跑到了视频页/壁纸/主页
        if on_video_page(h):
            back_from_video(h)
        elif not ui_find(h, "精选", max_n=1) and pick(read_rail(h), "精选") is None:
            ensure_feed(h)
        open_panel(h)
        wait_list_ready(h, 10.0)
    return list_visible(h)


def list_scroll_top(h: int) -> None:
    """把会话列表滚回最上面，收尾时界面好看一点（刚发过的好友就在最前面）。"""
    wr = window_rect(h)
    u32.SetCursorPos(wr[2] - 220, wr[1] + 620)
    for _ in range(7):
        wheel(120 * 12, 0.03)


_SCROLLED = [False]        # 这一轮有没有翻过会话列表（翻过才需要在收尾时滚回顶）
_LAUNCHED = [False]        # 这一轮是不是我们把抖音拉起来的（决定要不要等启动动画放完再点）
_SPAWN_AT = [0.0]          # 本轮拉起抖音客户端的时间戳（冷启动后要等启动动画放完才点得动）
_CLOSED = [False]          # 本轮有没有执行过收尾关闭（run_once 的 finally 关过了，main 就别再关一遍）
STARTUP_CLICKABLE_DELAY = 7.6   # 冷启动后启动动画要放 6 秒多（实测最早 7.9 秒左右开始响应点击），之前点了没反应
_RESTORED: dict[int, bool] = {}   # 已经还原过的窗口（避免反复折腾窗口）


def exit_search(h: int) -> bool:
    """面板要是停在搜索结果页（右上角有「取消」），点一下退出来。"""
    l, t, r, b = window_rect(h)
    for e in ui_find(h, "取消", 3):
        if e.left > r - 700 and e.top < t + 260:
            click(e.cx, e.cy)
            time.sleep(0.4)
            return True
    return False


def find_friend_row(h: int, nickname: str) -> Line | None:
    """在会话列表里找好友那一行。
    注意：列表是虚拟滚动的，没滚到的行虽然能查到元素，坐标却在屏幕外很远的地方，
    所以只认「落在可见区域里」的那一个；找不到就滚回顶部，再一段一段往下翻。"""
    win_top, win_right, win_bottom = window_rect(h)[1], window_rect(h)[2], window_rect(h)[3]

    def row_of(els) -> Line | None:
        best = None
        for e in els:
            if e.name != nickname:
                continue
            if e.right <= win_right - 660:
                continue
            if not (win_top + 180 < e.top < win_bottom - 100):
                continue          # 屏幕外的虚拟元素，不能点
            if e.right - e.left < 20:
                continue
            if best is None or e.top < best.y1:
                best = Line(nickname, e.left, e.top, e.right, e.bottom)
        return best

    def scan() -> Line | None:
        return row_of(ui_find(h, nickname, max_n=10))

    # 刚从后台还原时，界面元素的树还没建好，先等它一下（比滚来滚去快得多）
    # 面板正在「私信加载中」时列表是空的，这里给足 6 秒等列表出来再找
    wait_s = 6.0 if panel_loading(h) else 1.0
    row = row_of(ui_wait(h, nickname, wait_s, max_n=10))
    if row is not None:
        return row
    if exit_search(h):                 # 面板停在搜索页的话，列表里当然找不到人
        row = row_of(ui_find(h, nickname, max_n=10))
        if row is not None:
            return row

    u32.SetCursorPos(win_right - 220, win_top + 620)
    _SCROLLED[0] = True
    for _ in range(7):                 # 滚回列表顶部（更新的会话在上面）
        wheel(120 * 12, 0.04)
    row = scan()
    if row is not None:
        return row
    for _ in range(14):                # 再一段一段往下翻，翻一次就查一次
        wheel(-120 * 4, 0.15)
        row = scan()
        if row is not None:
            return row
    return None


def _placeholder(h: int) -> Line | None:
    """底部输入框的「发送消息」占位文字（界面元素接口，秒回）。"""
    e = chat_input_uia(h)
    if e is None:
        return None
    return Line("发送消息", e.left, e.top, e.right, e.bottom)


def wait_input_stable(h: int, timeout: float = 2.4) -> Line | None:
    """等输入框出现并且位置稳定（连续两次读取一致，再静置 0.12 秒）后返回占位 Line。
    从最小化还原后刚点开聊天时，聊天页还在做滑入动画：元素树已经给出最终坐标，
    但这时点输入框会点不中、粘贴落空（实测要再等零点几秒）。"""
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        ph = _placeholder(h)
        cur = None if ph is None else (ph.x1, ph.y1, ph.x2, ph.y2)
        if cur is not None and cur == last:
            time.sleep(0.12)
            ph2 = _placeholder(h)
            if ph2 is not None and (ph2.x1, ph2.y1, ph2.x2, ph2.y2) == cur:
                return ph2
            last = None
            continue
        last = cur
        time.sleep(0.05)
    return None


def _clean_text(s: str) -> str:
    return (s or "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").strip()


def input_text_is(h: int, text: str, anchor: Line | None = None) -> bool:
    """输入框里现在是不是正好这段文字。
    抖音会把输入内容暴露成一个 Text 元素（同一段文字在历史消息里也会出现），
    所以不能只按名字取前几个，必须把范围收紧到输入框那一行再比对。"""
    l, t, r, b = window_rect(h)
    target = _clean_text(text)
    if not target:
        return False

    if anchor is not None:
        top, bottom = anchor.y1 - 90, anchor.y2 + 40
        left, right = anchor.x1 - 120, r - 300
    else:
        top, bottom = b - 280, b
        left, right = r - 720, r

    def job():
        def hit(el) -> bool:
            try:
                ei = el.element_info
                name = _clean_text(ei.name)
                if name != target:
                    return False
                rr = el.rectangle()
            except Exception:
                return False
            return top <= rr.top and rr.bottom <= bottom and left <= rr.left <= right

        # 精确 Text 查询：不带 max_n，避免历史消息一多就把输入框那一条截掉。
        try:
            for el in _uia_wrapper(h).descendants(control_type="Text", title=text):
                if hit(el):
                    return True
        except Exception:
            pass
        # 兜底：有些版本会把输入内容包在 Group 里，名字尾部带零宽字符。
        try:
            for el in _uia_wrapper(h).descendants(control_type="Group", title=text + "\u200b"):
                if hit(el):
                    return True
        except Exception:
            pass
        return False

    return bool(uia_call(job, timeout=1.6, default=False))


def _chat_bubbles(h: int, text: str) -> list[tuple[int, int, int, int]]:
    """聊天记录区里、内容正好等于 text 的气泡矩形（从上到下排序）。
    只认右侧聊天区里的 Text 元素，用来在发送后确认「气泡真的出现了」。"""
    wr = window_rect(h)
    l, t, r, b = wr
    clean = _clean_text(text)

    def job():
        out: list[tuple[int, int, int, int]] = []
        try:
            for el in _uia_wrapper(h).descendants(control_type="Text", title=text):
                try:
                    if _clean_text(el.element_info.name) != clean:
                        continue
                    rr = el.rectangle()
                    if rr.left > r - 640 and rr.top > t + 140 and rr.bottom < b - 90:
                        out.append((int(rr.left), int(rr.top), int(rr.right), int(rr.bottom)))
                except Exception:
                    continue
        except Exception:
            pass
        out.sort(key=lambda rc: rc[1])
        return out

    return uia_call(job, timeout=1.6, default=[])


def input_point(h: int, ph: Line | None = None) -> tuple[int, int]:
    """输入框里靠最左边、离右边那排按钮（文件夹/表情/发送）足够远的点。
    右边的文件夹图标一碰就会弹出选文件窗口，绝不能点到它。"""
    l, t, r, b = window_rect(h)
    if ph is not None:
        x = ph.x1 + 45              # 占位文字右边一点点：肯定在输入框里，离右边按钮还很远
        y = ph.cy
    else:
        x, y = r - 450, b - 88
    return min(x, r - 300), y       # 兜底：离窗口右边至少留 300px，绝不会碰到文件夹图标


def clear_input(h: int, budget: float = 1.0, ph: Line | None = None,
                click_first: bool = True) -> bool:
    """把输入框清空，并等到「发送消息」占位重新出现。
    刚输入完、焦点还在框里时传 click_first=False，省掉一次点击和等待。"""
    for _ in range(2):
        if click_first:
            x, y = input_point(h, ph or _placeholder(h))
            click(x, y)
            time.sleep(0.12)
        hotkey(VK_CTRL, VK_A)
        time.sleep(0.08)
        key(0x2E)
        if wait_for(lambda: _placeholder(h), timeout=budget, step=0.08):
            return True
        ph = None                     # 没成功就换个落点再来一次
        click_first = True
        time.sleep(0.12)
    return False


def close_stray_dialog(h: int) -> bool:
    """万一误点到了「文件夹」，会弹出选文件窗口，把这种窗口关掉。"""
    found = []

    def cb(w, _):
        try:
            if _class_of(w) == "#32770" and u32.IsWindowVisible(w) and _same_app(w, h):
                found.append(w)
        except Exception:
            pass
        return True

    u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(cb), 0)
    for w in found:
        logging.info("关掉误弹出的选文件窗口")
        u32.PostMessageW(w, 0x0010, 0, 0)      # WM_CLOSE
        time.sleep(0.3)
        if u32.IsWindow(w):
            u32.PostMessageW(w, 0x0010, 0, 0)
            time.sleep(0.2)
    if found:
        ensure_foreground(h)
    return bool(found)


def _bubble_confirm(before: list, after: list, ph_y: int) -> bool:
    """发送后聊天区是否真的多了一条 text 气泡。
    发完聊天记录会自动滚到底：旧气泡整体上移、新气泡出现在输入框正上方。
    判据：气泡数量变了，或（数量相同=有旧气泡滚出可视区时）输入框上方那块出现一条和发送前任何位置都不重合的气泡。"""
    if not after:
        return False
    if len(after) != len(before):
        return True
    near = [b for b in after if ph_y - 240 < b[3] < ph_y - 20]
    if not near:
        return False
    return any(all(abs(b[1] - o[1]) > 12 for o in before) for b in near)


def send_message(h: int, nickname: str, text: str, dry_run: bool) -> str:
    """在已打开的聊天页里输入 / 发送。返回 ok / failed。
    只发 config.json 里写的那串文字：发之前先清空输入框，发之前再核对一遍内容；
    真发时按回车后必须确认「输入框清空 + 聊天区出现新气泡」才返回 ok。"""
    if not ensure_foreground(h):
        logging.warning("抖音没在最前面，先把它切回来")
        restore(h)
        if not ensure_foreground(h):
            logging.error("抖音抢不到前台（当前是：%s），为免把字打到别的窗口，这次不发",
                          foreground_title())
            return "failed"
    close_stray_dialog(h)     # 先把可能误弹的选文件窗口关掉

    # 刚进聊天页时输入框可能还没渲染出来，等它一下；位置稳定下来再动手
    ph = wait_input_stable(h, 2.4)
    if ph is None:
        # 没有占位文字，说明框里有残留内容（上次没发出去的草稿），先清掉
        logging.info("输入框里有残留内容，先清空")
        clear_input(h)
        ph = wait_input_stable(h, 1.5)
    if ph is None:
        logging.error("找不到输入框（也没看到「发送消息」占位文字）")
        return "failed"

    ok = False
    attempts = 1 if dry_run else 3       # 演练只输入一次：通过就退出，失败也不重复打字
    t_verify = time.time()
    time.sleep(0.1)          # 输入框刚挂载好，稍微让它稳定一下
    for attempt in range(attempts):
        if attempt:
            logging.info("输入框内容不对，重试（第 %d 次）", attempt + 1)
            if _placeholder(h) is None:       # 框里有东西（可能只进了一半），先清掉
                clear_input(h, 0.8)
            ph = _placeholder(h)
            if ph is None:
                break
            time.sleep(0.1)
        x, y = input_point(h, ph)
        if attempt == 1:
            x += 60                   # 第二次往里挪一点，依旧不靠近右边那排按钮
        elif attempt == 2:
            x = min(x + 120, window_rect(h)[2] - 420)
        click(x, y)
        time.sleep(0.14 if attempt == 0 else 0.18)
        if not ensure_foreground(h):      # 点完再确认一次，防止焦点漂到别的窗口
            continue
        paste_text(text)
        # 校验：占位消失 + 输入框那一行正好是这段文字（最多等 0.8 秒）
        ok = wait_for(lambda: _placeholder(h) is None and input_text_is(h, text, ph),
                      timeout=0.8, step=0.05)
        if ok:
            break

    if not ok:
        logging.warning("输入框里不是设定的文字，本次%s", "演练结束" if dry_run else "不发")
        clear_input(h)
        return "failed"

    if dry_run:
        clear_input(h, click_first=False)
        logging.info("演练通过：输入框里正是「%s」，已清空，未发送（校验 %.2f 秒）",
                     text, time.time() - t_verify)
        return "ok"

    # ------------------------------------------------------------------ #
    # 真实发送：按完回车不算完，必须确认「输入框被清空 + 聊天区出现新气泡」才算成功。
    # 旧版按完回车就记「已回车发送」并写台账——回车若被吞掉（焦点丢了/被拦截），
    # 输入框里还留着字，日志却写成功、12 小时内还不再补发。
    # ------------------------------------------------------------------ #
    before = _chat_bubbles(h, text)
    t_send = time.time()

    def wait_result(timeout_clear: float = 1.1, timeout_bubble: float = 1.3) -> str:
        """回车后等结果：'ok' = 已清空且出现新气泡；'cleared' = 清空了但没等到气泡；'no_clear' = 没发出去。"""
        t0 = time.time()
        while time.time() - t0 < timeout_clear:
            if _placeholder(h) is not None:
                break
            time.sleep(0.04)
        else:
            return "no_clear"
        t1 = time.time()
        while time.time() - t1 < timeout_bubble:
            if _bubble_confirm(before, _chat_bubbles(h, text), ph.y1):
                return "ok"
            time.sleep(0.07)
        return "cleared"

    key(VK_RETURN)
    res = wait_result()
    if res == "no_clear":
        # 回车没反应：多半是焦点掉了，点回输入框再按一次
        logging.info("回车后输入框没清空，点回输入框再按一次回车")
        x, y = input_point(h, ph)
        click(x, y)
        time.sleep(0.12)
        key(VK_RETURN)
        res = wait_result()
    if res == "no_clear":
        logging.info("回车仍无效，改按 Ctrl+回车")
        hotkey(VK_CTRL, VK_RETURN)
        res = wait_result()
    if res == "no_clear":
        logging.info("Ctrl+回车仍无效，改点右下角发送按钮")
        click(window_rect(h, refresh=True)[2] - 66, ph.cy + 20)
        res = wait_result(timeout_clear=1.4)

    if res == "cleared":
        # 输入框清空了但气泡还没读到：界面树可能慢半拍，再复核一会儿
        for _ in range(8):
            time.sleep(0.12)
            if _bubble_confirm(before, _chat_bubbles(h, text), ph.y1):
                res = "ok"
                break
    if res == "ok":
        logging.info("已发送并确认：%s（发送确认 %.2f 秒）", text, time.time() - t_send)
        return "ok"
    if res == "cleared":
        logging.error("输入框已清空，但聊天记录里没看到「%s」这条新消息，无法确认是否发出", text)
        return "failed"
    logging.error("「%s」没有发出去（输入框里的字还在），清空输入框，本次不算成功", text)
    clear_input(h, click_first=False)
    return "failed"


def open_chat(h: int, nickname: str) -> bool:
    """回到列表 → 找到好友 → 点开聊天 → 核对标题。"""
    for attempt in range(2):
        if not ensure_list(h, nickname):
            logging.error("退不回会话列表，跳过「%s」", nickname)
            return False
        row = find_friend_row(h, nickname)
        if row is None:
            logging.error("会话列表里找不到「%s」", nickname)
            return False
        click(row.x1 + 60, row.cy)      # 点在昵称那一块，命中率最高
        ok = False
        for _ in range(10):           # 点完立刻确认，标题一出来就走
            if chat_header(h, nickname):
                ok = True
                break
            time.sleep(0.08)
        if ok:
            logging.info("已进入「%s」的聊天页", nickname)
            return True
        if attempt == 0:
            logging.warning("点开「%s」没成功，重试一次", nickname)
    logging.error("没能进入「%s」的聊天页，为防发错人，本轮跳过", nickname)
    return False


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_once(cfg: dict, dry_run: bool = False,
             ignore_ledger: bool = False) -> tuple[bool, str]:
    t0 = time.time()
    _LAUNCHED[0] = False
    _SPAWN_AT[0] = 0.0
    _CLOSED[0] = False
    _RESTORED.clear()
    h = find_window()
    _RECT.clear()
    _SCROLLED[0] = False
    try:
        restore(h)
        if not wait_ui_ready(h, 20.0):
            logging.warning("界面还没就绪，再给 15 秒…")
            if not wait_ui_ready(h, 15.0):
                return False, "抖音界面没有就绪（等不到右上角「消息」图标）"
        last_nick = None
        if not panel_is_open(h):
            # 先直接点「消息」，成不了再判断是不是停在壁纸/主页（省掉一次识别）
            if not open_panel(h):
                ensure_feed(h)
                if not open_panel(h):
                    return False, "打不开消息面板"
        ensure_list(h)      # 面板如果停在上一次的聊天页，先退回列表
        delay = cfg.get("random_delay_seconds", [4, 10])
        todo = [i for i in cfg["messages"]
                if str(i.get("nickname", "")).strip() and str(i.get("text", ""))]

        # 台账：12 小时内已经发过的人先剔掉。重试只补没发出去的，
        # 避免「前 3 个成功、第 4 个失败 → 重试时前 3 个又收一遍」。
        if dry_run or ignore_ledger:
            pending, skipped = list(todo), []
        else:
            pending, skipped = [], []
            for item in todo:
                nick = str(item.get("nickname", "")).strip()
                text = str(item.get("text", ""))
                (skipped if sent_recently(nick, text) else pending).append(item)
        if skipped:
            logging.info("%d 小时内已发过，跳过：%s", DEDUPE_HOURS,
                         "、".join(str(i.get("nickname", "")).strip() for i in skipped))

        sent_ok = 0
        failed: list[str] = []
        on_list = False
        for idx, item in enumerate(pending):
            nick = str(item.get("nickname", "")).strip()
            text = str(item.get("text", ""))
            logging.info("处理好友：%s", nick)
            t_friend = time.time()
            try:
                if not open_chat(h, nick):
                    failed.append(f"{nick}（找不到会话）")
                    if idx < len(pending) - 1:
                        time.sleep(random.uniform(float(delay[0]), float(delay[1])))
                    continue
                res = send_message(h, nick, text, dry_run)
                if res != "ok":
                    failed.append(f"{nick}（{res}）")
                    logging.error("给「%s」发送没成功（%s）", nick, res)
                else:
                    sent_ok += 1
                    if not dry_run:
                        mark_sent(nick, text)   # 发一个记一个，中途崩溃也不会重复
                last_nick = nick
                logging.info("「%s」处理完成，用时 %.2f 秒", nick, time.time() - t_friend)
            except Exception as exc:
                failed.append(f"{nick}（异常）")
                logging.exception("给 %s 发送出错：%s", nick, exc)
            # 发完立刻退回消息列表；只有后面还有好友时才等那 2~4 秒
            on_list = back_to_list(h, nick)
            if idx < len(pending) - 1:
                time.sleep(random.uniform(float(delay[0]), float(delay[1])))
        # 收尾：停在消息列表最上面
        if not on_list and not list_visible(h):
            back_to_list(h, last_nick)
        if _SCROLLED[0]:
            list_scroll_top(h)

        parts = []
        if sent_ok:
            parts.append(f"本次成功 {sent_ok} 人")
        if skipped:
            parts.append(f"跳过 {len(skipped)} 人（{DEDUPE_HOURS} 小时内已发）")
        if failed:
            parts.append("失败：" + "、".join(failed))
        if not parts:
            parts.append("没有可发送的好友")
        summary = f"{len(todo)} 人：" + "；".join(parts)
        ok_all = not failed
        logging.info("本轮结束，%s（用时 %.1f 秒）", "全部成功" if ok_all else "有失败项",
                     time.time() - t0)
        return ok_all, summary
    finally:
        # 收尾：无论开跑前抖音是什么状态（前台开着 / 最小化 / 托盘 / 没开），统一正常关闭，不再最小化
        close_douyin(h)


def _install_launcher() -> Path:
    """把启动器放到固定目录。定时任务只认这个路径：
    以后程序文件夹改名、挪位置，任务照样能跑（启动器会自己在桌面找到 douyin_client.py）。"""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    src = BASE / "launcher.py"
    dst = APP_DIR / "launcher.py"
    if src.exists():
        # 按字节复制，别让换行符被改写（否则两处文件哈希对不上，排查时容易怀疑人生）
        dst.write_bytes(src.read_bytes())
    elif not dst.exists():
        raise SystemExit("找不到 launcher.py，没法安装定时任务（请重新解压完整压缩包）")
    return dst


def write_install_info() -> None:
    """把脚本绝对路径写到固定目录。启动器优先读它，桌面被 OneDrive 重定向、
    或者程序被装到 D 盘时，就不至于“找不到脚本”。"""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        INSTALL_INFO.write_text(json.dumps({
            "script": str((BASE / "douyin_client.py").resolve()),
            "version": __version__,
            "installed_at": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logging.exception("写 install.json 失败（启动器会退回到桌面搜索）")


def install_task(cfg: dict) -> None:
    hhmm = str(cfg.get("time", "09:00"))
    name = str(cfg.get("task_name", "DouyinSpark"))
    launcher = _install_launcher()
    # 用 Python 安装目录里的 pythonw.exe：不带黑窗口，到点不会弹控制台抢焦点。
    # 不用 C:\Windows\pyw.exe —— 实测这台机器上它会卡死（进程挂着、脚本根本没启动）。
    pw = Path(sys.executable).with_name("pythonw.exe")
    exe = pw if pw.exists() else Path(sys.executable)
    tr = f'"{exe}" "{launcher}"'
    cmd = ["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", hhmm, "/TN", name, "/TR", tr]
    logging.info("创建计划任务：%s 每天 %s → %s", name, hhmm, tr)
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="gbk", errors="ignore")
    if res.returncode == 0:
        # 顺便关掉「用电池时不启动 / 切换电池就停止」，不然笔记本拔了电源就不跑了
        ps = (
            "$n='%s';"
            "try{"
            "$s=Get-ScheduledTask -TaskName $n;"
            "$s.Settings.DisallowStartIfOnBatteries=$false;"
            "$s.Settings.StopIfGoingOnBatteries=$false;"
            "$s.Settings.ExecutionTimeLimit='PT6H';"
            "$s.Settings.StartWhenAvailable=$true;"
            "$s.Settings.WakeToRun=$true;"
            "Set-ScheduledTask -TaskName $n -Settings $s.Settings | Out-Null"
            "}catch{}" % name
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        write_install_info()
        print(f"\n✅ 已设定：每天 {hhmm} 自动给好友发消息（任务名 {name}）")
        print(f"   任务指向稳定启动器：{launcher}")
        print("   程序文件夹以后改名/挪位置也不影响；失败会自动重试一次，记录在：")
        print(f"   {APP_DIR}\\launcher.log")
    else:
        print(f"\n❌ 创建失败：{res.stdout}{res.stderr}")


def uninstall_task(cfg: dict) -> None:
    name = str(cfg.get("task_name", "DouyinSpark"))
    subprocess.run(["schtasks", "/Delete", "/F", "/TN", name], capture_output=True, text=True)
    print(f"已删除计划任务：{name}")


def main() -> int:
    ap = argparse.ArgumentParser(description="抖音客户端版续火花（看图操作）", allow_abbrev=False)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--probe", action="store_true", help="只输入不发送，验证界面")
    g.add_argument("--once", action="store_true", help="真正发送一轮")
    g.add_argument("--install-task", action="store_true", help="设为每天定时")
    g.add_argument("--uninstall-task", action="store_true", help="取消每天定时")
    g.add_argument("--pause", nargs="?", const="inf", metavar="DAYS",
                   help="暂停每天的自动发送；可带天数（--pause 7），不带天数 = 一直暂停")
    g.add_argument("--pause-until", metavar="DATE",
                   help="暂停到某天自动恢复，如 --pause-until 2026-12-22")
    g.add_argument("--resume", action="store_true", help="恢复每天的自动发送")
    g.add_argument("--status", action="store_true", help="查看当前是否暂停")
    ap.add_argument("--force", action="store_true",
                    help=f"忽略“{DEDUPE_HOURS} 小时内已发过”的记录，强制再发一次")
    args = ap.parse_args()

    setup_logging()
    logging.info("抖音续火花 v%s 启动", __version__)

    # 暂停/恢复/状态：不依赖 config.json，也不受单实例锁影响，
    # 程序正在跑的时候也能随时暂停“以后的定时任务”。
    if args.status:
        print(pause_status_text())
        return 0
    if args.pause is not None:
        do_pause(args.pause)
        return 0
    if args.pause_until:
        do_pause_until(args.pause_until)
        return 0
    if args.resume:
        do_resume()
        return 0

    t_boot = time.time()
    cfg = load_config()
    logging.info("参数解析完成，用时 %.1f 秒", time.time() - t_boot)
    paused = read_pause()
    if paused:
        logging.info("当前处于暂停状态（%s）：定时任务会被跳过，本次手动执行照常",
                     paused.get("reason") or "未注明")
    if args.install_task:
        install_task(cfg)
        return 0
    if args.uninstall_task:
        uninstall_task(cfg)
        return 0

    # 单实例：两个进程同时抢鼠标和前台窗口，可能把消息发给错误的人
    if not acquire_single_instance():
        logging.warning("已有另一个实例在运行，本次退出（避免两个进程抢鼠标）")
        write_result(True, "已有实例在运行，本次跳过")
        return 0

    # 锁屏 / 远程断开：输入和截图都被系统挡在安全桌面外，硬跑只会白跑
    if session_locked():
        logging.warning("当前是锁屏或安全桌面，界面无法操作，本次延后")
        write_result(False, "锁屏未解锁，延后重试")
        return 75

    ok = False
    summary = "未执行"
    try:
        ok, summary = run_once(cfg, dry_run=args.probe, ignore_ledger=args.force)
    except BaseException as exc:
        # 包括 find_window() 超时抛出的 SystemExit("...")：把原因写进 last_result.txt，
        # 再原样抛出，让 _entry() 给出非 0 退出码。
        summary = f"异常退出：{exc}"
        logging.exception("本轮异常退出")
        raise
    finally:
        # 万一中途异常退出（比如 find_window 超时，run_once 的 finally 还没轮到）：也把抖音关掉
        if not _CLOSED[0] and douyin_running():
            cands = _window_cands()
            close_douyin(cands[0] if cands else 0)
        write_result(ok, ("演练：" if args.probe else "") + summary)
    # 退出码给启动器看：0 = 成功，2 = 有失败项（只补发没发出去的人），75 = 锁屏延后
    return 0 if ok else 2


def _entry() -> int:
    """进程入口：把 main() 的返回值 / 异常统一换算成进程退出码。

    0 = 成功，2 = 有失败项，75 = 锁屏延后，1 = 异常或 find_window 超时这类中止。
    注意：绝不能在这里把 SystemExit 吞掉后让进程以 0 退出 —— 启动器只看退出码，
    一旦失败被记成 0，8 分钟重试和锁屏 5 分钟轮询就全部不会触发。
    """
    import traceback

    code = 1
    try:
        code = int(main())
    except SystemExit as exc:
        if isinstance(exc.code, int):
            code = exc.code
        elif exc.code is None:
            code = 0
        else:
            logging.error("已停止：%s", exc.code)
            code = 1
    except Exception:
        try:
            traceback.print_exc()
        except Exception:
            pass
        logging.exception("入口异常退出")
        code = 1
    try:
        maybe_pause()
    except Exception:
        pass
    return code


if __name__ == "__main__":
    sys.exit(_entry())
