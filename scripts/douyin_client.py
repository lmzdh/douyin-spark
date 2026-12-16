#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
抖音客户端版「续火花」—— 看图操作版
====================================
特点：
1. 抖音可以最小化放在后台，程序自己还原/最大化窗口，做完再最小化回去。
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
STATE_DIR = APP_DIR / "state"
SENT_PATH = APP_DIR / "sent.json"     # 谁最近发过，重试时跳过，防止重复发消息
DEDUPE_HOURS = 12                     # 12 小时内发过的人不再重发（跨午夜重试也不会重复）
INSTALL_INFO = APP_DIR / "install.json"
PAUSE_PATH = APP_DIR / "pause.json"   # 全局暂停开关：定时任务到点先看它，暂停中直接跳过

__version__ = "3.3.2"

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32

# 句柄是 64 位指针，别用默认的 c_int 接（截断后 CloseHandle 会失败）
k32.CreateMutexW.restype = wt.HANDLE
k32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
k32.CloseHandle.argtypes = [wt.HANDLE]
u32.OpenInputDesktop.restype = wt.HANDLE
u32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
u32.CloseDesktop.argtypes = [wt.HANDLE]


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
SW_MAXIMIZE, SW_MINIMIZE, SW_RESTORE, SW_SHOW = 3, 6, 9, 5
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


def warm_ocr() -> None:
    """后台把 OCR 引擎和第一次推理先跑一遍，省掉用的时候现加载的 1~2 秒。"""
    try:
        eng = ocr_engine()
        eng(np.full((64, 64, 3), 255, dtype=np.uint8))
    except Exception:
        pass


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
        STATE_DIR.mkdir(parents=True, exist_ok=True)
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
# 窗口：找窗口 / 还原 / 最小化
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
    """标题像抖音，或者干脆就是 douyin.exe 的窗口（托盘时标题会变空）。"""
    if _is_douyin_title(h):
        return True
    return _exe_of_pid(_pid_of(h)).lower().endswith("douyin.exe")


def _window_cands() -> list[int]:
    """所有像抖音主窗口的句柄，按「有标题 / 没最小化 / 面积大」排序。"""
    cands: list[int] = []

    def cb(h, _):
        if _looks_like_main(h) and _is_douyin_window(h):
            cands.append(h)
        return True

    u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(cb), 0)

    def rank(h: int) -> tuple[int, int, int]:
        r = window_rect(h, refresh=True)
        return (1 if _title_of(h).strip() else 0,
                0 if u32.IsIconic(h) else 1,
                (r[2] - r[0]) * (r[3] - r[1]))

    cands.sort(key=rank, reverse=True)
    return cands


_UI_CACHE: dict[int, tuple[float, bool]] = {}
_OCR_AT: dict[int, float] = {}


def _uia_has_ui(h: int) -> bool:
    """用界面元素接口查（界面建树完成后每次只要 20ms 左右）。
    注意：这版 pywinauto 的 UIA 后端不支持 title_re，只能逐个名字查。"""
    for name in ("精选", "消息", "搜索"):
        try:
            if ui_window(h).descendants(title=name)[:1]:
                return True
        except Exception:
            continue
    return False


def _painted(h: int) -> bool:
    """窗口是不是已经画上东西了：纯黑/纯白的空壳方差接近 0。
    只截 300×340 一小块，10 毫秒级，用来挡掉没必要的 OCR。"""
    try:
        l, t, r, b = window_rect(h)
        img = grab_rect(l + 40, t + 80, l + 340, t + 420).convert("RGB")
        return float(np.asarray(img).std()) > 8.0
    except Exception:
        return False


def _ocr_has_ui(h: int) -> bool:
    """截图识别左侧导航（340×400 一小块）。
    冷启动时无障碍树可能还没建好，用它兜底判断界面到底画出来没有。"""
    try:
        for ln in read_rail(h):
            t = ln.text.replace(" ", "")
            if "精选" in t or t in ("消息", "搜索"):
                return True
    except Exception:
        pass
    return False


