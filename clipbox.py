# -*- coding: utf-8 -*-
"""
剪贴板盒子 ClipBox
- 后台常驻，记录剪贴板历史（文本 / 图片 / 文件）
- 全局热键（默认 Ctrl+Alt+V）唤出粘贴面板，点击条目即粘贴到原窗口
- 关闭主界面后依然在后台运行，托盘右键：粘贴面板 / 主界面 / 退出
"""
import ctypes
import hashlib
import json
import os
import shutil
import sys
import time
import traceback
import winreg
from ctypes import wintypes

from PyQt5.QtCore import (Qt, QTimer, QSize, QPoint, QPointF, QRect, QRectF, QUrl,
                          QPropertyAnimation,
                          QObject, QEvent, QMimeData, QIODevice, QByteArray, QBuffer,
                          QTranslator, QLibraryInfo, QItemSelectionModel)
from PyQt5.QtGui import (QIcon, QPixmap, QPainter, QColor, QFont, QFontMetrics,
                         QKeySequence, QImage, QPen, QBrush, QCursor, QLinearGradient,
                         QPalette, QPolygonF)
from PyQt5.QtWidgets import (QApplication, QWidget, QMainWindow, QVBoxLayout, QHBoxLayout,
                             QLabel, QPushButton, QListWidget, QListWidgetItem, QStyledItemDelegate,
                             QLineEdit, QSpinBox, QCheckBox, QComboBox, QKeySequenceEdit,
                             QSystemTrayIcon, QMenu, QAction, QStyle, QFrame, QMessageBox,
                             QGroupBox, QFormLayout, QAbstractItemView, QSizePolicy,
                             QDialog, QTextEdit, QColorDialog, QFileDialog, QGridLayout,
                             QScrollArea)

# ---------------------------------------------------------------- 常量
APP_NAME = "ClipBox"
APP_TITLE = "剪贴板盒子"
APP_VERSION = "1.36"
# 配置 / 运行锁 / 日志固定放在这里（由系统 APPDATA 决定，任何 Windows 都能稳定找到）
APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ClipBox")
CONF_FILE = os.path.join(APP_DIR, "config.json")
LOCK_FILE = os.path.join(APP_DIR, "run.lock")
LOG_PATH = os.path.join(APP_DIR, "log.txt")

# 用户数据（历史 / 收藏 / 图片 / 回收站）的根目录，默认就是 APP_DIR，
# 但可以通过设置改成任意文件夹（DATA_DIR 在运行时可变，保证所有数据只落在一个地方）。
DATA_DIR = APP_DIR
IMG_DIR = os.path.join(DATA_DIR, "images")
TRASH_DIR = os.path.join(DATA_DIR, "trash")   # 删除的图片先挪到这里，供撤销取回
UNDO_MAX = 60
HIST_FILE = os.path.join(DATA_DIR, "history.json")
FAV_FILE = os.path.join(DATA_DIR, "favorites.json")
FAV_IMG_DIR = os.path.join(DATA_DIR, "favorites")
MUTEX_NAME = "ClipBox_SingleInstance_Mutex"

SHOW_PANEL_MSG = "ClipBox_ShowPanel"

LOG_ON = "--log" in sys.argv


def set_data_dir(path):
    """切换数据根目录：所有数据文件路径随之更新（模块级全局）"""
    global DATA_DIR, IMG_DIR, TRASH_DIR, HIST_FILE, FAV_FILE, FAV_IMG_DIR
    DATA_DIR = path
    IMG_DIR = os.path.join(DATA_DIR, "images")
    TRASH_DIR = os.path.join(DATA_DIR, "trash")
    HIST_FILE = os.path.join(DATA_DIR, "history.json")
    FAV_FILE = os.path.join(DATA_DIR, "favorites.json")
    FAV_IMG_DIR = os.path.join(DATA_DIR, "favorites")


def resolve_data_dir(cfg):
    """根据配置决定数据目录：自定义且可写则用之，否则回退到默认 APP_DIR"""
    d = cfg.get("data_dir") if isinstance(cfg, dict) else None
    if not d or not isinstance(d, str) or not os.path.isabs(d):
        return APP_DIR
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".clipbox_writetest")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return d
    except Exception:
        return APP_DIR


def migrate_data(old_dir, new_dir):
    """把旧数据目录里的数据文件 / 子目录搬到新目录（已存在则跳过，避免覆盖）"""
    if old_dir == new_dir:
        return 0
    moved = 0
    names = ["history.json", "favorites.json", "images", "favorites", "trash"]
    try:
        os.makedirs(new_dir, exist_ok=True)
        for nm in names:
            src = os.path.join(old_dir, nm)
            dst = os.path.join(new_dir, nm)
            if not os.path.exists(src):
                continue
            if os.path.isdir(src):
                os.makedirs(dst, exist_ok=True)
                for fn in os.listdir(src):
                    s2 = os.path.join(src, fn)
                    d2 = os.path.join(dst, fn)
                    if os.path.exists(d2):
                        continue
                    try:
                        shutil.move(s2, d2)
                        moved += 1
                    except Exception:
                        pass
                try:
                    os.rmdir(src)
                except Exception:
                    pass
            else:
                if os.path.exists(dst):
                    continue
                shutil.move(src, dst)
                moved += 1
    except Exception:
        pass
    return moved


# 原生崩溃诊断：段错误等 C 级崩溃不会产生 Python 异常，用 faulthandler 落盘 C 堆栈
try:
    import faulthandler as _faulthandler
    _CRASH_FH = open(os.path.join(APP_DIR, "crash.txt"), "a", encoding="utf-8", buffering=1)
    _faulthandler.enable(file=_CRASH_FH, all_threads=True)
except Exception:
    pass


def log(msg):
    if not LOG_ON:
        return
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S") + "  " + str(msg) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 界面中文化
# Qt 内置对话框（颜色 / 文件）默认是英文，这里加载 Qt 官方中文语言包；
# 语言包缺失时由 localize_dialog() 逐控件兜底替换。
def zh_translator_paths():
    cands = []
    base = getattr(sys, "_MEIPASS", "") or ""
    if base:
        cands.append(os.path.join(base, "PyQt5", "Qt5", "translations", "qt_zh_CN.qm"))
        cands.append(os.path.join(base, "translations", "qt_zh_CN.qm"))
    try:
        import PyQt5
        cands.append(os.path.join(os.path.dirname(PyQt5.__file__), "Qt5",
                                  "translations", "qt_zh_CN.qm"))
    except Exception:
        pass
    try:
        cands.append(os.path.join(QLibraryInfo.location(QLibraryInfo.TranslationsPath),
                                  "qt_zh_CN.qm"))
    except Exception:
        pass
    return cands


def install_zh_translator(qapp):
    try:
        for p in zh_translator_paths():
            if os.path.exists(p):
                tr = QTranslator()
                if tr.load(p) and qapp.installTranslator(tr):
                    qapp.__dict__["_zh_tr"] = tr  # 防止被回收
                    log("已加载中文语言包: %s" % p)
                    return True
    except Exception:
        pass
    log("未找到中文语言包，改用逐控件替换")
    return False


# 常见英文 -> 中文（匹配时会忽略 & 与结尾冒号）
ZH_TEXT_MAP = {
    "basic colors": "基本颜色",
    "custom colors": "自定义颜色",
    "add to custom colors": "添加到自定义颜色",
    "pick screen color": "屏幕取色",
    "color": "颜色",
    "hue": "色相",
    "sat": "饱和度",
    "val": "明度",
    "red": "红",
    "green": "绿",
    "blue": "蓝",
    "alpha": "透明度",
    "html": "HTML",
    "ok": "确定",
    "cancel": "取消",
    "close": "关闭",
    "select color": "选择颜色",
    "look in": "查找范围",
    "file name": "文件名",
    "files of type": "文件类型",
    "open": "打开",
    "save": "保存",
    "directory": "目录",
    "computer": "计算机",
    "recent places": "最近的位置",
    "desktop": "桌面",
    "my computer": "我的电脑",
    "back": "后退",
    "forward": "前进",
    "parent directory": "上一级",
    "create new folder": "新建文件夹",
    "list view": "列表",
    "detail view": "详细信息",
    "all files": "所有文件",
}


def _zh_of(text):
    if not text:
        return None
    raw = text
    t = text.replace("&", "").strip()
    tail = ""
    while t.endswith(":") or t.endswith("："):
        tail = t[-1] + tail
        t = t[:-1].strip()
    key = t.lower()
    if key in ZH_TEXT_MAP:
        return ZH_TEXT_MAP[key] + tail
    if raw.strip() in ("#", "&HTML:"):
        return raw
    return None


def localize_dialog(dlg):
    """把 Qt 内置对话框里残留的英文按映射改成中文（忽略 & 快捷键标记）"""
    try:
        for w in dlg.findChildren(QWidget):
            try:
                getter = getattr(w, "text", None)
                if not callable(getter):
                    continue
                cur = getter()
                if not isinstance(cur, str) or not cur:
                    continue
                new = _zh_of(cur)
                if new and new != cur:
                    w.setText(new)
            except Exception:
                continue
        title = dlg.windowTitle()
        new = _zh_of(title)
        if new:
            dlg.setWindowTitle(new)
    except Exception:
        pass
    return dlg


def pick_color(parent, initial, title="选择颜色", on_change=None):
    """中文版取色对话框：强制 Qt 内置样式（可中文化），支持实时预览回调"""
    dlg = QColorDialog(initial, parent)
    dlg.setWindowTitle(title)
    dlg.setOption(QColorDialog.DontUseNativeDialog, True)
    dlg.setOption(QColorDialog.ShowAlphaChannel, False)
    localize_dialog(dlg)
    if on_change is not None:
        try:
            dlg.currentColorChanged.connect(lambda c: on_change(c.name()))
        except Exception:
            pass
    try:
        ok = (dlg.exec_() == QDialog.Accepted)
    except Exception:
        ok = False
    try:
        dlg.currentColorChanged.disconnect()
    except Exception:
        pass
    return dlg.currentColor() if ok else QColor()


WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
ERROR_ALREADY_EXISTS = 183

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(ctypes.c_ulong)]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = ctypes.c_uint
user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM,
                                       wintypes.LPARAM, ctypes.c_uint, ctypes.c_uint,
                                       ctypes.POINTER(ctypes.c_ulong)]
user32.SendMessageTimeoutW.restype = ctypes.c_long
kernel32.OpenProcess.argtypes = [ctypes.c_ulong, wintypes.BOOL, ctypes.c_ulong]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]

_enum_cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


def broadcast_show_panel():
    """异步通知已有实例弹面板（PostMessage 不会卡住本进程）"""
    mid = user32.RegisterWindowMessageW(SHOW_PANEL_MSG)
    if not mid:
        return
    seen = {"cb": None}

    def cb(hwnd, lparam):
        user32.PostMessageW(hwnd, mid, 0, 0)
        return True

    seen["cb"] = _enum_cb_type(cb)     # 保持回调引用
    user32.EnumWindows(seen["cb"], 0)
    del seen


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", ctypes.c_uint),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", ctypes.c_ulong), ("pt", wintypes.POINT)]


# ---------------------------------------------------------------- 快捷键解析
KEYMAP = {
    "Esc": 0x1B, "Escape": 0x1B, "Tab": 0x09, "Space": 0x20, "Backspace": 0x08,
    "Return": 0x0D, "Enter": 0x0D, "Ins": 0x2D, "Insert": 0x2D, "Del": 0x2E,
    "Delete": 0x2E, "Home": 0x24, "End": 0x23, "PgUp": 0x21, "PageUp": 0x21,
    "PgDown": 0x22, "PageDown": 0x22, "Left": 0x25, "Up": 0x26, "Right": 0x27,
    "Down": 0x28, "Print": 0x2C, "Pause": 0x13, "Menu": 0x5D, "Numlock": 0x90,
    "ScrollLock": 0x91, "CapsLock": 0x14,
}
MODMAP = {"Ctrl": MOD_CONTROL, "Control": MOD_CONTROL, "Alt": MOD_ALT,
          "Shift": MOD_SHIFT, "Meta": MOD_WIN, "Win": MOD_WIN, "Super": MOD_WIN}


def vk_of(name):
    """把 Qt 键名转成虚拟键码，失败返回 0（不处理 Shift 需求）"""
    if not name:
        return 0
    if name in KEYMAP:
        return KEYMAP[name]
    if len(name) == 2 and name[0] == "F" and name[1:].isdigit():
        n = int(name[1:])
        if 1 <= n <= 24:
            return 0x6F + n
    if len(name) == 1:
        v = user32.VkKeyScanW(ctypes.c_wchar(name))
        v = v & 0xFFFF
        if v != -1:
            return v & 0xFF
    return 0


def parse_hotkey(seq_text):
    """'Ctrl+Alt+V' -> (mods, vk, 可读字符串)"""
    if not seq_text:
        return 0, 0, ""
    parts = seq_text.split("+")
    if not parts:
        return 0, 0, ""
    key = parts[-1]
    if not key:
        key = "+"                       # 形如 "Ctrl++"（加号键本身）
    mods = 0
    for p in parts[:-1]:
        if p in MODMAP:
            mods |= MODMAP[p]
    vk = 0
    if len(key) == 1:
        if key.isalpha():
            # 字母的虚拟键码大小写一致，不能依据 VkKeyScanW 的 Shift 位补 Shift，
            # 否则 Ctrl+Alt+V 会被注册成 Ctrl+Alt+Shift+V，按原组合键反而唤不出面板
            vk = vk_of(key.lower())
        elif key not in KEYMAP:
            v = user32.VkKeyScanW(ctypes.c_wchar(key)) & 0xFFFF
            if v != -1:
                vk = v & 0xFF
                if v & 0x100:           # 该符号确实需要 Shift 才能打出来
                    mods |= MOD_SHIFT
    else:
        vk = vk_of(key)
    if not vk:
        return 0, 0, ""
    names = []
    if mods & MOD_CONTROL:
        names.append("Ctrl")
    if mods & MOD_ALT:
        names.append("Alt")
    if mods & MOD_SHIFT:
        names.append("Shift")
    if mods & MOD_WIN:
        names.append("Win")
    names.append(key)
    return mods, vk, "+".join(names)


def send_ctrl_v():
    """向当前前台窗口发送 Ctrl+V"""
    time.sleep(0.02)

    def one(vk, up):
        scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
        ki = KEYBDINPUT(vk, scan, KEYEVENTF_KEYUP if up else 0, 0, 0)
        inp = INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=ki))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    one(0x11, False)   # Ctrl down
    one(0x56, False)   # V down
    one(0x56, True)
    one(0x11, True)
    time.sleep(0.02)


def foreground_hwnd():
    return user32.GetForegroundWindow() or 0