def _has_ui(h: int, force: bool = False) -> bool:
    """窗口里真的画出了界面才算数：能看到「消息」「搜索」或「精选」。
    刚启动的抖音会先冒出几个空壳窗口（其中一个整块全黑），绑到它上面怎么点都没用。
    顺序：UIA（最快）→ 画没画（10ms）→ OCR（慢，1.5 秒最多一次）。"""
    if not u32.IsWindowVisible(h):
        return False
    now = time.time()
    hit = _UI_CACHE.get(h)
    if hit and not force and now - hit[0] < 0.5:
        return hit[1]
    ok = _uia_has_ui(h)
    if not ok and (force or now - _OCR_AT.get(h, 0.0) > 1.5) and _painted(h):
        _OCR_AT[h] = now
        ok = _ocr_has_ui(h)
    _UI_CACHE[h] = (now, ok)
    return ok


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
    """找真正的抖音主窗口；等不到就明确报错，绝不拿空壳顶替。
    冷启动分三段处理：
      1) 进程都没有 → 拉起来；
      2) 进程在、但没有可用窗口（缩在托盘/只剩预热实例）→ 再点一次让它显形；
      3) 窗口有了但界面没画完 → 等「精选/消息/搜索」出现（UIA 快查 + OCR 兜底）。
    """
    t0 = time.time()
    launched = False
    activates = 0
    last_activate = 0.0
    last_note = 0.0

    while True:
        cands = _window_cands()

        # 最小化 / 托盘里的窗口：还原一次。只碰「本来就有界面」的那个，
        # 预热空壳窗口一旦显示出来就是一块黑屏，交给后面的激活步骤处理。
        if cands and not launched:
            top = cands[0]
            hidden = (not u32.IsWindowVisible(top)) and bool(_title_of(top).strip())
            if hidden and not _uia_has_ui(top):
                hidden = False
            if (is_minimized(top) or hidden) and not _RESTORED.get(top):
                logging.info("抖音窗口在后台（最小化/托盘），先还原")
                u32.ShowWindow(top, SW_RESTORE)
                u32.ShowWindow(top, SW_SHOW)
                _RESTORED[top] = True
                time.sleep(0.25)

        for h in cands:
            if _has_ui(h):
                if launched or activates:
                    logging.info("冷启动完成：界面就绪，用时 %.1f 秒", time.time() - t0)
                return h

        waited = time.time() - t0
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
        elif not launched and waited > 8.0 and activates < 3 and time.time() - last_activate > 4.0:
            # 进程本来就在（托盘预热实例），但一直没有「画好界面」的窗口：点它一下把界面叫出来
            if _activate("抖音在托盘里没有窗口，再点一次让它显示出来"):
                activates += 1
                last_activate = time.time()
                _UI_CACHE.clear()

        if waited > timeout:
            if cands:
                raise SystemExit("抖音窗口起来了，但界面一直没画出来（等了 %.0f 秒）。"
                                 "先手动打开一次抖音，再重新运行本脚本。" % waited)
            raise SystemExit("抖音进程在，但没有窗口（等了 %.0f 秒）。"
                             "请手动点开抖音，或在 config.json 里调大 timeout。" % waited)

        if waited - last_note > 8.0 and waited > 1.0:
            last_note = waited
            logging.info("等待抖音界面…已等 %.0f 秒", waited)

        time.sleep(0.2 if waited < 6 else 0.45)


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


def restore(h: int) -> None:
    """还原并最大化，顺便抢到前台。"""
    if is_minimized(h):
        u32.ShowWindow(h, SW_RESTORE)
        time.sleep(0.2)
    u32.ShowWindow(h, SW_MAXIMIZE)
    time.sleep(0.25)
    window_rect(h, refresh=True)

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
    time.sleep(0.2)
    if u32.GetForegroundWindow() != h:
        logging.warning("没能把抖音切到前台（当前是：%s），点击可能落空", foreground_title())

    # 刚还原时窗口可能还没画出来（全黑），这时点什么都白点：只等，不动窗口。
    # 以前这里会「最小化→还原」抢救一次，结果把 Chromium 的界面打成全黑，
    # 还多显示出一个没有内容的壳窗口（就是那个黑屏窗口），已去掉这一步。
    if not wait_panel_ready(h, 2.0):
        logging.info("窗口还没画好，继续等（刚启动的客户端要十几秒），期间不折腾窗口")
        if wait_panel_ready(h, 12.0):
            return
        logging.warning("等了 14 秒界面还没出来，交给后面的流程再判断")


def _same_app(h1: int, h2: int) -> bool:
    try:
        return _pid_of(h1) == _pid_of(h2)
    except Exception:
        return False


def ensure_foreground(h: int) -> bool:
    """确认抖音在前台（或前台就是它自己的窗口）；不在就抢回来，免得字打到别的窗口里。
    特别注意 Windows 的「搜索/开始」浮层：它一旦挡在前面，粘贴就会跑到搜索框里去。"""
    fg = u32.GetForegroundWindow()
    if fg == h or _same_app(fg, h):
        return True
    if "CoreWindow" in _class_of(fg):      # 系统的搜索/开始菜单浮层，先按 Esc 关掉
        key(VK_ESC)
        time.sleep(0.25)
    tid_fg = u32.GetWindowThreadProcessId(fg, None)
    tid_me = k32.GetCurrentThreadId()
    u32.AttachThreadInput(tid_me, tid_fg, True)
    u32.SetForegroundWindow(h)
    u32.BringWindowToTop(h)
    u32.AttachThreadInput(tid_me, tid_fg, False)
    time.sleep(0.12)
    fg = u32.GetForegroundWindow()
    return fg == h or _same_app(fg, h)


def wait_panel_ready(h: int, timeout: float = 2.5) -> bool:
    """等界面真的画出来：能看到「消息」「搜索」或「精选」其中之一。
    只认窗口存在是不够的——刚启动时那个窗口可能整块全黑，里面什么都没有。"""
    t0 = time.time()
    while True:
        if _has_ui(h):
            return True
        if time.time() - t0 > timeout:
            return False
        time.sleep(0.1)


def minimize(h: int) -> None:
    u32.ShowWindow(h, SW_MINIMIZE)
    logging.info("已把抖音最小化回后台")
    time.sleep(0.15)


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