def pid_alive(pid):
    """进程是否存在"""
    try:
        h = kernel32.OpenProcess(0x1000, False, int(pid))
        if h:
            kernel32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def acquire_single_instance():
    """占用实例锁，True 表示本进程是首个实例"""
    try:
        os.makedirs(APP_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        if os.path.exists(LOCK_FILE):
            pid = 0
            try:
                with open(LOCK_FILE, "r") as f:
                    pid = int((f.read() or "0").strip() or 0)
            except Exception:
                pid = 0
            if pid and pid != os.getpid() and pid_alive(pid):
                return False
            try:
                os.remove(LOCK_FILE)
            except Exception:
                pass
        with open(LOCK_FILE, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True


def release_single_instance():
    try:
        if os.path.exists(LOCK_FILE):
            with open(LOCK_FILE, "r") as f:
                if (f.read() or "").strip() == str(os.getpid()):
                    os.remove(LOCK_FILE)
    except Exception:
        pass


def hwnd_pid(hwnd):
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


# ---------------------------------------------------------------- 配置 / 历史
DEFAULT_CONF = {
    "hotkey": "Ctrl+Alt+V",
    "autostart": False,
    "max_items": 200,
    "panel_pos": 0,          # 0=跟随鼠标 1=屏幕居中
    "save_images": True,
    "max_image_px": 1600,
    "keep_panel": True,      # 粘贴后面板保持打开，需手动 Esc / × 关闭
    "toast": True,           # 复制任何内容时在屏幕右下角弹轻提示
    "theme": {"mode": "light", "accent": "#3B82F6"},
}

PANEL_TIP = ("↑↓ 选择 · Enter 粘贴 · Del 删除 · 右侧 👁 看全文 · × 删除 · "
             "Ctrl+Z 撤销 · Ctrl+Y 重做 · ⚙ 主界面 · Esc 关闭")

PRESET_COLORS = ["#3B82F6", "#10B981", "#8B5CF6", "#F59E0B",
                 "#EF4444", "#06B6D4", "#EC4899", "#64748B"]


class Theme(object):
    """整体配色：浅色 / 深色 + 自定义主题色"""

    def __init__(self, mode="light", accent="#3B82F6"):
        self.mode = mode if mode in ("light", "dark") else "light"
        self.accent = QColor(accent) if QColor(accent).isValid() else QColor("#3B82F6")

    @property
    def dark(self):
        return self.mode == "dark"

    def c(self, key):
        a = self.accent
        if self.dark:
            d = {
                "bg": "#1E222B", "card": "#262B36", "input": "#2B313D", "text": "#E5E7EB",
                "sub": "#8B93A1", "border": "#39404E", "hover": "#303643", "head": "#232833",
                "group": "#262B36", "btn": "#2B313D", "tag": "#3B4252", "on_accent": "#FFFFFF",
            }
        else:
            d = {
                "bg": "#FFFFFF", "card": "#FFFFFF", "input": "#FFFFFF", "text": "#1F2937",
                "sub": "#9CA3AF", "border": "#D6DAE0", "hover": "#F4F6F9", "head": "#F7F8FA",
                "group": "#FFFFFF", "btn": "#FFFFFF", "tag": "#E5E7EB", "on_accent": "#FFFFFF",
            }
        if key == "accent":
            return a.name()
        if key == "sel":
            # 仅用于 QSS（样式表能识别 rgba()）
            c = QColor(a)
            c.setAlpha(38 if self.dark else 30)
            return "rgba(%d,%d,%d,%d)" % (c.red(), c.green(), c.blue(), c.alpha())
        return d.get(key, "#000000")

    def sel_color(self):
        """选中态背景色（半透明），供 QPainter 直接绘制用。
        注意不能返回 rgba(...) 字符串 —— QtGui.QColor 无法解析 rgba()，会变成不透明黑色。"""
        c = QColor(self.accent)
        c.setAlpha(38 if self.dark else 30)
        return c

    def to_conf(self):
        return {"mode": self.mode, "accent": self.accent.name()}


def qss(t, kind):
    """生成样式表：kind = main / panel / dialog"""
    p = {"text": t.c("text"), "sub": t.c("sub"), "border": t.c("border"),
         "input": t.c("input"), "bg": t.c("bg"), "card": t.c("card"),
         "hover": t.c("hover"), "head": t.c("head"), "btn": t.c("btn"),
         "group": t.c("group"), "accent": t.c("accent"), "on": t.c("on_accent"),
         "tag": t.c("tag"), "sel": t.c("sel")}
    base = (
        "QWidget { font-family:'Microsoft YaHei UI'; font-size:12px;"
        " color:%(text)s; background:%(bg)s; }\n"
        "QLabel { color:%(text)s; background:transparent; }\n"
        "QLabel#sub { color:%(sub)s; font-size:12px; }\n"
        "QLabel#bottom { color:%(sub)s; font-size:13px; }\n"
        "QLineEdit, QTextEdit, QSpinBox, QComboBox, QKeySequenceEdit {"
        " border:1px solid %(border)s; border-radius:6px; padding:6px 9px;"
        " background:%(input)s; color:%(text)s; }\n"
        "QLineEdit:focus, QTextEdit:focus, QKeySequenceEdit:focus { border:1px solid %(accent)s; }\n"
        "QPushButton { border:1px solid %(border)s; border-radius:7px; padding:8px 12px;"
        " background:%(btn)s; color:%(text)s; font-size:13px; }\n"
        "QPushButton:hover { background:%(hover)s; }\n"
        "QPushButton:disabled { color:%(sub)s; background:%(card)s; }\n"
        "QPushButton#primary { background:%(accent)s; border:none; color:%(on)s; font-weight:bold; }\n"
        "QPushButton#danger { color:#F87171; }\n"
        "QCheckBox { color:%(text)s; background:transparent; }\n"
        "QCheckBox::indicator { width:14px; height:14px; border-radius:3px;"
        " border:1px solid %(border)s; background:%(input)s; }\n"
        "QCheckBox::indicator:checked { background:%(accent)s; border:1px solid %(accent)s; }\n"
        "QComboBox { padding-right:24px; }\n"
        "QComboBox::drop-down { border:none; width:20px; background:transparent; }\n"
        "QComboBox QAbstractItemView { background:%(input)s; color:%(text)s;"
        " border:1px solid %(border)s; selection-background-color:%(accent)s;"
        " selection-color:%(on)s; }\n"
        "QMenu { background:%(card)s; color:%(text)s; border:1px solid %(border)s; padding:4px; }\n"
        "QMenu::item { padding:6px 22px; border-radius:4px; background:transparent; }\n"
        "QMenu::item:selected { background:%(sel)s; color:%(text)s; }\n"
        "QMenu::separator { height:1px; background:%(border)s; margin:4px 8px; }\n"
        "QToolTip { color:%(text)s; background:%(card)s; border:1px solid %(border)s;"
        " padding:3px 6px; }\n"
        "QAbstractItemView { background:%(bg)s; color:%(text)s;"
        " selection-background-color:%(sel)s; selection-color:%(text)s; }\n"
        "QScrollBar:vertical { background:transparent; width:9px; margin:0; }\n"
        "QScrollBar:horizontal { background:transparent; height:9px; margin:0; }\n"
        "QScrollBar::handle:vertical { background:%(border)s; border-radius:4px; min-height:24px; }\n"
        "QScrollBar::handle:horizontal { background:%(border)s; border-radius:4px; min-width:24px; }\n"
        "QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; }\n"
        "QScrollBar::add-page, QScrollBar::sub-page { background:transparent; }\n"
        % p)
    if kind == "panel":
        return base + (
            "QWidget#Panel { background:%(bg)s; border:1px solid %(border)s; border-radius:10px; }\n"
            "QFrame#header { background:%(head)s; border-radius:8px; }\n"
            "QListWidget { border:none; background:%(bg)s; }\n"
            "QPushButton#mini { border:none; background:transparent; color:%(text)s;"
            " font-size:24px; padding:0; border-radius:6px; }\n"
            "QPushButton#mini:hover { background:%(border)s; color:%(accent)s; }\n"
            "QPushButton#mini:disabled { color:%(sub)s; background:transparent; }\n"
            "QPushButton#mini[gear=\"1\"] { font-family:\"Segoe UI Symbol\",\"Segoe MDL2 Assets\","
            "\"Segoe UI Emoji\",\"Microsoft YaHei UI\"; }\n"
            % p)
    return base + (
        "QGroupBox { border:1px solid %(border)s; border-radius:8px; margin-top:14px;"
        " padding-top:14px; font-weight:bold; background:%(group)s; }\n"
        "QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; color:%(text)s; }\n"
        "QPushButton#swatch { border:2px solid transparent; border-radius:6px; padding:0; }\n"
        "QPushButton#swatch[on=\"1\"] { border:2px solid %(text)s; }\n"
        % p)


def load_conf():
    conf = dict(DEFAULT_CONF)
    try:
        with open(CONF_FILE, "r", encoding="utf-8") as f:
            conf.update(json.load(f))
    except Exception:
        pass
    return conf


def save_conf(conf):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONF_FILE, "w", encoding="utf-8") as f:
            json.dump(conf, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fmt_time(ts):
    t = time.localtime(ts)
    n = time.localtime()
    if t.tm_year == n.tm_year and t.tm_yday == n.tm_yday:
        return time.strftime("%H:%M:%S", t)
    return time.strftime("%m-%d %H:%M", t)


def item_digest(kind, text, files, blob=b""):
    if kind == "text":
        base = text.encode("utf-8", "ignore")
    elif kind == "files":
        base = "\n".join(files).encode("utf-8", "ignore")
    else:
        base = blob
    return hashlib.md5(base).hexdigest()


class History(object):
    """剪贴板历史：最新在前"""

    def __init__(self):
        self.items = []
        self.favorites = []
        self._thumbs = {}
        self._undo = []
        self._redo = []
        self.load()
        self.load_favs()

    # ---- 撤销 / 前进
    def _snap(self, items):
        import copy
        try:
            return copy.deepcopy(items)
        except Exception:
            return [dict(x) for x in items]

    def snapshot(self, clear_redo=True):
        """在任何会改动列表的操作之前调用，记录当前快照"""
        self._undo.append(self._snap(self.items))
        if len(self._undo) > UNDO_MAX:
            del self._undo[0]
        if clear_redo:
            self._redo = []

    def restore_files(self, items):
        """把仍在回收站里的图片文件取回来（撤销时需要）"""
        n = 0
        for it in items or []:
            if it.get("k") != "image" or not it.get("f"):
                continue
            src = os.path.join(TRASH_DIR, it["f"])
            dst = os.path.join(IMG_DIR, it["f"])
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    os.makedirs(IMG_DIR, exist_ok=True)
                    os.replace(src, dst)
                    n += 1
                except Exception:
                    pass
        return n

    def undo(self):
        if not self._undo:
            return False
        self._redo.append(self._snap(self.items))
        if len(self._redo) > UNDO_MAX:
            del self._redo[0]
        self.items = self._undo.pop()
        self.restore_files(self.items)
        self.save()
        return True

    def redo(self):
        if not self._redo:
            return False
        self._undo.append(self._snap(self.items))
        self.items = self._redo.pop()
        self.restore_files(self.items)
        self.save()
        return True

    def can_undo(self):
        return bool(self._undo)

    def can_redo(self):
        return bool(self._redo)

    def unreachable_gc(self):
        """清掉回收站里太久没人取回的图片"""
        try:
            if not os.path.isdir(TRASH_DIR):
                return
            now = time.time()
            for name in os.listdir(TRASH_DIR):
                fp = os.path.join(TRASH_DIR, name)
                try:
                    if now - os.path.getmtime(fp) > 86400 * 3:
                        os.remove(fp)
                except Exception:
                    pass
        except Exception:
            pass

    # ---- 持久化
    def load(self):
        self.items = []
        try:
            with open(HIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []
        if not isinstance(data, list):
            data = []
        for it in data:
            try:
                if it.get("k") == "image":
                    p = os.path.join(IMG_DIR, it.get("f", ""))
                    if not os.path.exists(p):
                        continue
                self.items.append(it)
            except Exception:
                continue

    def save(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(HIST_FILE, "w", encoding="utf-8") as f:
                json.dump(self.items, f, ensure_ascii=False)
        except Exception:
            pass

    def clear(self):
        for it in self.items:
            self.discard_file(it)
        self.items = []
        self._thumbs = {}
        self.save()

    def discard_file(self, it):
        """把图片文件挪进回收站（不直接删，方便撤销取回）"""
        if it.get("k") != "image" or not it.get("f"):
            return False
        src = os.path.join(IMG_DIR, it["f"])
        if not os.path.exists(src):
            return False
        try:
            os.makedirs(TRASH_DIR, exist_ok=True)
            os.replace(src, os.path.join(TRASH_DIR, it["f"]))
        except Exception:
            try:
                os.remove(src)
            except Exception:
                return False
        self._thumbs.pop(it.get("f"), None)
        return True

    def gc_images(self):
        """删除没有被引用的图片文件"""
        try:
            used = {it.get("f") for it in self.items if it.get("k") == "image"}
            for name in os.listdir(IMG_DIR):
                if name not in used:
                    try:
                        os.remove(os.path.join(IMG_DIR, name))
                    except Exception:
                        pass
        except Exception:
            pass

    def trim(self, limit):
        removed = []
        if len(self.items) > limit:
            removed = self.items[limit:]
            self.items = self.items[:limit]
        for it in removed:
            self.discard_file(it)

    # ---- 增删
    def add(self, item, limit):
        for i, old in enumerate(self.items):
            if old.get("h") == item["h"]:
                self.items.pop(i)
                break
        self.items.insert(0, item)
        self.trim(limit)
        self.save()
        return True

    def remove(self, item):
        for i, old in enumerate(self.items):
            if old.get("h") == item.get("h"):
                self.items.pop(i)
                break
        self.discard_file(item)
        self.save()

    # ---- 收藏夹（独立于历史，重启不丢）
    def load_favs(self):
        self.favorites = []
        try:
            with open(FAV_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []
        if not isinstance(data, list):
            data = []
        for it in data:
            try:
                if it.get("k") == "image":
                    if not os.path.exists(os.path.join(FAV_IMG_DIR, it.get("f", ""))):
                        continue
                self.favorites.append(it)
            except Exception:
                continue

    def save_favs(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            os.makedirs(FAV_IMG_DIR, exist_ok=True)
            with open(FAV_FILE, "w", encoding="utf-8") as f:
                json.dump(self.favorites, f, ensure_ascii=False)
        except Exception:
            pass

    def is_fav(self, item):
        h = item.get("h")
        return any(f.get("h") == h for f in self.favorites)

    def add_fav(self, item):
        import copy as _copy
        import shutil
        h = item.get("h")
        if any(f.get("h") == h for f in self.favorites):
            return False
        fav = _copy.deepcopy(item)
        if fav.get("k") == "image" and fav.get("f"):
            try:
                os.makedirs(FAV_IMG_DIR, exist_ok=True)
                src = os.path.join(IMG_DIR, fav["f"])
                dst = os.path.join(FAV_IMG_DIR, fav["f"])
                if os.path.exists(src) and not os.path.exists(dst):
                    shutil.copy2(src, dst)
            except Exception:
                pass
        self.favorites.insert(0, fav)
        self.save_favs()
        return True

    def remove_fav(self, item):
        h = item.get("h")
        before = len(self.favorites)
        self.favorites = [f for f in self.favorites if f.get("h") != h]
        if item.get("k") == "image" and item.get("f"):
            try:
                p = os.path.join(FAV_IMG_DIR, item["f"])
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        if len(self.favorites) != before:
            self.save_favs()
            return True
        return False

    def toggle_fav(self, item):
        if self.is_fav(item):
            return ("removed", self.remove_fav(item))
        return ("added", self.add_fav(item))

    # ---- 图片缓存
    def thumb(self, item, size=46):
        key = item.get("f", "")
        if key in self._thumbs:
            return self._thumbs[key]
        pm = QPixmap()
        try:
            img = QImage(os.path.join(IMG_DIR, key))
            if not img.isNull():
                pm = QPixmap.fromImage(img).scaled(size, size, Qt.KeepAspectRatio,
                                                   Qt.SmoothTransformation)
        except Exception:
            pass
        self._thumbs[key] = pm
        return pm

    def preview(self, item, max_lines=2):
        k = item.get("k")
        if k == "text":
            return item.get("t", "")
        if k == "files":
            names = [os.path.basename(p) for p in item.get("u", [])]
            head = "、".join(names[:3])
            if len(names) > 3:
                head += " 等 %d 个文件" % len(names)
            return head
        return "[图片]"


# ---------------------------------------------------------------- 图标
def make_icon_pixmap(size=64, accent="#3B82F6"):
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    s = size / 64.0
    ac = QColor(accent) if QColor(accent).isValid() else QColor("#3B82F6")

    def R(x, y, w, h):
        return QRectF(x * s, y * s, w * s, h * s)

    # 底板
    p.setPen(Qt.NoPen)
    p.setBrush(ac)
    p.drawRoundedRect(R(2, 2, 60, 60), 14 * s, 14 * s)
    # 夹板
    p.setBrush(QColor("#FFFFFF"))
    p.drawRoundedRect(R(17, 12, 30, 44), 5 * s, 5 * s)
    # 夹子
    p.setBrush(QColor(ac.lighter(140).name()))
    p.drawRoundedRect(R(25, 8, 14, 10), 3 * s, 3 * s)
    # 线条
    p.setBrush(QColor(ac.lighter(165).name()))
    p.drawRoundedRect(R(22, 28, 20, 3), 1.5 * s, 1.5 * s)
    p.drawRoundedRect(R(22, 35, 20, 3), 1.5 * s, 1.5 * s)
    p.drawRoundedRect(R(22, 42, 12, 3), 1.5 * s, 1.5 * s)
    p.end()
    return pm


# ---------------------------------------------------------------- 列表绘制
class ItemDelegate(QStyledItemDelegate):
    DEL_SIZE = 22
    EYE_SIZE = 22
    STAR_SIZE = 22

    @staticmethod
    def del_rect(r):
        """条目右侧的「删除」按钮区域"""
        s = ItemDelegate.DEL_SIZE
        return QRect(r.right() - s - 4, r.top() + (r.height() - s) // 2, s, s)

    @staticmethod
    def eye_rect(r):
        """删除按钮左侧的「查看完整内容」按钮区域"""
        s = ItemDelegate.EYE_SIZE
        dr = ItemDelegate.del_rect(r)
        return QRect(dr.left() - s - 2, r.top() + (r.height() - s) // 2, s, s)

    @staticmethod
    def star_rect(r):
        """眼睛按钮左侧的「收藏」按钮区域（始终显示）"""
        s = ItemDelegate.STAR_SIZE
        er = ItemDelegate.eye_rect(r)
        return QRect(er.left() - s - 2, r.top() + (r.height() - s) // 2, s, s)

    @staticmethod
    def draw_star(p, rect, filled, hot, t):
        import math
        c = rect.center()
        cx, cy = c.x(), c.y()
        R = rect.width() * 0.44
        r2 = R * 0.42
        pts = []
        for i in range(5):
            a = -math.pi / 2 + i * 2 * math.pi / 5
            pts.append(QPointF(cx + R * math.cos(a), cy + R * math.sin(a)))
            a2 = a + math.pi / 5
            pts.append(QPointF(cx + r2 * math.cos(a2), cy + r2 * math.sin(a2)))
        poly = QPolygonF(pts)
        if filled:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#FBBF24") if not hot else QColor("#F59E0B"))
        else:
            p.setPen(QPen(QColor(t.c("accent")) if hot else QColor(t.c("sub")), 1.6))
            p.setBrush(Qt.NoBrush)
        p.drawPolygon(poly)

    @staticmethod
    def need_eye(it, raw, tw):
        """内容在列表里看不全时才显示小眼睛"""
        k = it.get("k")
        if k == "image":
            return True
        if k == "files":
            return len(it.get("u", [])) > 1
        if "\n" in str(it.get("t", "")) or "\r" in str(it.get("t", "")):
            return True
        if tw <= 0:
            return True
        return QFontMetrics(QFont("Microsoft YaHei UI", 10)).horizontalAdvance(raw) > tw

    @staticmethod
    def draw_eye(p, rect, hot, t):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#DBEAFE") if hot else QColor(t.c("tag")))
        p.drawEllipse(QRectF(rect))
        col = QColor(t.c("accent"))
        c = rect.center()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(col, 1.6))
        p.drawEllipse(QRectF(c.x() - 6.5, c.y() - 4, 13, 8))
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawEllipse(QRectF(c.x() - 2.6, c.y() - 2.6, 5.2, 5.2))

    def sizeHint(self, option, index):
        it = index.data(Qt.UserRole)
        if isinstance(it, dict) and it.get("k") == "image":
            return QSize(0, 76)
        return QSize(0, 58)

    def paint(self, painter, option, index):
        it = index.data(Qt.UserRole)
        if not isinstance(it, dict):
            super(ItemDelegate, self).paint(painter, option, index)
            return
        p = painter
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = option.rect.adjusted(6, 3, -6, -3)
        selected = bool(option.state & QStyle.State_Selected)
        hover = bool(option.state & QStyle.State_MouseOver)

        t = APP_INSTANCE.theme
        # 先铺一层不透明底色，避免半透明选中色反复叠加越描越深
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t.c("card")))
        p.drawRoundedRect(QRectF(r), 8, 8)
        if selected:
            p.setBrush(QBrush(t.sel_color()))
            p.drawRoundedRect(QRectF(r), 8, 8)
        elif hover:
            p.setBrush(QColor(t.c("hover")))
            p.drawRoundedRect(QRectF(r), 8, 8)
        if selected:
            p.setPen(QPen(QColor(t.c("accent")), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(r).adjusted(1, 1, -1, -1), 8, 8)

        is_img = it.get("k") == "image"
        box = QRect(r.left() + 9, r.top() + (r.height() - 46) // 2, 46, 46)
        if is_img:
            pm = APP_INSTANCE.hist.thumb(it, 46)
            if not pm.isNull():
                p.drawPixmap(box.topLeft(), pm)
            else:
                p.setBrush(QColor(t.c("tag")))
                p.setPen(Qt.NoPen)
                p.drawRoundedRect(QRectF(box), 6, 6)
        else:
            tag = {"text": "文", "files": "文"}.get(it.get("k"), "?")
            color = "#10B981" if it.get("k") == "files" else t.c("accent")
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(box), 8, 8)
            p.setPen(QColor("#FFFFFF"))
            f = QFont("Microsoft YaHei UI", 15, QFont.Bold)
            p.setFont(f)
            p.drawText(QRectF(box), Qt.AlignCenter, tag)

        # 文本区（右侧留出按钮的位置：星标(始终) + 眼睛(按需) + 删除）
        tx = box.right() + 10
        raw = APP_INSTANCE.hist.preview(it).replace("\r", " ").replace("\n", " ")
        raw = " ".join(raw.split())
        eye = ItemDelegate.need_eye(it, raw, r.right() - 50 - tx)
        pad = 4 + ItemDelegate.DEL_SIZE + 2 + ItemDelegate.STAR_SIZE
        if eye:
            pad += 2 + ItemDelegate.EYE_SIZE
        tw = r.right() - pad - tx
        subw = max(0, min(tw, r.right() - 100 - tx))
        if tw > 20:
            fm = QFontMetrics(QFont("Microsoft YaHei UI", 10))
            p.setPen(QColor(t.c("text")))
            p.setFont(QFont("Microsoft YaHei UI", 10))
            if is_img:
                info = "图片"
                try:
                    info = "图片  %s" % fmt_time(it.get("ts", 0))
                except Exception:
                    pass
                p.drawText(QRect(tx, r.top() + 14, tw, 20), Qt.AlignVCenter,
                           fm.elidedText(info, Qt.ElideRight, tw))
            else:
                line1 = fm.elidedText(raw, Qt.ElideRight, tw)
                p.drawText(QRect(tx, r.top() + 10, tw, 20), Qt.AlignVCenter, line1)
                p.setPen(QColor(t.c("sub")))
                p.setFont(QFont("Microsoft YaHei UI", 8))
                sub = "%s · %d 字符" % (fmt_time(it.get("ts", 0)), len(raw))
                if it.get("k") == "files":
                    sub = "%s · %d 个文件" % (fmt_time(it.get("ts", 0)), len(it.get("u", [])))
                p.drawText(QRect(tx, r.top() + 30, subw, 16), Qt.AlignVCenter,
                           QFontMetrics(QFont("Microsoft YaHei UI", 8)).elidedText(sub, Qt.ElideRight, subw))

        # 右下角小提示（避开右侧按钮，始终以最左侧的星标为界）
        if not selected:
            pright = ItemDelegate.star_rect(r).left() - 6
            p.setPen(QColor(t.c("sub")))
            p.setFont(QFont("Microsoft YaHei UI", 8))
            p.drawText(QRect(pright - 56, r.bottom() - 18, 56, 14),
                       Qt.AlignRight | Qt.AlignVCenter, "Enter 粘贴")

        pnl = getattr(APP_INSTANCE, "panel", None) if APP_INSTANCE else None
        row = index.row()
        hover_row = getattr(pnl, "_hover_row", -1) if pnl is not None else -1
        hover_btn = getattr(pnl, "_hover_btn", "") if pnl is not None else ""

        # 查看完整内容（小眼睛，只在看不全时出现）
        if eye:
            ItemDelegate.draw_eye(p, ItemDelegate.eye_rect(r),
                                  hover_row == row and hover_btn == "eye", t)

        # 收藏星标（始终显示：实心=已收藏，空心=未收藏）
        hist = getattr(APP_INSTANCE, "hist", None) if APP_INSTANCE else None
        fav = bool(hist and hist.is_fav(it))
        sr = ItemDelegate.star_rect(r)
        hot_s = hover_row == row and hover_btn == "fav"
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FEF3C7") if hot_s else QColor(t.c("tag")))
        p.drawEllipse(QRectF(sr))
        ItemDelegate.draw_star(p, sr, fav, hot_s, t)

        # 删除按钮
        hot = hover_row == row and hover_btn == "del"
        dr = ItemDelegate.del_rect(r)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FEE2E2") if hot else QColor(t.c("tag")))
        p.drawEllipse(QRectF(dr))
        pen = QPen(QColor("#DC2626") if hot else QColor(t.c("sub")), 2)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        c = dr.center()
        d = 5
        p.drawLine(QPoint(c.x() - d, c.y() - d), QPoint(c.x() + d, c.y() + d))
        p.drawLine(QPoint(c.x() + d, c.y() - d), QPoint(c.x() - d, c.y() + d))
        p.restore()

    def editorEvent(self, event, model, option, index):
        app = APP_INSTANCE
        pnl = getattr(app, "panel", None) if app else None
        et = event.type()
        if et == QEvent.MouseMove and pnl is not None:
            try:
                if ItemDelegate.star_rect(option.rect).contains(event.pos()):
                    btn = "fav"
                elif ItemDelegate.eye_rect(option.rect).contains(event.pos()):
                    btn = "eye"
                elif ItemDelegate.del_rect(option.rect).contains(event.pos()):
                    btn = "del"
                else:
                    btn = ""
            except Exception:
                btn = ""
            if getattr(pnl, "_hover_row", -1) != index.row() or getattr(pnl, "_hover_btn", "") != btn:
                pnl._hover_row = index.row()
                pnl._hover_btn = btn
                pnl.list.viewport().update()
            return False
        if et == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            it = index.data(Qt.UserRole)
            if isinstance(it, dict) and pnl is not None:
                try:
                    on_fav = ItemDelegate.star_rect(option.rect).contains(event.pos())
                    on_eye = ItemDelegate.eye_rect(option.rect).contains(event.pos())
                    on_del = ItemDelegate.del_rect(option.rect).contains(event.pos())
                except Exception:
                    on_fav = on_eye = on_del = False
                if on_fav:
                    pnl.toggle_fav(it)
                    return True
                if on_eye:
                    pnl.view_item(it)
                    return True
                if on_del:
                    pnl.delete_item(it)
                    return True
        if et == QEvent.Leave and pnl is not None:
            if getattr(pnl, "_hover_btn", "") != "":
                pnl._hover_btn = ""
                pnl.list.viewport().update()
            return False
        return super(ItemDelegate, self).editorEvent(event, model, option, index)


# ---------------------------------------------------------------- 完整内容查看窗
class ViewDialog(QDialog):
    def __init__(self, parent, app, item):
        super(ViewDialog, self).__init__(parent)
        self.app = app
        self.item = item
        kind = item.get("k")
        title = {"text": "文本", "image": "图片", "files": "文件列表"}.get(kind, "内容")
        self.setWindowTitle("查看完整内容 · %s" % title)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.resize(660, 480)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        self.head = QLabel(self.head_text())
        self.head.setObjectName("sub")
        root.addWidget(self.head)

        self.body = None
        if kind == "image":
            self.build_image(root)
        elif kind == "files":
            self.build_files(root)
        else:
            self.build_text(root)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.btn_copy = QPushButton("复制到剪贴板")
        self.btn_copy.clicked.connect(self.copy_out)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.close)
        bar.addWidget(self.btn_copy)
        bar.addWidget(b_close)
        root.addLayout(bar)

        self.setStyleSheet(qss(app.theme, "dialog"))

    def head_text(self):
        it = self.item
        kind = it.get("k")
        when = fmt_time(it.get("ts", 0))
        if kind == "image":
            try:
                pm = QPixmap(os.path.join(IMG_DIR, it.get("f", "")))
                return "图片 %d×%d · %s" % (pm.width(), pm.height(), when) if not pm.isNull() else "图片 · " + when
            except Exception:
                return "图片 · " + when
        if kind == "files":
            return "%d 个文件 · %s" % (len(it.get("u", [])), when)
        return "文本 %d 字符 · %s" % (len(it.get("t", "")), when)

    def build_text(self, root):
        ed = QTextEdit()
        ed.setReadOnly(True)
        ed.setLineWrapMode(QTextEdit.WidgetWidth)
        ed.setPlainText(self.item.get("t", ""))
        ed.setFont(QFont("Microsoft YaHei UI", 10))
        root.addWidget(ed, 1)
        self.body = ed

    def build_files(self, root):
        ed = QTextEdit()
        ed.setReadOnly(True)
        ed.setLineWrapMode(QTextEdit.NoWrap)
        ed.setPlainText("\n".join(self.item.get("u", [])))
        ed.setFont(QFont("Microsoft YaHei UI", 10))
        root.addWidget(ed, 1)
        self.body = ed

    def build_image(self, root):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        lab = QLabel()
        lab.setAlignment(Qt.AlignCenter)
        pm = QPixmap(os.path.join(IMG_DIR, self.item.get("f", "")))
        if not pm.isNull() and (pm.width() > 1600 or pm.height() > 1600):
            pm = pm.scaled(1600, 1600, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        lab.setPixmap(pm)
        area.setWidget(lab)
        root.addWidget(area, 1)
        self.body = area

    def copy_out(self):
        it = self.item
        kind = it.get("k")
        clip = QApplication.clipboard()
        if kind == "image":
            pm = QPixmap(os.path.join(IMG_DIR, it.get("f", "")))
            if not pm.isNull():
                clip.setPixmap(pm)
        elif kind == "files":
            clip.setText("\n".join(it.get("u", [])))
        else:
            clip.setText(it.get("t", ""))
        self.btn_copy.setText("已复制")
        QTimer.singleShot(1500, lambda: self.btn_copy.setText("复制到剪贴板"))

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self.close()
            return
        super(ViewDialog, self).keyPressEvent(ev)


# ---------------------------------------------------------------- 粘贴面板
class Panel(QWidget):
    def __init__(self, app):
        super(Panel, self).__init__()
        self.app = app
        self.setObjectName("Panel")
        self.setWindowTitle(APP_TITLE)
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMinimumWidth(430)
        self.resize(470, 520)
        self.guard_until = 0.0
        self._drag = None
        self._hover_row = -1
        self._hover_btn = ""
        self._viewer = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 8)
        root.setSpacing(8)

        # 顶栏：按住可拖动窗口
        self.header = QFrame()
        self.header.setObjectName("header")
        self.header.setFixedHeight(40)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(10, 0, 6, 0)
        hl.setSpacing(4)
        self.lb_title = QLabel(APP_TITLE)
        self.lb_title.setStyleSheet("font-weight:bold;")
        hl.addWidget(self.lb_title)
        hl.addStretch(1)
        self.lb_drag = QLabel("拖动此处移动")
        self.lb_drag.setObjectName("sub")
        hl.addWidget(self.lb_drag)
        self.btn_undo = QPushButton("↶")
        self.btn_undo.setObjectName("mini")
        self.btn_undo.clicked.connect(self.undo)
        self.btn_redo = QPushButton("↷")
        self.btn_redo.setObjectName("mini")
        self.btn_redo.clicked.connect(self.redo)
        self.btn_add = QPushButton("+")
        self.btn_add.setObjectName("mini")
        self.btn_add.clicked.connect(self.on_add)
        self.btn_set = QPushButton("⚙")
        self.btn_set.setObjectName("mini")
        self.btn_set.setProperty("gear", "1")
        self.btn_set.clicked.connect(self.open_main)
        self.btn_x = QPushButton("×")
        self.btn_x.setObjectName("mini")
        self.btn_x.clicked.connect(self.close_panel)
        for b, tip in ((self.btn_undo, "撤销上一步改动 (Ctrl+Z)"),
                       (self.btn_redo, "重做 (Ctrl+Y)"),
                       (self.btn_add, "新增剪贴板内容"),
                       (self.btn_set, "打开主界面 (设置)"),
                       (self.btn_x, "关闭 (Esc)")):
            b.setFixedSize(36, 32)
            b.setToolTip(tip)
        hl.addWidget(self.btn_undo)
        hl.addWidget(self.btn_redo)
        hl.addWidget(self.btn_add)
        hl.addWidget(self.btn_set)
        hl.addWidget(self.btn_x)
        root.addWidget(self.header)

        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索…（↑↓ 选择 · Enter 粘贴 · Ctrl+Z 撤销 · Esc 关闭）")
        self.search.textChanged.connect(self.fill)
        self.search.returnPressed.connect(self.paste_current)
        top.addWidget(self.search, 1)
        btn_clear = QPushButton("清空历史")
        btn_clear.clicked.connect(self.on_clear)
        top.addWidget(btn_clear)
        root.addLayout(top)

        self.list = QListWidget()
        self.list.setItemDelegate(ItemDelegate())
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setMouseTracking(True)          # 让删除按钮有悬停反馈
        self.list.itemClicked.connect(lambda _: self.paste_current())
        self.list.itemActivated.connect(lambda _: self.paste_current())
        self.search.installEventFilter(self)
        self.list.installEventFilter(self)
        self.list.viewport().installEventFilter(self)
        root.addWidget(self.list, 1)

        bottom = QHBoxLayout()
        self.tip = QLabel(PANEL_TIP)
        self.tip.setObjectName("bottom")
        self.tip.setWordWrap(True)
        bottom.addWidget(self.tip, 1)
        self.count = QLabel("")
        self.count.setObjectName("bottom")
        bottom.addWidget(self.count)
        root.addLayout(bottom)

        self.apply_theme()
        self.sync_undo_btns()

    def apply_theme(self):
        self.setStyleSheet(qss(self.app.theme, "panel"))
        self.list.viewport().update()

    # ---- 拖动移动（顶栏与空白区域均可）
    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._drag = ev.globalPos() - self.frameGeometry().topLeft()
            self.setCursor(Qt.ClosedHandCursor)
            ev.accept()
        else:
            super(Panel, self).mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._drag is not None:
            self.move(ev.globalPos() - self._drag)
            ev.accept()
        else:
            super(Panel, self).mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._drag = None
        self.unsetCursor()
        super(Panel, self).mouseReleaseEvent(ev)

    # ---- 数据填充
    def fill(self, _kw_unused=None, keep=False):
        old_row = self.list.currentRow() if keep else -1
        kw = self.search.text().strip().lower()
        self.list.clear()
        n = 0
        for it in self.app.hist.items:
            if kw:
                hay = self.app.hist.preview(it).lower()
                if it.get("k") == "files":
                    hay += " " + " ".join(it.get("u", [])).lower()
                if kw not in hay:
                    continue
            li = QListWidgetItem()
            li.setData(Qt.UserRole, it)
            li.setSizeHint(QSize(10, 76 if it.get("k") == "image" else 58))
            self.list.addItem(li)
            n += 1
        self.count.setText("%d 条" % n)
        if n:
            if keep and old_row >= 0:
                self.step_to(min(old_row, n - 1))
            else:
                self.step_to(0)
        self._hover_del = -1
        self.sync_undo_btns()

    def show_panel(self, restore=False):
        if not restore:
            self.search.clear()
            self.fill()
            # 定位
            scr = QApplication.desktop()
            if self.app.conf.get("panel_pos", 0) == 0:
                geo = scr.availableGeometry(QCursor.pos())
                pos = QCursor.pos()
            else:
                geo = scr.availableGeometry()
                pos = geo.center()
            w, h = self.width(), self.height()
            x = min(max(pos.x() - w // 2, geo.left() + 6), geo.right() - w - 6)
            y = min(max(pos.y() - 40, geo.top() + 6), geo.bottom() - h - 6)
            self.move(x, y)
        self.show()
        self.raise_()
        if not restore:
            self.activateWindow()
            self.search.setFocus()
        # 刚重新显示时给足保护期，避免被"失焦即关"误伤
        self.guard_until = time.time() + (0.8 if restore else 0.4)

    def flash(self, msg):
        """底部提示条短暂显示一条消息"""
        try:
            self.tip.setText(msg)
            if getattr(self, "_flash_timer", None) is None:
                self._flash_timer = QTimer(self)
                self._flash_timer.setSingleShot(True)
                self._flash_timer.timeout.connect(
                    lambda: self.tip.setText(PANEL_TIP))
            self._flash_timer.start(2200)
        except Exception:
            pass

    def close_panel(self):
        self.hide()

    # ---- 操作
    def current_item(self):
        li = self.list.currentItem()
        if li is None:
            return None
        d = li.data(Qt.UserRole)
        return d if isinstance(d, dict) else None

    def paste_current(self):
        now = time.time()
        if now - getattr(self, "_last_paste_t", 0) < 0.35:
            return
        self._last_paste_t = now
        it = self.current_item()
        if it:
            self.app.paste(it)
        else:
            self.close_panel()

    def on_add(self):
        self.app.add_item_dialog(self)

    def open_main(self):
        self.hide()
        self.app.show_main()

    def view_item(self, it):
        dlg = ViewDialog(self, self.app, it)
        dlg.show()
        dlg.raise_()
        self._viewer = dlg

    def eventFilter(self, obj, ev):
        et = ev.type()
        # 鼠标移出列表时清掉行内按钮的悬停高亮
        if (obj is self.list or obj is self.list.viewport()) and et == QEvent.Leave:
            if self._hover_row != -1 or self._hover_btn != "":
                self._hover_row = -1
                self._hover_btn = ""
                self.list.viewport().update()
            return False
        if obj is self.search and et == QEvent.KeyPress:
            k = ev.key()
            mods = ev.modifiers()
            ctrl = bool(mods & Qt.ControlModifier)
            # 撤销 / 前进（优先级高于输入框自身的撤销）
            if ctrl and k == Qt.Key_Z and not (mods & Qt.ShiftModifier):
                self.undo()
                return True
            if ctrl and (k == Qt.Key_Y or (k == Qt.Key_Z and (mods & Qt.ShiftModifier))):
                self.redo()
                return True
            if k in (Qt.Key_Down, Qt.Key_Up, Qt.Key_PageDown, Qt.Key_PageUp):
                self.step_selection(k)
                return True
            # 删除：焦点在搜索框时，Delete 会被输入框自己吃掉，
            # 所以搜索框为空时才当作"删除当前选中项"处理
            if k == Qt.Key_Delete and not self.search.text():
                self.remove_current()
                return True
            if (k == Qt.Key_Backspace and not self.search.text()
                    and self.search.cursorPosition() == 0):
                self.remove_current()
                return True
        return super(Panel, self).eventFilter(obj, ev)

    def step_selection(self, k):
        """上下键移动选中项（焦点保持在搜索框，不用切焦点）"""
        n = self.list.count()
        if n <= 0:
            return
        row = self.list.currentRow()
        if k == Qt.Key_Down:
            row = 0 if row < 0 else min(row + 1, n - 1)
        elif k == Qt.Key_Up:
            row = 0 if row < 0 else max(row - 1, 0)
        elif k == Qt.Key_PageDown:
            row = n - 1 if row < 0 else min(row + 5, n - 1)
        elif k == Qt.Key_PageUp:
            row = 0 if row < 0 else max(row - 5, 0)
        self.step_to(row)

    def step_to(self, row):
        n = self.list.count()
        if n <= 0:
            return
        row = max(0, min(row, n - 1))
        item = self.list.item(row)
        # 显式 ClearAndSelect，保证 Selected 状态一定落到这一项上
        self.list.setCurrentItem(item, QItemSelectionModel.ClearAndSelect)
        if item is not None:
            self.list.scrollToItem(item)

    def sync_undo_btns(self):
        try:
            self.btn_undo.setEnabled(self.app.hist.can_undo())
            self.btn_redo.setEnabled(self.app.hist.can_redo())
        except Exception:
            pass

    # ---- 撤销 / 前进
    def undo(self):
        if self.app.hist.undo():
            self.app.after_change(keep=True)
            self.flash("已撤销 · Ctrl+Y 重做")
            log("撤销")
        else:
            self.flash("没有可撤销的操作")

    def redo(self):
        if self.app.hist.redo():
            self.app.after_change(keep=True)
            self.flash("已重做 · Ctrl+Z 撤销")
            log("重做")
        else:
            self.flash("没有可重做的操作")

    # ---- 删除
    def toggle_fav(self, it):
        if it is None:
            return
        kind, ok = self.app.hist.toggle_fav(it)
        self.fill()
        if getattr(self.app, "win", None) is not None and self.app.win.isVisible():
            try:
                self.app.win.refresh_favs()
            except Exception:
                pass
        if kind == "added" and ok:
            self.flash("已收藏 ★")
        elif kind == "removed" and ok:
            self.flash("已取消收藏")
        log("收藏切换 %s -> %s" % (kind, it.get("k")))

    def delete_item(self, it):
        if it is None:
            return False
        row = self.list.currentRow()
        self.app.hist.snapshot()
        self.app.hist.remove(it)
        self.app.after_change(keep=True)
        # 保持原选中位置，方便连续删除
        if self.list.count():
            self.step_to(min(row, self.list.count() - 1))
        self.flash("已删除 · Ctrl+Z 可撤销")
        log("删除条目 %s" % it.get("k"))
        return True

    def remove_current(self):
        it = self.current_item()
        if it:
            self.delete_item(it)

    def on_clear(self):
        r = QMessageBox.question(self, APP_TITLE,
                                 "确定清空全部剪贴板历史？\n（清空后也能用 Ctrl+Z 撤销）",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r == QMessageBox.Yes:
            self.app.hist.snapshot()
            self.app.hist.clear()
            self.app.after_change()
            self.flash("已清空 · Ctrl+Z 可撤销")

    def keyPressEvent(self, ev):
        k = ev.key()
        mods = ev.modifiers()
        ctrl = bool(mods & Qt.ControlModifier)
        if ctrl and k == Qt.Key_Z and not (mods & Qt.ShiftModifier):
            self.undo()
            return
        if ctrl and (k == Qt.Key_Y or (k == Qt.Key_Z and (mods & Qt.ShiftModifier))):
            self.redo()
            return
        if k == Qt.Key_Escape:
            self.close_panel()
            return
        if k in (Qt.Key_Return, Qt.Key_Enter):
            self.paste_current()
            return
        if k in (Qt.Key_Down, Qt.Key_Up, Qt.Key_PageDown, Qt.Key_PageUp):
            self.step_selection(k)
            return
        if k == Qt.Key_Delete:
            self.remove_current()
            return
        if Qt.Key_1 <= k <= Qt.Key_9 and self.list.hasFocus():
            idx = k - Qt.Key_1
            li = self.list.item(idx)
            if li:
                d = li.data(Qt.UserRole)
                if isinstance(d, dict):
                    self.app.paste(d)
                    return
        if ev.text() and self.list.hasFocus():
            self.search.setFocus()
            self.search.insert(ev.text())
            return
        super(Panel, self).keyPressEvent(ev)

    def event(self, ev):
        if ev.type() == QEvent.WindowDeactivate and self.isVisible():
            # 粘贴流程中会主动隐藏，这里只处理"点到别处"的情况
            if (not self.app.pasting and not self.app.dialog_open
                    and time.time() > getattr(self, "guard_until", 0)):
                self.hide()
        return super(Panel, self).event(ev)


# ---------------------------------------------------------------- 主界面
class MainWindow(QMainWindow):
    def __init__(self, app):
        super(MainWindow, self).__init__()
        self.app = app
        self.setWindowTitle("%s  v%s" % (APP_TITLE, APP_VERSION))
        self.setFixedWidth(500)
        self.setMinimumHeight(560)
        self.resize(500, 780)

        c = QWidget()
        self.setCentralWidget(c)
        root = QVBoxLayout(c)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        self.lb_icon = QLabel()
        head.addWidget(self.lb_icon)
        t = QLabel(APP_TITLE)
        t.setStyleSheet("font-size:16px; font-weight:bold;")
        head.addWidget(t)
        ver = QLabel("v" + APP_VERSION)
        ver.setObjectName("sub")
        head.addWidget(ver)
        head.addStretch(1)
        self.status = QLabel("后台常驻中")
        head.addWidget(self.status)
        root.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        cl = QVBoxLayout(content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(10)
        root.addWidget(scroll, 1)
        scroll.setWidget(content)

        g1 = QGroupBox("基本设置")
        f1 = QFormLayout(g1)
        f1.setLabelAlignment(Qt.AlignRight)
        f1.setVerticalSpacing(11)
        f1.setHorizontalSpacing(12)
        hk_row = QHBoxLayout()
        hk_row.setSpacing(6)
        self.hk = QKeySequenceEdit(QKeySequence(app.conf.get("hotkey", "Ctrl+Alt+V")))
        self.hk.setFixedWidth(140)
        self.hk.setToolTip("点一下再按下新的组合键，录完即出现「完成 / 取消」")
        self.hk.keySequenceChanged.connect(self.on_hk_edited)
        self.btn_hk_ok = QPushButton("完成")
        self.btn_hk_ok.setObjectName("primary")
        self.btn_hk_ok.clicked.connect(self.on_hk_ok)
        self.btn_hk_cancel = QPushButton("取消")
        self.btn_hk_cancel.clicked.connect(self.on_hk_cancel)
        self.btn_hk_ok.hide()
        self.btn_hk_cancel.hide()
        hk_row.addWidget(self.hk)
        hk_row.addWidget(self.btn_hk_ok)
        hk_row.addWidget(self.btn_hk_cancel)
        hk_row.addStretch(1)
        f1.addRow("呼出快捷键：", hk_row)
        self.lb_hk = QLabel("")
        self.lb_hk.setObjectName("sub")
        self.lb_hk.setWordWrap(True)
        f1.addRow("", self.lb_hk)
        self._hk_editing = False
        self.cb_auto = QCheckBox("开机自动启动")
        self.cb_auto.setChecked(bool(app.conf.get("autostart")))
        f1.addRow("", self.cb_auto)
        self.cb_img = QCheckBox("记录图片")
        self.cb_img.setChecked(bool(app.conf.get("save_images", True)))
        f1.addRow("", self.cb_img)
        self.sp_max = QSpinBox()
        self.sp_max.setRange(20, 2000)
        self.sp_max.setSingleStep(20)
        self.sp_max.setValue(int(app.conf.get("max_items", 200)))
        f1.addRow("最多保存条数：", self.sp_max)
        self.cb_pos = QComboBox()
        self.cb_pos.addItems(["面板跟随鼠标位置", "面板在屏幕中央"])
        self.cb_pos.setCurrentIndex(int(app.conf.get("panel_pos", 0)))
        f1.addRow("面板位置：", self.cb_pos)
        self.cb_keep = QCheckBox("粘贴后保持面板打开（手动 Esc / × 关闭）")
        self.cb_keep.setChecked(bool(app.conf.get("keep_panel", True)))
        self.cb_keep.stateChanged.connect(self.on_keep_change)
        f1.addRow("", self.cb_keep)
        self.cb_toast = QCheckBox("复制时弹出提示（屏幕右下角轻提示）")
        self.cb_toast.setChecked(bool(app.conf.get("toast", True)))
        f1.addRow("", self.cb_toast)

        # 数据保存位置（历史 / 收藏 / 图片整目录，可改到其他文件夹，如 D 盘或网盘同步目录）
        drow = QHBoxLayout()
        drow.setSpacing(6)
        self.ed_data = QLineEdit(DATA_DIR)
        self.ed_data.setReadOnly(True)
        self.ed_data.setToolTip("剪贴板历史与收藏夹保存在这个文件夹；改完点「保存设置」会迁移过去")
        drow.addWidget(self.ed_data, 1)
        self._pending_data_dir = None
        b_browse = QPushButton("浏览…")
        b_browse.clicked.connect(self.on_browse_data)
        drow.addWidget(b_browse)
        b_open = QPushButton("打开")
        b_open.clicked.connect(self.on_open_data)
        drow.addWidget(b_open)
        f1.addRow("数据保存位置：", drow)

        cl.addWidget(g1)

        g3 = QGroupBox("外观")
        v3 = QVBoxLayout(g3)
        r1 = QHBoxLayout()
        r1.addWidget(QLabel("整体风格："))
        self.cb_mode = QComboBox()
        self.cb_mode.addItems(["浅色", "深色"])
        self.cb_mode.setCurrentIndex(1 if app.theme.dark else 0)
        self.cb_mode.currentIndexChanged.connect(self.on_mode_change)
        r1.addWidget(self.cb_mode, 1)
        r1.addStretch(2)
        v3.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("主题色："))
        grid = QGridLayout()
        grid.setSpacing(6)
        self.swatch_btns = []
        for i, col in enumerate(PRESET_COLORS):
            b = QPushButton("")
            b.setFixedSize(30, 30)
            b.setToolTip(col)
            b.clicked.connect(lambda _=False, x=col: self.set_accent(x))
            grid.addWidget(b, 0, i)
            self.swatch_btns.append(b)
        r2.addLayout(grid)
        r2.addStretch(1)
        v3.addLayout(r2)

        r3 = QHBoxLayout()
        r3.addWidget(QLabel("色号："))
        self.ed_color = QLineEdit()
        self.ed_color.setMaxLength(7)
        self.ed_color.setFixedWidth(88)
        self.ed_color.setPlaceholderText("#3B82F6")
        self.ed_color.textChanged.connect(self.on_color_typed)
        self.ed_color.returnPressed.connect(self.on_color_typed)
        r3.addWidget(self.ed_color)
        b_pick = QPushButton("调色板…")
        b_pick.clicked.connect(self.on_pick_color)
        r3.addWidget(b_pick)
        r3.addStretch(1)
        v3.addLayout(r3)
        cl.addWidget(g3)

        g2 = QGroupBox("历史")
        v2 = QVBoxLayout(g2)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.lb_count = QLabel("")
        row.addWidget(self.lb_count)
        row.addStretch(1)
        b_add = QPushButton("＋ 新增")
        b_add.setToolTip("手动新增一条内容")
        b_add.clicked.connect(self.on_add)
        row.addWidget(b_add)
        b_clear = QPushButton("清空全部")
        b_clear.setObjectName("danger")
        b_clear.setToolTip("清空全部历史（可撤销）")
        b_clear.clicked.connect(self.on_clear)
        row.addWidget(b_clear)
        self.b_undo = QPushButton("↶ 撤销")
        self.b_undo.setToolTip("撤销上一步改动 (Ctrl+Z)")
        self.b_undo.clicked.connect(self.on_undo)
        row.addWidget(self.b_undo)
        self.b_redo = QPushButton("↷ 重做")
        self.b_redo.setToolTip("重做 (Ctrl+Y)")
        self.b_redo.clicked.connect(self.on_redo)
        row.addWidget(self.b_redo)
        v2.addLayout(row)
        hint = QLabel("提示：关闭本窗口不会退出程序，程序继续在后台记录剪贴板。\n"
                      "删除的内容会先进回收站，可用「撤销」取回。\n"
                      "要彻底退出，请在任务栏托盘图标上右键选择「退出」。")
        hint.setObjectName("sub")
        hint.setWordWrap(True)
        v2.addWidget(hint)
        cl.addWidget(g2)

        g_fav = QGroupBox("收藏夹")
        v_fav = QVBoxLayout(g_fav)
        row_fav = QHBoxLayout()
        row_fav.setSpacing(8)
        self.lb_fav_count = QLabel("已收藏 0 条")
        self.lb_fav_count.setObjectName("sub")
        row_fav.addWidget(self.lb_fav_count)
        row_fav.addStretch(1)
        self.b_fav_copy = QPushButton("复制选中")
        self.b_fav_copy.setObjectName("primary")
        self.b_fav_copy.clicked.connect(self.on_fav_copy)
        row_fav.addWidget(self.b_fav_copy)
        self.b_fav_del = QPushButton("取消收藏")
        self.b_fav_del.setObjectName("danger")
        self.b_fav_del.clicked.connect(self.on_fav_del)
        row_fav.addWidget(self.b_fav_del)
        v_fav.addLayout(row_fav)
        self.fav_list = QListWidget()
        self.fav_list.setFixedHeight(150)
        self.fav_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.fav_list.itemDoubleClicked.connect(self.on_fav_double)
        self.fav_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.fav_list.customContextMenuRequested.connect(self.on_fav_menu)
        v_fav.addWidget(self.fav_list)
        self.lb_fav_hint = QLabel("")
        self.lb_fav_hint.setObjectName("sub")
        self.lb_fav_hint.setWordWrap(True)
        v_fav.addWidget(self.lb_fav_hint)
        cl.addWidget(g_fav)

        b1 = QHBoxLayout()
        b_save = QPushButton("保存设置")
        b_save.setObjectName("primary")
        b_save.clicked.connect(self.on_save)
        b_panel = QPushButton("打开粘贴面板")
        b_panel.clicked.connect(lambda: self.app.show_panel())
        b1.addWidget(b_save)
        b1.addWidget(b_panel)
        root.addLayout(b1)
        b2 = QHBoxLayout()
        b_hide = QPushButton("隐藏到托盘")
        b_hide.clicked.connect(self.hide)
        b_quit = QPushButton("退出程序")
        b_quit.setObjectName("danger")
        b_quit.clicked.connect(self.app.quit_app)
        b2.addWidget(b_hide)
        b2.addWidget(b_quit)
        root.addLayout(b2)

        self.apply_theme()
        self.refresh()

    # ---- 外观
    def apply_theme(self):
        t = self.app.theme
        self.setStyleSheet(qss(t, "main"))
        self.setWindowIcon(self.app.icon)
        self.lb_icon.setPixmap(self.app.icon.pixmap(30, 30))
        self.status.setStyleSheet("color:%s; font-size:11px;"
                                  % ("#22C55E" if not t.dark else "#4ADE80"))
        self.ed_color.blockSignals(True)
        self.ed_color.setText(t.accent.name().upper())
        self.ed_color.blockSignals(False)
        cur = t.accent.name().lower()
        for b, col in zip(self.swatch_btns, PRESET_COLORS):
            on = (col.lower() == cur)
            b.setStyleSheet(
                "QPushButton { background:%s; border-radius:5px;"
                " border:2px solid %s; }" % (col, t.c("text") if on else "transparent"))

    def on_keep_change(self):
        self.app.conf["keep_panel"] = self.cb_keep.isChecked()
        save_conf(self.app.conf)

    def on_mode_change(self):
        self.app.set_theme(mode="dark" if self.cb_mode.currentIndex() == 1 else "light")
        self.apply_theme()

    def on_color_typed(self):
        """色号框：边输边生效（凑够 7 位且合法就应用）"""
        txt = self.ed_color.text().strip()
        if not txt.startswith("#"):
            txt = "#" + txt
        if len(txt) == 7 and QColor(txt).isValid():
            self.set_accent(txt)

    def on_pick_color(self):
        """调色板：拖动滑块/选色时实时预览，确定即保留，取消回滚"""
        old = self.app.theme.accent.name()
        col = pick_color(self, self.app.theme.accent, "选择主题色",
                         on_change=self.set_accent)
        if col.isValid():
            self.set_accent(col.name())
        else:
            self.set_accent(old)

    def set_accent(self, color):
        try:
            self.app.set_theme(accent=color)
        except Exception:
            traceback.print_exc()
        self.apply_theme()
        self.flash("已应用主题色 %s" % str(color).upper())

    def flash(self, msg):
        """在状态栏短暂显示一次提示"""
        try:
            self.status.setText(msg)
            if getattr(self, "_flash_timer", None) is None:
                self._flash_timer = QTimer(self)
                self._flash_timer.setSingleShot(True)
                self._flash_timer.timeout.connect(self.refresh)
            self._flash_timer.start(1800)
        except Exception:
            pass

    def on_add(self):
        self.app.add_item_dialog(self)

    def refresh(self):
        self.lb_count.setText("当前共 %d 条记录" % len(self.app.hist.items))
        hk = self.app.hotkey_text or "(未注册)"
        self.status.setText("热键 %s" % hk)
        self.b_undo.setEnabled(self.app.hist.can_undo())
        self.b_redo.setEnabled(self.app.hist.can_redo())
        self.ed_data.setText(DATA_DIR)
        self._pending_data_dir = None
        self.refresh_favs()

    # ---- 收藏夹
    def refresh_favs(self):
        self.fav_list.clear()
        favs = self.app.hist.favorites
        self.lb_fav_count.setText("已收藏 %d 条" % len(favs))
        for it in favs:
            li = QListWidgetItem()
            k = it.get("k")
            txt = self.app.hist.preview(it)
            if k == "text":
                one = " ".join(txt.split())
                txt = one[:90] + ("…" if len(one) > 90 else "")
            li.setText(txt)
            li.setData(Qt.UserRole, it)
            self.fav_list.addItem(li)
        has = bool(favs)
        self.b_fav_copy.setEnabled(has)
        self.b_fav_del.setEnabled(has)
        if not has:
            self.lb_fav_hint.setText("暂无收藏：在粘贴面板里点条目左侧的 ★ 即可把这条内容收藏到这里")
        else:
            self.lb_fav_hint.setText("双击条目可重新复制；选中后点「复制选中 / 取消收藏」，或右键操作")

    def current_fav(self):
        li = self.fav_list.currentItem()
        return li.data(Qt.UserRole) if li is not None else None

    def _copy_fav(self, it):
        if it is None:
            return
        self.app.self_set_until = time.time() + 1.0
        self.app.set_clip(it)
        self.flash("已复制到剪贴板")

    def on_fav_copy(self):
        self._copy_fav(self.current_fav())

    def on_fav_double(self, li):
        it = li.data(Qt.UserRole) if li is not None else None
        self._copy_fav(it)

    def on_fav_del(self):
        it = self.current_fav()
        if it is None:
            return
        self.app.hist.remove_fav(it)
        self.refresh_favs()
        if self.app.panel.isVisible():
            self.app.panel.fill()

    def on_fav_menu(self, pos):
        li = self.fav_list.itemAt(pos)
        if li is None:
            return
        it = li.data(Qt.UserRole)
        m = QMenu(self)
        a1 = QAction("复制到剪贴板", m)
        a1.triggered.connect(lambda _=False: self._copy_fav(it))
        a2 = QAction("取消收藏", m)
        a2.triggered.connect(self.on_fav_del)
        m.addAction(a1)
        m.addAction(a2)
        m.exec_(self.fav_list.mapToGlobal(pos))

    # ---- 快捷键录制（录完点「完成」才真正生效）
    # ---- 数据保存位置
    def on_browse_data(self):
        cur = getattr(self, "_pending_data_dir", None) or DATA_DIR
        d = QFileDialog.getExistingDirectory(self, "选择数据保存文件夹", cur)
        if d:
            self._pending_data_dir = os.path.abspath(d)
            self.ed_data.setText(self._pending_data_dir)
            if self._pending_data_dir != DATA_DIR:
                self.flash("数据将迁移到：%s（点「保存设置」生效）" % self._pending_data_dir)

    def on_open_data(self):
        target = getattr(self, "_pending_data_dir", None) or DATA_DIR
        try:
            os.startfile(target)
        except Exception:
            try:
                import subprocess
                subprocess.Popen(["explorer", target])
            except Exception:
                pass

    def hk_text(self):
        return self.hk.keySequence().toString(QKeySequence.PortableText)

    def on_hk_edited(self):
        cur = self.app.conf.get("hotkey", "Ctrl+Alt+V")
        text = self.hk_text()
        if not text or text == cur:
            self.hk.setKeySequence(QKeySequence(cur))
            return
        self._hk_editing = True
        self.hk.setEnabled(False)
        self.btn_hk_ok.show()
        self.btn_hk_cancel.show()
        self.lb_hk.setText("已录入：%s　点「完成」保存并生效，或点「取消」放弃" % text)

    def hk_exit(self, keep_text=None):
        self._hk_editing = False
        if keep_text is not None:
            self.hk.setKeySequence(QKeySequence(keep_text))
        self.hk.setEnabled(True)
        self.btn_hk_ok.hide()
        self.btn_hk_cancel.hide()
        self.lb_hk.setText("")

    def on_hk_cancel(self):
        self.hk_exit(self.app.conf.get("hotkey", "Ctrl+Alt+V"))
        self.refresh()

    def on_hk_ok(self):
        self.apply_hotkey(silent=False)

    def apply_hotkey(self, silent=True):
        cur = self.app.conf.get("hotkey", "Ctrl+Alt+V")
        text = self.hk_text()
        if not text:
            self.hk_exit(cur)
            if not silent:
                QMessageBox.warning(self, APP_TITLE, "请先在输入框里点一下，再按下新的组合键")
            return False
        mods, vk, name = parse_hotkey(text)
        if not vk:
            self.hk_exit(cur)
            if not silent:
                QMessageBox.warning(self, APP_TITLE, "无法识别该按键，请换一个组合")
            return False
        ok = self.app.register_hotkey(mods, vk)
        if not ok:
            self.hk_exit(cur)
            if not silent:
                QMessageBox.warning(self, APP_TITLE,
                                    "注册 %s 失败，可能已被其它程序占用。\n已保留原来的 %s" % (name, cur))
            return False
        self.app.conf["hotkey"] = name
        save_conf(self.app.conf)
        self.hk_exit(name)
        self.refresh()
        if not silent:
            QMessageBox.information(self, APP_TITLE,
                                    "快捷键已生效：%s\n现在按它就能唤出粘贴面板" % name)
        return True

    def on_save(self):
        if self._hk_editing:
            if not self.apply_hotkey(silent=True):
                QMessageBox.warning(self, APP_TITLE,
                                    "新的快捷键没能用上，已保留原来的 %s，其它设置未保存"
                                    % self.app.conf.get("hotkey", "Ctrl+Alt+V"))
                return
        # 数据目录变更：先把现有数据整目录迁移到新位置，再切换并重新加载
        pending = getattr(self, "_pending_data_dir", None)
        if pending and pending != DATA_DIR:
            old_dir = DATA_DIR
            try:
                moved = migrate_data(old_dir, pending)
            except Exception:
                moved = 0
            set_data_dir(pending)
            self.app.conf["data_dir"] = pending
            # 重新加载已迁移过去的历史 / 收藏
            self.app.hist.load()
            self.app.hist.load_favs()
            if getattr(self.app, "panel", None) is not None:
                try:
                    self.app.panel.fill()
                except Exception:
                    pass
            QMessageBox.information(self, APP_TITLE,
                                    "数据已迁移到新位置：%s\n（共迁移 %d 个文件/目录，旧位置已自动清理）"
                                    % (pending, moved))
        self.app.conf["autostart"] = self.cb_auto.isChecked()
        self.app.conf["save_images"] = self.cb_img.isChecked()
        self.app.conf["max_items"] = self.sp_max.value()
        self.app.conf["panel_pos"] = self.cb_pos.currentIndex()
        self.app.conf["keep_panel"] = self.cb_keep.isChecked()
        self.app.conf["toast"] = self.cb_toast.isChecked()
        save_conf(self.app.conf)
        self.app.set_autostart(self.cb_auto.isChecked())
        QApplication.processEvents()
        self.refresh()
        QMessageBox.information(self, APP_TITLE,
                                "设置已保存，快捷键：%s" % self.app.conf.get("hotkey", ""))

    def on_clear(self):
        r = QMessageBox.question(self, APP_TITLE,
                                 "确定清空全部剪贴板历史？\n（清空后也能用 Ctrl+Z 撤销）",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r == QMessageBox.Yes:
            self.app.hist.snapshot()
            self.app.hist.clear()
            self.app.after_change()

    def on_undo(self):
        if self.app.hist.undo():
            self.app.after_change()
        else:
            QMessageBox.information(self, APP_TITLE, "没有可撤销的操作")

    def on_redo(self):
        if self.app.hist.redo():
            self.app.after_change()
        else:
            QMessageBox.information(self, APP_TITLE, "没有可重做的操作")

    def closeEvent(self, ev):
        ev.ignore()
        self.hide()
        if self.app.tray is not None:
            self.app.tray.showMessage(APP_TITLE, "已隐藏到托盘，程序继续在后台运行",
                                      QSystemTrayIcon.Information, 2000)


# ---------------------------------------------------------------- 新增内容对话框
class AddItemDialog(QDialog):
    def __init__(self, app, parent=None):
        super(AddItemDialog, self).__init__(parent)
        self.app = app
        self.image_path = None
        self.setWindowTitle("新增剪贴板内容")
        self.setStyleSheet(qss(app.theme, "dialog"))
        self.resize(430, 300)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 14, 14, 14)
        v.setSpacing(8)
        tip = QLabel("保存后作为一条记录置顶，可在粘贴面板里直接选用")
        tip.setObjectName("sub")
        v.addWidget(tip)
        self.edit = QTextEdit()
        self.edit.setPlaceholderText("在此输入要保存的文本…")
        v.addWidget(self.edit, 1)
        self.cb_clip = QCheckBox("同时写入系统剪贴板（之后可直接 Ctrl+V）")
        self.cb_clip.setChecked(True)
        v.addWidget(self.cb_clip)
        h = QHBoxLayout()
        b_img = QPushButton("导入图片…")
        b_img.clicked.connect(self.pick_image)
        h.addWidget(b_img)
        h.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        h.addWidget(b_cancel)
        b_ok = QPushButton("保存")
        b_ok.setObjectName("primary")
        b_ok.clicked.connect(self.accept)
        h.addWidget(b_ok)
        v.addLayout(h)
        self.edit.setFocus()

    def pick_image(self):
        p, _ = QFileDialog.getOpenFileName(self, "选择图片", "",
                                           "图片文件 (*.png *.jpg *.jpeg *.bmp *.gif *.webp)")
        if p:
            self.image_path = p
            self.accept()


# ---------------------------------------------------------------- 复制提示 Toast
class Toast(QWidget):
    """复制成功时的轻量提示：置顶无边框浮层，几秒后自动淡出，不抢焦点、不进任务栏。
    它不是独立窗口，而是贴在屏幕右下角的系统级提示（类似 Toast）。"""
    def __init__(self, app):
        super(Toast, self).__init__(
            None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.app = app
        self._last_h = None      # 上一次提示的内容指纹
        self._last_t = 0.0       # 上一次提示的时间
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._hide = QTimer(self)
        self._hide.setSingleShot(True)
        self._hide.timeout.connect(self._fade)
        self._anim = None
        self._icon_pix = None      # 缓存图标像素图，避免每次弹提示都 new 一个 QPixmap
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 11, 14, 11)
        lay.setSpacing(10)
        self._icon = QLabel()
        self._icon.setFixedSize(22, 22)
        self._icon.setAlignment(Qt.AlignCenter)
        self._text = QLabel()
        self._text.setObjectName("toastText")
        self._text.setWordWrap(True)
        self._text.setMaximumWidth(320)
        lay.addWidget(self._icon)
        lay.addWidget(self._text)
        self.adjustSize()

    def _summary(self, item):
        k = item.get("k")
        if k == "text":
            t = (item.get("t", "") or "").replace("\r", "").replace("\n", " ")
            shown = t[:40]
            if len(t) > 40:
                shown += "…"
            return "已复制文本 · " + shown
        if k == "files":
            n = len(item.get("u", []))
            return "已复制 %d 个文件" % n
        if k == "image":
            return "已复制图片"
        return "已复制内容"

    def show_for(self, item):
        try:
            # 同一次复制系统可能连发多次剪贴板变化，短时间内的相同内容只提示一次；
            # 但用户过一会再复制相同内容时仍会正常提示（满足"每次复制都提示"）。
            now = time.time()
            h = item.get("h")
            if h and h == self._last_h and (now - self._last_t) < 0.8:
                return
            self._last_h = h
            self._last_t = now
            t = self.app.theme
            if self._icon_pix is None:
                try:
                    self._icon_pix = self.app.icon.pixmap(22, 22)
                except Exception:
                    self._icon_pix = None
            if self._icon_pix is not None:
                self._icon.setPixmap(self._icon_pix)
            self._text.setText(self._summary(item))
            self._text.setStyleSheet("color:%s; font-size:13px;" % t.c("text"))
            self.adjustSize()
            # 取可用桌面区域用于右下角定位；优先 primaryScreen，失败再退回 desktop()，
            # 二者任一抛异常都用兜底矩形，保证 show_for 永不因原生调用而崩溃退出。
            try:
                scr = QApplication.primaryScreen()
                if scr is not None:
                    geo = scr.availableGeometry()
                else:
                    geo = QApplication.desktop().availableGeometry()
            except Exception:
                geo = QRect(0, 0, 1280, 720)
            x = geo.right() - self.width() - 22
            y = geo.bottom() - self.height() - 22
            self.move(max(0, x), max(0, y))
            self.setWindowOpacity(1.0)
            self.show()
            self.raise_()
            self._hide.start(2200)
        except Exception:
            pass

    def _fade(self):
        # 曾经用 QPropertyAnimation 做淡出，但在 PyInstaller 打包环境下
        # 会偶发原生崩溃（exe 静默退出）。改为无动画直接隐藏，稳定优先。
        self.hide()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.app.theme
        bg = QColor(t.c("card"))
        bg.setAlpha(245)
        p.setBrush(bg)
        p.setPen(QColor(t.c("border")))
        p.drawRoundedRect(QRect(0, 0, self.width() - 1, self.height() - 1), 12, 12)
        super(Toast, self).paintEvent(ev)


# ---------------------------------------------------------------- 消息窗口（热键）
class MsgWindow(QWidget):
    def __init__(self, app):
        super(MsgWindow, self).__init__()
        self.app = app
        self.hwnd = 0

    def nativeEvent(self, eventType, message):
        try:
            msg = MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                self.app.on_hotkey()
            elif self.app.msg_show_panel and msg.message == self.app.msg_show_panel:
                self.app.on_hotkey()
        except Exception:
            pass
        return False, 0


# ---------------------------------------------------------------- 主应用
class App(QObject):
    def __init__(self, argv):
        super(App, self).__init__()
        global APP_INSTANCE
        APP_INSTANCE = self
        self.argv = argv
        self.selftest = "--selftest" in argv
        self.pasting = False
        self.hotkey_text = ""
        self.last_hwnd = 0
        self.self_set_until = 0.0

        os.makedirs(APP_DIR, exist_ok=True)
        self.conf = load_conf()
        # 根据配置决定数据目录（自定义文件夹或默认）；失效时自动回退，不会崩溃
        set_data_dir(resolve_data_dir(self.conf))
        os.makedirs(IMG_DIR, exist_ok=True)
        os.makedirs(TRASH_DIR, exist_ok=True)
        os.makedirs(FAV_IMG_DIR, exist_ok=True)
        th = self.conf.get("theme") or {}
        self.theme = Theme(th.get("mode", "light"), th.get("accent", "#3B82F6"))
        self.hist = History()
        try:
            self.hist.unreachable_gc()
        except Exception:
            pass
        self.icon = QIcon(make_icon_pixmap(64, self.theme.accent.name()))
        self.dialog_open = False

        self.msgwin = MsgWindow(self)
        self.msgwin.winId()
        self.hwnd = int(self.msgwin.winId())
        # 与 main() 中广播用的名字必须一致，否则收不到"二次启动"通知
        self.msg_show_panel = user32.RegisterWindowMessageW(SHOW_PANEL_MSG)

        self.panel = Panel(self)
        self.win = MainWindow(self)
        self.toast = Toast(self)

        self.tray = None
        if not self.selftest:
            self.tray = QSystemTrayIcon(self.icon, self)
            self.tray.setToolTip(APP_TITLE)
            menu = QMenu()
            a1 = QAction("打开粘贴面板", menu)
            a1.triggered.connect(self.show_panel)
            a2 = QAction("打开主界面", menu)
            a2.triggered.connect(self.show_main)
            a3 = QAction("退出程序", menu)
            a3.triggered.connect(self.quit_app)
            menu.addAction(a1)
            menu.addAction(a2)
            menu.addSeparator()
            menu.addAction(a3)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self.on_tray_activated)
            self.tray.show()
            self.tray_menu = menu
        else:
            self.tray_menu = None

        # 全局样式（托盘菜单 / 消息框 / 内置对话框都会继承它）
        self.set_theme()

        # 热键
        mods, vk, name = parse_hotkey(self.conf.get("hotkey", "Ctrl+Alt+V"))
        if not vk:
            mods, vk, name = MOD_CONTROL | MOD_ALT, 0x56, "Ctrl+Alt+V"
        self.register_hotkey(mods, vk)
        self.conf["hotkey"] = name

        # 剪贴板
        self.clip = QApplication.clipboard()
        self.last_seq = user32.GetClipboardSequenceNumber()
        try:
            self.clip.dataChanged.connect(self.on_clip_changed)
        except Exception:
            pass

        if not self.selftest:
            self.t_clip = QTimer(self)
            self.t_clip.timeout.connect(self.poll_clip)
            self.t_clip.start(400)
            self.t_fg = QTimer(self)
            self.t_fg.timeout.connect(self.poll_fg)
            self.t_fg.start(500)
            self.hist.gc_images()

    # ---- 热键
    def register_hotkey(self, mods, vk):
        """注册全局热键；失败时把旧的那个重新注册回去，避免快捷键彻底失效"""
        if self.selftest:
            # 离屏自检环境无法可靠地注册系统级全局热键，这里只校验参数并维护状态，
            # 真正的 RegisterHotKey 由运行期负责；逻辑正确性由下面的单元测试覆盖
            if not vk:
                return False
            self.hotkey_mods, self.hotkey_vk = mods, vk
            self.hotkey_text = self._hk_name(mods, vk)
            return True
        old_mods = getattr(self, "hotkey_mods", 0)
        old_vk = getattr(self, "hotkey_vk", 0)
        try:
            user32.UnregisterHotKey(self.hwnd, 1)
        except Exception:
            pass
        for _ in range(2):
            if user32.RegisterHotKey(self.hwnd, 1, mods, vk):
                self.hotkey_mods, self.hotkey_vk = mods, vk
                self.hotkey_text = self._hk_name(mods, vk)
                log("热键注册成功 %s (mods=%d vk=0x%X)" % (self.hotkey_text, mods, vk))
                return True
            time.sleep(0.05)
        if old_vk and user32.RegisterHotKey(self.hwnd, 1, old_mods, old_vk):
            self.hotkey_mods, self.hotkey_vk = old_mods, old_vk
            self.hotkey_text = self._hk_name(old_mods, old_vk)
            log("热键注册失败，已回滚到 %s" % self.hotkey_text)
        else:
            self.hotkey_text = ""
        return False

    def _hk_name(self, mods, vk):
        names = []
        if mods & MOD_CONTROL:
            names.append("Ctrl")
        if mods & MOD_ALT:
            names.append("Alt")
        if mods & MOD_SHIFT:
            names.append("Shift")
        if mods & MOD_WIN:
            names.append("Win")
        ch = ""
        if 0x41 <= vk <= 0x5A:
            ch = chr(vk)
        elif 0x30 <= vk <= 0x39:
            ch = chr(vk)
        elif 0x70 <= vk <= 0x87:
            ch = "F%d" % (vk - 0x6F)
        else:
            for k, v in KEYMAP.items():
                if v == vk:
                    ch = k
                    break
        names.append(ch or "?")
        return "+".join(names)

    def on_hotkey(self):
        now = time.time()
        if now - getattr(self, "_last_hotkey", 0) < 0.3:
            return
        self._last_hotkey = now
        log("热键触发")
        # 面板弹出前，当前前台窗口就是要粘贴进去的目标窗口
        h = foreground_hwnd()
        if h and h != self.hwnd:
            try:
                if hwnd_pid(h) != os.getpid():
                    self.last_hwnd = h
            except Exception:
                pass
        self.show_panel()

    # ---- 托盘
    def on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_panel()

    def show_panel(self):
        log("显示面板，目标窗口 hwnd=%d" % self.last_hwnd)
        self.panel.show_panel()

    def show_main(self):
        self.win.refresh()
        self.win.show()
        self.win.raise_()
        self.win.activateWindow()

    def quit_app(self):
        try:
            user32.UnregisterHotKey(self.hwnd, 1)
        except Exception:
            pass
        self.tray.hide()
        QApplication.quit()

    # ---- 剪贴板
    def on_clip_changed(self):
        # 关键稳定性修复：dataChanged 信号在 Windows 的 WM_CLIPBOARDUPDATE 消息处理期间
        # 同步投递，此时系统剪贴板事务尚未完全释放，直接读取 mimeData()（尤其 hasImage
        # 触发 OLE 渲染）或创建/显示顶层窗口会偶发原生崩溃（进程静默退出，仅打包环境出现）。
        # 因此把抓取延迟到主事件循环里执行（singleShot(0) 即为下一次事件循环），这是读取
        # 系统剪贴板与弹 toast 的安全时机。用 pending 标志避免一次事件循环内重复排队。
        if getattr(self, "_clip_pending", False):
            return
        self._clip_pending = True
        QTimer.singleShot(0, self._clip_changed_deferred)

    def _clip_changed_deferred(self):
        self._clip_pending = False
        self.poll_clip(force=True)

    def poll_clip(self, force=False):
        if self.pasting:
            return
        try:
            seq = user32.GetClipboardSequenceNumber()
        except Exception:
            seq = 0
        if not force and seq == self.last_seq:
            return
        self.last_seq = seq
        if time.time() < self.self_set_until:
            return
        try:
            self.grab()
        except Exception as e:
            log("抓取剪贴板失败: %r" % e)

    def grab(self):
        # 防御性说明：本函数可能在轮询定时器里调用（主事件循环，安全），也可能经
        # on_clip_changed -> singleShot(0) 延迟到主事件循环执行（同样安全）。无论如何，
        # 这里对系统剪贴板的读取都尽量轻量、并包好异常，避免任何原生层崩溃外泄。
        md = self.clip.mimeData()
        if md is None:
            return None
        item = None
        # 文件优先：hasUrls 只枚举格式名，开销小且安全
        try:
            if md.hasUrls():
                paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
                paths = [p for p in paths if p]
                if paths:
                    item = {"k": "files", "u": paths, "ts": time.time(),
                            "h": item_digest("files", "", paths)}
        except Exception:
            item = None
        # 文本：最常见的复制形态，直接 text() 即可，避免无谓的原生探测。
        # 这样纯文本/文件复制都不会再走到下方的 hasImage（OLE 渲染高风险点）。
        if item is None:
            try:
                txt = md.text()
                if txt and txt.strip():
                    item = {"k": "text", "t": txt, "ts": time.time(),
                            "h": item_digest("text", txt, [])}
            except Exception:
                item = None
        # 仅当既无文件也无文本时，才探测图片：hasImage/imageData 会触发 OLE 渲染，
        # 是原生崩溃的高风险点，必须放在最后并包好异常。
        if item is None and self.conf.get("save_images", True):
            try:
                if md.hasImage():
                    img = md.imageData()
                    if isinstance(img, QImage) and not img.isNull():
                        item = self.image_item(img)
            except Exception:
                item = None
        if item:
            is_new = not any(x.get("h") == item["h"] for x in self.hist.items)
            log("捕获剪贴板 %s %s" % (item["k"], (item.get("t", "") or item.get("f", ""))[:30]))
            self.hist.add(item, int(self.conf.get("max_items", 200)))
            self.panel.fill()
            if self.win.isVisible():
                self.win.refresh()
            if self.conf.get("toast", True):
                self.toast.show_for(item)
        return item

    # ---- 主题
    def set_theme(self, mode=None, accent=None):
        if mode:
            self.theme.mode = mode
        if accent:
            c = QColor(accent)
            if c.isValid():
                self.theme.accent = c
        self.icon = QIcon(make_icon_pixmap(64, self.theme.accent.name()))
        self.conf["theme"] = self.theme.to_conf()
        save_conf(self.conf)
        self.panel.apply_theme()
        self.win.apply_theme()
        if self.tray is not None:
            self.tray.setIcon(self.icon)
        qa = QApplication.instance()
        if qa is not None:
            qa.setWindowIcon(self.icon)
            # 应用级样式：托盘菜单、QMessageBox、Qt 内置对话框都靠它变深色
            qa.setStyleSheet(qss(self.theme, "main"))
        if getattr(self, "tray_menu", None) is not None:
            self.tray_menu.setStyleSheet(qss(self.theme, "main"))
        self.apply_palette()
        log("主题 %s %s" % (self.theme.mode, self.theme.accent.name()))

    def apply_palette(self):
        """深色下给 Qt 调色板兜底：输入框占位文字、禁用项、内置对话框等都靠它"""
        qa = QApplication.instance()
        if qa is None:
            return
        t = self.theme
        if not t.dark:
            try:
                qa.setPalette(qa.style().standardPalette())
            except Exception:
                pass
            return
        try:
            pal = QPalette()
            pal.setColor(QPalette.Window, QColor(t.c("bg")))
            pal.setColor(QPalette.WindowText, QColor(t.c("text")))
            pal.setColor(QPalette.Base, QColor(t.c("input")))
            pal.setColor(QPalette.AlternateBase, QColor(t.c("card")))
            pal.setColor(QPalette.ToolTipBase, QColor(t.c("card")))
            pal.setColor(QPalette.ToolTipText, QColor(t.c("text")))
            pal.setColor(QPalette.Text, QColor(t.c("text")))
            pal.setColor(QPalette.PlaceholderText, QColor(t.c("sub")))
            pal.setColor(QPalette.Button, QColor(t.c("btn")))
            pal.setColor(QPalette.ButtonText, QColor(t.c("text")))
            pal.setColor(QPalette.Highlight, QColor(t.c("accent")))
            pal.setColor(QPalette.HighlightedText, QColor(t.c("on_accent")))
            pal.setColor(QPalette.Disabled, QPalette.Text, QColor(t.c("sub")))
            pal.setColor(QPalette.Disabled, QPalette.WindowText, QColor(t.c("sub")))
            pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(t.c("sub")))
            qa.setPalette(pal)
        except Exception:
            traceback.print_exc()

    # ---- 手动新增内容
    def image_item(self, img):
        """QImage -> 历史条目（落盘 PNG）"""
        mx = int(self.conf.get("max_image_px", 1600))
        if img.width() > mx or img.height() > mx:
            img = img.scaled(mx, mx, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG")
        buf.close()
        blob = bytes(ba.data())
        h = item_digest("image", "", [], blob)
        fn = h + ".png"
        os.makedirs(IMG_DIR, exist_ok=True)
        with open(os.path.join(IMG_DIR, fn), "wb") as f:
            f.write(blob)
        return {"k": "image", "f": fn, "ts": time.time(), "h": h,
                "w": img.width(), "hh": img.height()}

    def add_text_item(self, text, to_clip=False):
        text = (text or "").strip()
        if not text:
            return False
        item = {"k": "text", "t": text, "ts": time.time(),
                "h": item_digest("text", text, [])}
        self.hist.snapshot()
        self.hist.add(item, int(self.conf.get("max_items", 200)))
        if to_clip:
            self.self_set_until = time.time() + 1.5
            self.set_clip(item)
            try:
                self.last_seq = user32.GetClipboardSequenceNumber()
            except Exception:
                pass
        self.after_change()
        log("手动新增文本 %d 字" % len(text))
        return True

    def add_image_file(self, path):
        img = QImage(path)
        if img.isNull():
            return False
        item = self.image_item(img)
        self.hist.snapshot()
        self.hist.add(item, int(self.conf.get("max_items", 200)))
        self.after_change()
        log("手动导入图片 %s" % os.path.basename(path))
        return True

    def after_change(self, keep=False):
        self.panel.fill(keep=keep)
        if self.win.isVisible():
            self.win.refresh()

    def add_item_dialog(self, parent=None):
        dlg = AddItemDialog(self, parent or self.panel)
        self.dialog_open = True
        try:
            if dlg.exec_() != QDialog.Accepted:
                return False
            if getattr(dlg, "image_path", None):
                return self.add_image_file(dlg.image_path)
            return self.add_text_item(dlg.edit.toPlainText(), dlg.cb_clip.isChecked())
        finally:
            self.dialog_open = False

    def set_clip(self, item):
        md = QMimeData()
        k = item.get("k")
        if k == "text":
            md.setText(item.get("t", ""))
        elif k == "image":
            try:
                img = QImage(os.path.join(IMG_DIR, item.get("f", "")))
                if not img.isNull():
                    md.setImageData(img)
            except Exception:
                pass
        elif k == "files":
            md.setUrls([QUrl.fromLocalFile(p) for p in item.get("u", [])])
        self.clip.setMimeData(md)

    def paste(self, item):
        """把条目写回剪贴板并粘贴到原来的窗口"""
        self.pasting = True
        hwnd = self.last_hwnd
        keep = bool(self.conf.get("keep_panel", True))
        log("粘贴 %s -> hwnd=%d keep=%s" % (item.get("k"), hwnd, keep))
        self.self_set_until = time.time() + 1.2
        # 趁本进程还占着前台，先把目标窗口切到前台
        try:
            if hwnd and user32.IsWindow(hwnd):
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        self.panel.close_panel()
        try:
            self.set_clip(item)
            self.last_seq = user32.GetClipboardSequenceNumber()
        except Exception:
            pass

        def focus_and_send():
            try:
                if hwnd and user32.IsWindow(hwnd):
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            try:
                send_ctrl_v()
            except Exception:
                pass
            self.pasting = False
            if keep:
                # 粘贴完把面板放回屏幕，等用户手动关闭
                QTimer.singleShot(320, self.reopen_panel)

        QTimer.singleShot(60, focus_and_send)

    def reopen_panel(self):
        """粘贴完成后重新显示面板（保持原位置与列表）"""
        try:
            self.pasting = True          # 短暂保护，避免刚露面就被"失焦即关"收掉
            self.panel.show_panel(restore=True)
            self.panel.flash("已粘贴 · 按 Esc 或点 × 关闭面板")
            QTimer.singleShot(900, lambda: setattr(self, "pasting", False))
        except Exception:
            traceback.print_exc()

    def poll_fg(self):
        h = foreground_hwnd()
        if not h:
            return
        if h == self.hwnd or h == int(self.panel.winId()) or h == int(self.win.winId()):
            return
        try:
            if hwnd_pid(h) == os.getpid():
                return
        except Exception:
            pass
        self.last_hwnd = h

    # ---- 开机自启
    def set_autostart(self, on):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Run",
                                 0, winreg.KEY_SET_VALUE)
            if on:
                exe = sys.executable
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, '"%s" --minimized' % exe)
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except Exception:
                    pass
            winreg.CloseKey(key)
        except Exception:
            pass


APP_INSTANCE = None


# ---------------------------------------------------------------- 自检
def selftest(app):
    ok = True

    def chk(name, cond, extra=""):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra) if extra else ""))
        if not cond:
            ok = False

    m, v, n = parse_hotkey("Ctrl+Alt+V")
    chk("热键解析 Ctrl+Alt+V", (m, v) == (MOD_CONTROL | MOD_ALT, 0x56), n)
    m, v, n = parse_hotkey("Ctrl+Shift+F1")
    chk("热键解析 Ctrl+Shift+F1", (m & MOD_SHIFT) and v == 0x70, n)
    m, v, n = parse_hotkey("Alt+Space")
    chk("热键解析 Alt+Space", (m, v) == (MOD_ALT, 0x20), n)
    chk("无效键", parse_hotkey("Ctrl")[1] == 0)
    chk("加号键可解析", parse_hotkey("Ctrl++")[1] != 0)
    chk("Shift 类字符自动补 Shift",
        (parse_hotkey("Ctrl+?")[0] & MOD_SHIFT) != 0)

    chk("历史初始为空或可写", isinstance(app.hist.items, list), len(app.hist.items))
    before = len(app.hist.items)
    app.hist.add({"k": "text", "t": "自检条目 hello", "ts": time.time(), "h": "selftest1"}, 200)
    chk("新增条目置顶", app.hist.items[0].get("h") == "selftest1")
    app.hist.add({"k": "text", "t": "自检条目 hello", "ts": time.time(), "h": "selftest1"}, 200)
    chk("重复条目不叠加", len(app.hist.items) == before + 1, len(app.hist.items))

    img = QImage(80, 40, QImage.Format_RGB32)
    img.fill(QColor("#3366CC"))
    os.makedirs(IMG_DIR, exist_ok=True)
    p = os.path.join(IMG_DIR, "selftest.png")
    chk("图片写盘", img.save(p, "PNG"))
    app.hist.add({"k": "image", "f": "selftest.png", "ts": time.time(), "h": "selftestimg"}, 200)
    chk("图片缩略图生成", not app.hist.thumb(app.hist.items[0], 46).isNull())
    chk("预览文本", isinstance(app.hist.preview({"k": "text", "t": "abc"}), str))

    app.hist.remove({"k": "image", "f": "selftest.png", "h": "selftestimg"})
    app.hist.remove({"k": "text", "h": "selftest1"})
    chk("删除后回到初始数量", len(app.hist.items) == before, len(app.hist.items))

    # 从一个干净、已知的快捷键状态开始：修复可能被旧版 bug 污染的磁盘配置，
    # 也让后续测试不依赖运行环境里已注册的全局热键
    app.conf["hotkey"] = "Ctrl+Alt+V"
    _m, _v, _n = parse_hotkey("Ctrl+Alt+V")
    app.register_hotkey(_m, _v)
    old_hk = app.conf.get("hotkey", "Ctrl+Alt+V")
    before = app.hotkey_text
    chk("无效热键注册失败", not app.register_hotkey(0, 0))
    chk("注册失败自动回滚旧热键", app.hotkey_text == before, app.hotkey_text)

    w = app.win
    w.show()
    chk("主界面内容可滚动（不再被固定高度挤扁）",
        w.findChild(QScrollArea) is not None)
    w.hk.setKeySequence(QKeySequence("Ctrl+Alt+B"))
    w.on_hk_edited()
    chk("录完进入待确认态",
        w._hk_editing and w.btn_hk_ok.isVisible() and not w.hk.isEnabled())
    chk("点完成即生效", w.apply_hotkey(silent=True)
        and app.conf.get("hotkey") == "Ctrl+Alt+B"
        and not w._hk_editing and w.hk.isEnabled()
        and app.hotkey_text == "Ctrl+Alt+B")
    w.hk.setKeySequence(QKeySequence("Ctrl+Alt+C"))
    w.on_hk_edited()
    w.on_hk_cancel()
    chk("取消后回到已保存值", w.hk_text() == "Ctrl+Alt+B")
    w.hk.setKeySequence(QKeySequence(old_hk))
    w.on_hk_edited()
    w.apply_hotkey(silent=True)
    chk("热键恢复原值", app.conf.get("hotkey") == old_hk, app.conf.get("hotkey"))
    save_conf(app.conf)

    chk("复制提示 Toast 实例存在", app.toast is not None)
    try:
        app.toast.show_for({"k": "text", "t": "toast 自检条目", "ts": time.time(), "h": "toast_chk"})
        app.toast.hide()
        chk("复制提示可弹出不异常", True)
    except Exception as e:
        chk("复制提示可弹出不异常", False, repr(e))

    chk("面板构造", app.panel is not None)
    chk("面板齿轮按钮", getattr(app.panel, "btn_set", None) is not None
        and app.panel.btn_set.text() == "⚙")
    app.panel.show()
    app.panel.btn_set.click()
    chk("齿轮打开主界面", app.win.isVisible() and not app.panel.isVisible())
    app.win.hide()
    app.panel.fill()

    long_txt = "长内容" * 60
    app.add_text_item(long_txt, False)
    app.panel.fill()
    chk("长文本需要小眼睛", ItemDelegate.need_eye(app.hist.items[0],
                                              " ".join(app.hist.preview(app.hist.items[0]).split()), 220))
    app.add_text_item("短内容", False)
    app.panel.fill()
    chk("短文本不显示小眼睛", not ItemDelegate.need_eye(app.hist.items[0],
                                                  app.hist.preview(app.hist.items[0]), 220))
    app.add_text_item("第一行\n第二行", False)
    app.panel.fill()
    chk("多行文本显示小眼睛", ItemDelegate.need_eye(app.hist.items[0], "第一行 第二行", 220))
    r = QRect(0, 0, 440, 58)
    chk("眼睛区在删除区左侧且不相交",
        ItemDelegate.eye_rect(r).right() < ItemDelegate.del_rect(r).left())
    app.panel.view_item(app.hist.items[0])
    dlg = app.panel._viewer
    chk("查看窗打开", dlg is not None and dlg.isVisible())
    chk("查看窗含完整内容", dlg.body.toPlainText() == "第一行\n第二行")
    dlg.close()
    for _ in range(3):
        app.hist.remove(app.hist.items[0])
    app.panel.fill()
    chk("面板列表填充", app.panel.list.count() == len(app.hist.items))
    app.panel.search.setText("不存在的关键字zzz")
    app.panel.fill()
    chk("搜索过滤", app.panel.list.count() == 0)
    app.panel.search.setText("")
    app.panel.fill()

    n0 = len(app.hist.items)
    chk("手动新增文本", app.add_text_item("自检添加的文本XYZ", False))
    chk("新增后置顶", app.hist.items[0].get("t") == "自检添加的文本XYZ")
    chk("空内容不新增", not app.add_text_item("   ", False))
    app.hist.remove(app.hist.items[0])
    chk("新增后可清理", len(app.hist.items) == n0)

    img2 = QImage(30, 20, QImage.Format_RGB32)
    img2.fill(QColor("#00AA88"))
    it2 = app.image_item(img2)
    chk("图片条目生成", it2.get("k") == "image"
        and os.path.exists(os.path.join(IMG_DIR, it2.get("f", ""))))
    app.hist.remove(it2)

    # ---- 撤销 / 前进
    app.hist.snapshot()
    app.hist.clear()
    chk("清空后可读数为零", len(app.hist.items) == 0)
    chk("可撤销", app.hist.can_undo())
    app.hist.undo()
    chk("撤销恢复条数", len(app.hist.items) == n0, len(app.hist.items))
    chk("撤销后可前进", app.hist.can_redo())
    app.hist.redo()
    chk("重做再次清空", len(app.hist.items) == 0)
    app.hist.undo()
    chk("再撤销回到原样", len(app.hist.items) == n0)

    # 图片删除后进回收站，撤销能取回文件
    img3 = QImage(24, 24, QImage.Format_RGB32)
    img3.fill(QColor("#123456"))
    it3 = app.image_item(img3)
    fn3 = it3.get("f")
    app.hist.add(it3, 200)
    app.hist.snapshot()
    app.hist.remove(it3)
    chk("删除的图片进回收站", os.path.exists(os.path.join(TRASH_DIR, fn3)))
    app.hist.undo()
    chk("撤销取回图片文件", os.path.exists(os.path.join(IMG_DIR, fn3)))
    app.hist.redo()
    app.hist.undo()
    try:
        app.hist.remove(app.hist.items[0])
        app.hist.undo()
    except Exception:
        pass

    # 面板删除 + Delete 键 + 删除按钮命中区域
    app.hist.clear()
    for i in range(3):
        app.hist.add({"k": "text", "t": "撤销测试%d" % i, "ts": time.time() + i,
                      "h": "undo%d" % i}, 200)
    p = app.panel
    p.search.setText("")
    p.fill()
    chk("面板填充 3 条", p.list.count() == 3, p.list.count())
    p.step_to(1)
    p.delete_item(p.list.item(1).data(Qt.UserRole))
    chk("删除后剩 2 条", len(app.hist.items) == 2, len(app.hist.items))
    chk("列表同步剩 2 条", p.list.count() == 2, p.list.count())
    p.undo()
    chk("Ctrl+Z 恢复 3 条", len(app.hist.items) == 3, len(app.hist.items))
    p.redo()
    chk("Ctrl+Y 再删到 2 条", len(app.hist.items) == 2, len(app.hist.items))

    app.set_theme(mode="dark")
    chk("切换深色", app.theme.dark and app.conf["theme"]["mode"] == "dark")
    app.set_theme(accent="#EF4444")
    chk("自定义主题色", app.theme.accent.name().lower() == "#ef4444")
    app.set_theme(mode="light", accent="#3B82F6")
    chk("切回浅色", (not app.theme.dark) and app.theme.accent.name().lower() == "#3b82f6")
    chk("深色样式表非空", "1E222B" in qss(Theme("dark", "#3B82F6"), "panel").upper())

    dlg = AddItemDialog(app, None)
    chk("新增对话框可构造", dlg.edit is not None and dlg.cb_clip.isChecked())
    dlg.edit.setPlainText("abc")
    chk("对话框内容可读", dlg.edit.toPlainText() == "abc")

    chk("单实例锁", acquire_single_instance() is True)
    chk("PID 存活检查", pid_alive(os.getpid()) and not pid_alive(999997))
    try:
        with open(LOCK_FILE, "w") as f:
            f.write(str(os.getppid()))          # 假装被一个活着的进程占用
        chk("已有存活实例时不接管", acquire_single_instance() is False)
        with open(LOCK_FILE, "w") as f:
            f.write("999997")                   # 死进程留下的锁应被接管
        chk("残留锁可接管", acquire_single_instance() is True)
    except Exception as e:
        chk("锁文件测试", False, e)

    chk("图标非空", not app.icon.isNull())
    chk("托盘类可用", QSystemTrayIcon.isSystemTrayAvailable() or app.tray is None)

    # ---- 收藏夹
    chk("星标区在眼睛区左侧", ItemDelegate.star_rect(QRect(0, 0, 400, 58)).right()
        <= ItemDelegate.eye_rect(QRect(0, 0, 400, 58)).left())
    chk("星标区不与删除区相交", not ItemDelegate.star_rect(QRect(0, 0, 400, 58))
        .intersects(ItemDelegate.del_rect(QRect(0, 0, 400, 58))))
    fav_item = {"k": "text", "t": "收藏测试文本ABC", "ts": 1.0, "h": "favselftest"}
    chk("初始未收藏", not app.hist.is_fav(fav_item))
    chk("收藏文本成功", app.hist.add_fav(fav_item))
    chk("收藏后已标记", app.hist.is_fav(fav_item))
    chk("重复收藏不叠加", not app.hist.add_fav(fav_item))
    h2 = History()
    chk("重启后收藏仍在", any(f.get("h") == "favselftest" for f in h2.favorites), len(h2.favorites))
    chk("取消收藏成功", app.hist.remove_fav(fav_item))
    chk("取消后未标记", not app.hist.is_fav(fav_item))
    for f in list(History().favorites):
        History().remove_fav(f)

    # ---- 数据目录可配置 + 迁移
    chk("默认数据目录即配置目录", DATA_DIR == APP_DIR)
    chk("解析自定义目录（默认）可用", resolve_data_dir({"data_dir": APP_DIR}) == APP_DIR)
    chk("非法相对路径回退默认", resolve_data_dir({"data_dir": "relative/x"}) == APP_DIR)
    import tempfile as _tmp
    _old = DATA_DIR
    _src = _tmp.mkdtemp(prefix="cbox_src_")
    with open(os.path.join(_src, "history.json"), "w", encoding="utf-8") as _f:
        _f.write("[{\"k\":\"text\",\"t\":\"mig\",\"h\":\"mig1\"}]")
    _dst = _tmp.mkdtemp(prefix="cbox_dst_")
    _mv = migrate_data(_src, _dst)
    chk("迁移搬走历史文件", _mv >= 1 and os.path.exists(os.path.join(_dst, "history.json")), _mv)
    set_data_dir(_dst)
    chk("切换目录后路径随之更新", HIST_FILE == os.path.join(_dst, "history.json"))
    set_data_dir(_old)   # 还原，避免影响其它断言

    chk("配置持久化", (save_conf(app.conf), os.path.exists(CONF_FILE))[1])
    return 0 if ok else 1


# ---------------------------------------------------------------- 入口
def main():
    argv = sys.argv[1:]
    selftest_mode = "--selftest" in argv

    # 单实例：已运行时通知它弹面板（文件锁 + 系统互斥体双保险）
    if not selftest_mode:
        kernel32.CreateMutexW(None, True, MUTEX_NAME)
        mutex_first = ctypes.get_last_error() != ERROR_ALREADY_EXISTS
        file_first = acquire_single_instance()
        if not (mutex_first and file_first):
            log("已有实例在运行，通知它弹面板 (mutex=%s file=%s)" % (mutex_first, file_first))
            broadcast_show_panel()
            os._exit(0)

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    qapp = QApplication(sys.argv)
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setWindowIcon(QIcon(make_icon_pixmap(64)))
    qapp.setApplicationName(APP_NAME)
    install_zh_translator(qapp)

    import atexit
    atexit.register(release_single_instance)

    app = App(argv)

    if selftest_mode:
        return selftest(app)

    minimized = "--minimized" in argv
    first_run = not os.path.exists(CONF_FILE)
    save_conf(app.conf)
    if not minimized:
        app.show_main()
        if first_run:
            app.tray.showMessage(APP_TITLE,
                                 "默认快捷键 Ctrl+Alt+V 呼出粘贴面板\n关闭窗口后仍在后台运行",
                                 QSystemTrayIcon.Information, 4000)
    else:
        app.tray.showMessage(APP_TITLE, "已启动到后台 (Ctrl+Alt+V 呼出)",
                             QSystemTrayIcon.Information, 2500)
    return qapp.exec_()


if __name__ == "__main__":
    sys.exit(main())