def close_douyin(h: int) -> None:
    """把抖音彻底关掉：先礼貌关窗口，3 秒还不走就直接结束进程树。"""
    if not douyin_running():
        logging.info("抖音已关闭")
        return
    logging.info("抖音开跑前本来没开着，收尾把它关掉")
    try:
        if h:
            u32.PostMessageW(h, WM_CLOSE, 0, 0)
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < 1.6:
        time.sleep(0.2)
        if not douyin_running():
            logging.info("抖音已关闭")
            return
    pid = _pid_of(h) if h else 0
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        time.sleep(0.8)
    if douyin_running():
        subprocess.run(["taskkill", "/IM", "douyin.exe", "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        time.sleep(0.5)
    logging.info("抖音已关闭")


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


def shot(h: int, right_width: int | None = None):
    """截取窗口（可只截右侧一竖条），返回 (图片, 原图左上角坐标)。"""
    l, t, r, b = window_rect(h)
    if right_width:
        l = max(l, r - right_width)
    img = grab_rect(l, t, r, b)
    return img, (l, t)


def read_screen(h: int, right_width: int | None = None) -> list[Line]:
    """截图并识别所有文字，坐标已换算成屏幕坐标。"""
    img, (ox, oy) = shot(h, right_width)
    res, _ = ocr_engine()(np.array(img))
    lines = []
    for box, text, _score in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        lines.append(Line(
            str(text).strip(),
            int(min(xs)) + ox, int(min(ys)) + oy,
            int(max(xs)) + ox, int(max(ys)) + oy,
        ))
    return lines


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


def read_foot(h: int, height: int = 300) -> list[Line]:
    """面板底部一小块：输入框「发送消息」占位、发送按钮。"""
    l, t, r, b = window_rect(h)
    return _grab(h, r - 640, b - height, r, b)


def read_panel(h: int) -> list[Line]:
    """整个右侧面板（会话列表逐行扫的时候用）。"""
    l, t, r, b = window_rect(h)
    return _grab(h, r - 660, t, r, b)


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


def panel_left(lines: list[Line], win_right: int) -> int:
    """消息面板的左边界：用面板里的「搜索」或标题「消息」推出来。"""
    for ln in lines:
        if ln.text in ("Q搜索", "搜索") and ln.x1 > win_right - 700:
            return ln.x1 - 130
    for ln in lines:
        if ln.text == "消息" and ln.x1 > win_right - 700:
            return ln.x1 - 100
    return win_right - 560


def in_panel(lines: list[Line], win_right: int) -> list[Line]:
    left = panel_left(lines, win_right)
    return [ln for ln in lines if ln.x1 >= left]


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
        time.sleep(0.1)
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
    关键：右上角那个「消息」是个开关——面板已经开着、或者正在转圈加载时再点一下，
    面板反而会被关掉，接着又按旧坐标去点好友，就点进了视频页。所以这里立三条规矩：
    点之前确认面板确实关着；点完给它 3 秒；同一个位置绝不连点第二下。"""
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

    wr = window_rect(h)
    # 从最小化还原/最大化的头一秒，窗口还在挪位置：等矩形稳定下来再算点击坐标
    t_stable = time.time()
    while time.time() - t_stable < 1.2:
        wr2 = window_rect(h, refresh=True)
        if wr2 == wr:
            break
        wr = wr2
        time.sleep(0.2)

    # 1. 先用界面元素接口拿到「消息」入口（很快），拿不到再退回看图。
    # 每次点之前都重新查一遍元素位置：窗口还在动画时坐标会变，拿旧坐标会一直点空。
    for _ in range(6):
        if panel_is_open(h) or panel_loading(h):
            return True
        rects: list[tuple[int, int, int, int]] = []
        for x in ui_find(h, "消息", max_n=6):
            try:
                r = x.rectangle()
            except Exception:
                continue
            if r.left < wr[2] - 700 or r.top > wr[1] + 160:
                continue          # 排除左侧导航里的「消息」
            rects.append((r.left, r.top, r.right, r.bottom))
        if not rects:
            break
        # 图标+文字的大框优先（点它比只框住文字的元素更稳）
        rects.sort(key=lambda r: (r[3] - r[1]), reverse=True)
        r = rects[0]
        cx = (r[0] + r[2]) // 2
        height = r[3] - r[1]
        # UIA 有时只框住「消息」两个字（高约 22px），真正的图标在上方约 12px；
        # 框住整个图标区（高 60+）时点正中即可。
        cy = (r[1] - 12) if height <= 34 else (r[1] + r[3]) // 2
        # 实测：抖音刚起来的前 ~5 秒，右上角这排图标还没“通电”，点了没反应；
        # 干等不如隔 0.5 秒补一下，谁先响应算谁的（每次点前都确认面板还关着）。
        logging.info("点右上角「消息」图标(%d,%d)", cx, cy)
        click(cx, cy)
        if wait_open(h, 1.1):
            return True
        if panel_is_open(h) or panel_loading(h):
            return True
        if on_video_page(h):
            logging.info("这一下点偏了，点进了视频页，按 Esc 退回来重找入口")
            back_from_video(h)
            break
        wr = window_rect(h, refresh=True)
        time.sleep(0.3)

    # 2. 看图找右上角的「消息」（约在窗口右边往里 380~560px 的位置）
    for _ in range(2):            # 最多两轮，每轮都重新识屏定位，绝不拿旧坐标连点
        lines = read_icons(h)
        cands = [
            ln for ln in lines
            if ln.text == "消息" and ln.cy < wr[1] + 140
            and wr[2] - 620 < ln.x1 < wr[2] - 330
        ]
        if not cands:
            break
        if panel_is_open(h):
            return True
        ln = cands[0]
        # 识别到的是图标下面的文字，真正的可点区域是文字上面那个图标
        logging.info("点右上角「消息」图标(%d,%d)", ln.cx, ln.y1 - 15)
        click(ln.cx, ln.y1 - 15)
        if wait_open(h, 5.0):
            return True
        if on_video_page(h):
            logging.info("又点进了视频页，按 Esc 退回来")
            back_from_video(h)

    logging.warning("点「消息」后面板没打开")
    key(VK_ESC)
    time.sleep(0.3)
    logging.error("打不开消息面板")
    return False


_DLG: dict[int, object] = {}


def ui_window(h: int):
    """窗口的界面元素接口（同一个窗口复用，别每次重建）。"""
    dlg = _DLG.get(h)
    if dlg is None:
        dlg = Desktop(backend="uia").window(handle=h)
        _DLG[h] = dlg
    return dlg


def ui_find(h: int, title: str, max_n: int = 4) -> list:
    """按名字找界面元素（比截图识别快 5 倍以上）。"""
    try:
        return ui_window(h).descendants(title=title)[:max_n]
    except Exception:
        return []


def ui_wait(h: int, title: str, timeout: float = 2.0, max_n: int = 8) -> list:
    """等界面元素出现：刚还原窗口时元素树是空的，轮询几次比直接去截图快得多。"""
    t0 = time.time()
    while True:
        got = ui_find(h, title, max_n)
        if got or time.time() - t0 > timeout:
            return got
        time.sleep(0.12)


def panels_search_el(h: int):
    """面板里的搜索框（左边那个是顶部全局搜索，要排除）。"""
    wr = window_rect(h)
    for e in ui_find(h, "搜索"):
        try:
            r = e.rectangle()
            if r.left > wr[2] - 640 and r.top > wr[1] + 60:
                return e
        except Exception:
            continue
    return None


def chat_input_uia(h: int):
    """聊天页底部的输入框（占位文字「发送消息」）。"""
    wr = window_rect(h)
    for e in ui_find(h, "发送消息"):
        try:
            r = e.rectangle()
            if r.bottom > wr[3] - 260 and r.left > wr[2] - 700:
                return e
        except Exception:
            continue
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
    """窗口里有没有「私信加载中…」这类元素。
    0.6.9 版 pywinauto 的 descendants(title_re=...) 会直接抛异常，所以改成
    遍历元素名做子串匹配；结果缓存 0.5 秒，避免轮询时反复扫整棵树。"""
    now = time.time()
    hit = _LOADING_CACHE.get(h)
    if hit and now - hit[0] < 0.5:
        return hit[1]
    found = False
    t0 = now
    try:
        wr = window_rect(h)
        for el in ui_window(h).descendants():
            try:
                nm = el.element_info.name or ""
                if "加载中" in nm:
                    r = el.rectangle()
                    if r.left > wr[2] - 700 and r.top < wr[1] + 260:
                        found = True
                        break
            except Exception:
                continue
            if time.time() - t0 > budget:
                break
    except Exception:
        found = False
    _LOADING_CACHE[h] = (now, found)
    return found


def panel_loading(h: int) -> bool:
    """面板拉出来了、但会话列表还在转圈（「私信加载中…」）。
    这时候界面往往还没有搜索框，光看 panel_is_open 会误判成“没点开”。"""
    if panel_is_open(h):
        return False
    return _has_loading_text(h)


def on_video_page(h: int) -> bool:
    """是不是误点进了视频详情页：整页视频、左边那排导航不见了、面板也没开。
    先用 UIA 查（毫秒级），UIA 判断不了才退回 OCR——冷启动时 OCR 首次加载要好几秒。"""
    if panel_is_open(h):
        return False
    if ui_find(h, "发送一条友好的弹幕吧", max_n=1) or ui_find(h, "倍速", max_n=1):
        return True
    if ui_find(h, "精选", max_n=1):
        return False
    return pick(read_rail(h), "精选") is None


def back_from_video(h: int) -> None:
    """从视频详情页退回首页：先 Esc，不行再点左上角「‹」。"""
    key(VK_ESC)
    time.sleep(0.6)
    if not ui_find(h, "精选", max_n=1) and pick(read_rail(h), "精选") is None:
        ensure_feed(h)


def chat_header_line(h: int, nickname: str) -> Line | None:
    """聊天页顶部标题那一行（对方昵称）。"""
    wr = window_rect(h)
    for e in ui_find(h, nickname, max_n=6):
        try:
            r = e.rectangle()
            nm = (e.element_info.name or "").strip()
            if nm != nickname:
                continue
            if r.top < wr[1] + 200 and r.left > wr[2] - 640:
                return Line(nm, r.left, r.top, r.right, r.bottom)
        except Exception:
            continue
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
_LAUNCHED = [False]        # 这一轮是不是我们把抖音拉起来的（是的话收尾要关掉）
_RESTORED: dict[int, bool] = {}   # 已经还原过的窗口（避免反复折腾窗口）


def exit_search(h: int) -> bool:
    """面板要是停在搜索结果页（右上角有「取消」），点一下退出来。"""
    l, t, r, b = window_rect(h)
    for e in ui_find(h, "取消", 3):
        try:
            rr = e.rectangle()
            if rr.left > r - 700 and rr.top < t + 260:
                click((rr.left + rr.right) // 2, (rr.top + rr.bottom) // 2)
                time.sleep(0.4)
                return True
        except Exception:
            continue
    return False


def find_friend_row(h: int, nickname: str) -> Line | None:
    """在会话列表里找好友那一行。
    注意：列表是虚拟滚动的，没滚到的行虽然能查到元素，坐标却在屏幕外很远的地方，
    所以只认「落在可见区域里」的那一个；找不到就滚回顶部，再一段一段往下翻。"""
    win_top, win_right, win_bottom = window_rect(h)[1], window_rect(h)[2], window_rect(h)[3]

    def row_of(els) -> Line | None:
        best = None
        for e in els:
            try:
                if (e.element_info.name or "").strip() != nickname:
                    continue
                r = e.rectangle()
                if r.right <= win_right - 660:
                    continue
                if not (win_top + 180 < r.top < win_bottom - 100):
                    continue          # 屏幕外的虚拟元素，不能点
                if r.right - r.left < 20:
                    continue
                if best is None or r.top < best.y1:
                    best = Line(nickname, r.left, r.top, r.right, r.bottom)
            except Exception:
                continue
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
    try:
        r = e.rectangle()
        return Line("发送消息", r.left, r.top, r.right, r.bottom)
    except Exception:
        return None


def input_text_is(h: int, text: str, anchor: Line | None = None) -> bool:
    """输入框里现在是不是正好这段文字。
    抖音会把输入内容暴露成一个 Text 元素（同一段文字在历史消息里也会出现），
    所以不能只按名字取前几个，必须把范围收紧到输入框那一行再比对。"""
    l, t, r, b = window_rect(h)
    target = (text or "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").strip()
    if not target:
        return False

    if anchor is not None:
        top, bottom = anchor.y1 - 90, anchor.y2 + 40
        left, right = anchor.x1 - 120, r - 300
    else:
        top, bottom = b - 280, b
        left, right = r - 720, r

    def hit(e) -> bool:
        try:
            rr = e.rectangle()
            name = (e.window_text() or "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").strip()
        except Exception:
            return False
        return name == target and top <= rr.top and rr.bottom <= bottom and left <= rr.left <= right

    # 精确 Text 查询：不带 max_n，避免历史消息一多就把输入框那一条截掉。
    try:
        for e in ui_window(h).descendants(control_type="Text", title=text):
            if hit(e):
                return True
    except Exception:
        pass
    # 兜底：有些版本会把输入内容包在 Group 里，名字尾部带零宽字符。
    try:
        for e in ui_window(h).descendants(control_type="Group", title=text + "\u200b"):
            if hit(e):
                return True
    except Exception:
        pass
    return False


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


def send_message(h: int, nickname: str, text: str, dry_run: bool) -> str:
    """在已打开的聊天页里输入 / 发送。返回 ok / failed / wrong_chat。
    只发 config.json 里写的那串文字：发之前先清空输入框，发之前再核对一遍内容。"""
    if not ensure_foreground(h):
        logging.warning("抖音没在最前面，先把它切回来")
        restore(h)
        if not ensure_foreground(h):
            logging.error("抖音抢不到前台（当前是：%s），为免把字打到别的窗口，这次不发",
                          foreground_title())
            return "failed"
    close_stray_dialog(h)     # 先把可能误弹的选文件窗口关掉

    # 刚进聊天页时输入框可能还没渲染出来，等它一下
    ph = wait_for(lambda: _placeholder(h), timeout=2.4, step=0.2)
    if ph is None:
        # 没有占位文字，说明框里有残留内容（上次没发出去的草稿），先清掉
        logging.info("输入框里有残留内容，先清空")
        clear_input(h)
        ph = wait_for(lambda: _placeholder(h), timeout=1.2, step=0.1)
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

    key(VK_RETURN)
    time.sleep(0.45)          # 回车后稍等一下让消息发出去，然后马上退回列表
    logging.info("已回车发送：%s", text)
    return "ok"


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
    ran_before = douyin_running()      # 开跑前抖音本来是不是开着（决定收尾是关掉还是最小化）
    _LAUNCHED[0] = False
    _RESTORED.clear()
    _UI_CACHE.clear()
    _c = _window_cands()
    was_min = bool(_c) and is_minimized(_c[0])   # 开跑前是不是最小化（find_window 会先把它还原）
    h = find_window()
    _RECT.clear()
    _SCROLLED[0] = False
    restore(h)
    last_nick = None
    try:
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
        # 收尾：停在消息列表最上面，然后立刻最小化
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
        if not ran_before:
            # 本来没开、是我们拉起来的：收尾关掉，不给桌面留一个窗口
            close_douyin(h)
        elif was_min or cfg.get("minimize_after", True):
            minimize(h)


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
    # OCR 引擎在后台先加载好，真正要识别时就不用现等那 1~2 秒
    threading.Thread(target=warm_ocr, daemon=True).start()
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
    except Exception as exc:
        summary = f"异常退出：{exc}"
        logging.exception("本轮异常退出")
        raise
    finally:
        # 万一中途异常退出：只要我们拉起了抖音，就别把它留在桌面上
        if _LAUNCHED[0] and douyin_running():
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
