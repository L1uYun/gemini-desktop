#!/usr/bin/python3
"""macOS Accessibility (AXUIElement) and diagnostic-log driver for Gemini.app.

Derived from xsj0413abc-ui/t3-gemini-bridge (MIT License), decoupled from T3 Code
for standalone CLI and general agent usage.
Python 3.9+ standard library only (zero external pip dependencies).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable


NEW_CHAT_TITLES = frozenset({"新对话", "New chat", "New Chat", ""})
SENTINEL_PREFIXES = ("[[GEMINI_CLI_", "[[T3_BRIDGE_")
SIDEBAR_STATIC_LABELS = frozenset({
    "库", "图片", "已排定", "学生", "更多", "笔记本", "项目", "排程", "技能",
    "Library", "Images", "Scheduled", "Students", "More", "Notebooks",
    "Projects", "Schedules", "Skills",
})
CHROME_TEXTS = frozenset({
    "Gemini 是 AI，可能会出错。",
    "Gemini is AI and can make mistakes.",
    "问问 Gemini",
    "分配任务",
    "描述任务",
    "Ask Gemini",
    "Assign a task",
    "Describe a task",
    "Message Gemini",
    "附加",
    "共享屏幕",
    "使用麦克风",
    "Speak to Window",
    "对话",
    "任务",
    "Chat",
    "Task",
    "Folders",
    "文件夹",
    "拷贝",
    "Copy",
    "Copy response",
    "提交",
    "Submit",
    "Send",
    "停止回答",
    "停止",
    "Stop",
    "Stop response",
    "What’s next?",
    "What's next?",
    "接下来做什么？",
    "Tag me in! What’s next?",
    "Tag me in! What's next?",
    "Gemini",
})


_GENERATING_STATUS_TEXTS = frozenset(
    {
        "generating your response",
        "generating your response…",
        "generating your response...",
        "正在生成回答",
        "正在生成回答…",
        "正在生成回答...",
    }
)


def is_generating_status(text: str) -> bool:
    """True only when the node itself is the generation status banner.

    Substring matching pinned any short historical node that merely mentions the phrase
    (an audit reply does that) and kept busy=True until the timeout, even with the DONE
    sentinel on screen. The stop button remains the primary busy signal; this exact-text
    check only covers the banner itself.
    """
    return (text or "").strip().lower() in _GENERATING_STATUS_TEXTS


def is_chrome_text(text: str, *, allow_greeting: bool = True) -> bool:
    """True for UI chrome or the empty-chat greeting, which must never enter the transcript.

    The greeting is matched by its full signature on purpose: filtering every line that
    starts with "Hi " silently dropped legitimate reply paragraphs such as "Hi Alice,".
    Callers pass allow_greeting=False once the conversation holds real content: a reply
    that merely quotes the greeting (an audit report about this filter, for instance) is
    content, and dropping it loses the DONE sentinel with it.
    """
    if not text or text in CHROME_TEXTS:
        return True
    if not allow_greeting or len(text) > 120 or "\n" in text:
        return False
    lowered = text.lower()
    return (
        text.endswith("，想聊点什么？")
        or "what’s on your mind?" in lowered
        or "what's on your mind?" in lowered
    )

CONFIRMATION_CARD_IDS = (
    "ActionCardRemyConfirmationCard",
    "ActionCardRemyElicitationCard",
    "AgentWaitingForInputRow",
    "InlineConfirmationSlotView",
    "tab_stop_Continue",
)

CLARIFYING_CARD_MARKERS = (
    "Clarifying questions",
    "澄清问题",
)

DIAGNOSTIC_START_MARKERS = (
    "addStreamingConversation",
    "agentModeTask: started",
    "agentModeTask: planReceived",
    "finishSending",
)
DIAGNOSTIC_ACTIVITY_MARKERS = (
    "addStreamingConversation",
    "agentModeTask: started",
    "agentModeTask: planReceived",
    "finishSending",
    "Executing function call",
)
DIAGNOSTIC_DONE_MARKERS = (
    "removeStreamingConversation()",
    "agentModeTask: succeeded",
    "agentModeTask: ended",
)

_BADGE_MAP = {
    "进行中": "in_progress",
    "In progress": "in_progress",
    "需要注意": "needs_attention",
    "Needs attention": "needs_attention",
    "准备就绪": "ready",
    "Ready": "ready",
}
_BADGE_ALT = "|".join(re.escape(k) for k in sorted(_BADGE_MAP, key=len, reverse=True))
_QUOTED_BADGE_ZH_RE = re.compile(r"^“(.+)”，(" + _BADGE_ALT + r")$", re.DOTALL)
_QUOTED_BADGE_EN_RE = re.compile(r'^"(.+)",\s*(' + _BADGE_ALT + r")$", re.DOTALL)
_PLAIN_BADGE_RE = re.compile(r"^(.+?)[，,]\s*(" + _BADGE_ALT + r")$", re.DOTALL)


def parse_model_label(raw: str) -> str | None:
    """Extract the model name from the selector description, e.g. 'Neon，选择模型' -> 'Neon'."""
    text = (raw or "").strip()
    if not text:
        return None
    for sep in ("，", ",", ":", "："):
        if sep in text:
            text = text.split(sep, 1)[0].strip()
            break
    return text or None


def normalize_window_title(raw: str) -> str:
    """Strip Gemini desktop window prefix and whitespace."""
    text = (raw or "").strip()
    if text == "Gemini":
        return ""
    for prefix in ("Gemini - ", "Gemini — ", "Gemini – ", "Gemini: "):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def normalize_title_text(title: str) -> str:
    """Collapse whitespace and strip the quotes Gemini wraps around multi-line auto titles."""
    collapsed = re.sub(r"\s+", " ", title or "").strip()
    return collapsed.strip("\"'`“”‘’「」『』").strip()


def titles_equal(a: str, b: str) -> bool:
    """Normalized title equality; an empty title never matches anything."""
    na = normalize_title_text(a)
    return bool(na) and na == normalize_title_text(b)


def title_starts_with(title: str, prefix: str) -> bool:
    """Normalized prefix test for sidebar labels Gemini truncated with an ellipsis."""
    np = normalize_title_text(prefix)
    return bool(np) and normalize_title_text(title).startswith(np)


def titles_ellipsis_match(a: str, b: str) -> bool:
    """True when either title is the other's ellipsized prefix, in either direction."""
    na, nb = normalize_title_text(a), normalize_title_text(b)
    for src, other in ((na, nb), (nb, na)):
        if src.endswith(("…", "...")):
            stem = src.rstrip("….").strip()
            if len(stem) >= 10 and other.startswith(stem):
                return True
    return False


# Search result labels append a relative time after the title ("…、40秒钟", "…、昨天").
# Only strip shapes that really look like a time, so a title containing "、" survives.
_SEARCH_TIME_SUFFIX_RE = re.compile(
    r"[、,，]\s*(?:"
    r"刚刚|今天|昨天|前天|上周|上个月|"
    r"Today|Yesterday|Last week|"
    r"\d+\s*(?:秒|秒钟|分钟|小时|天|周|个月|年)(?:前|钟)?|"
    r"\d+\s*(?:m|min|h|hr|d|w|mo|y)|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}|"
    r"\d{4}年\d{1,2}月\d{1,2}日|"
    r"\d{1,2}月\d{1,2}日"
    r")\s*$"
)


# Items in the Chats menu that are actions, not conversations.
MENU_ACTION_ITEMS = frozenset(
    {
        "近期对话",
        "查看所有对话",
        "搜索",
        "新对话",
        "recent chats",
        "view all chats",
        "search",
        "new chat",
    }
)


def parse_sidebar_row_label(raw: str) -> dict[str, Any]:
    """Parse Gemini sidebar row accessibility label (zh_CN + en) into structured fields."""
    text = (raw or "").strip()
    pinned = False
    badge = None

    for suffix in ("，已固定", ", Pinned"):
        if text.endswith(suffix):
            pinned = True
            text = text[: -len(suffix)].rstrip()
            break

    m = _QUOTED_BADGE_ZH_RE.match(text)
    if m:
        title = m.group(1).strip()
        badge = _BADGE_MAP[m.group(2)]
    else:
        m = _QUOTED_BADGE_EN_RE.match(text)
        if m:
            title = m.group(1).strip()
            badge = _BADGE_MAP[m.group(2)]
        else:
            m = _PLAIN_BADGE_RE.match(text)
            if m:
                title = m.group(1).strip()
                badge = _BADGE_MAP[m.group(2)]
            else:
                title = text

    if not pinned:
        for suffix in ("，已固定", ", Pinned"):
            if title.endswith(suffix):
                pinned = True
                title = title[: -len(suffix)].rstrip()
                break

    for suffix in (", On this Mac", "，在此 Mac 上"):
        if title.endswith(suffix):
            title = title[: -len(suffix)].rstrip()
            break

    return {
        "raw": raw,
        "title": title,
        "pinned": pinned,
        "badge": badge,
    }



_NS_CACHE: dict[str, Any] = {}


def _ns_objc() -> dict[str, Any]:
    if not _NS_CACHE:
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "libobjc.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        _NS_CACHE["send_ptr"] = ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
        )(("objc_msgSend", objc))
        _NS_CACHE["send_int"] = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
        )(("objc_msgSend", objc))
        _NS_CACHE["send_bool3"] = ctypes.CFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool
        )
        # activateWithOptions: takes NSUInteger; a c_bool argument would coerce 3 to 1 and
        # silently drop NSApplicationActivateIgnoringOtherApps.
        _NS_CACHE["send_bool_ulong"] = ctypes.CFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong
        )(("objc_msgSend", objc))
        _NS_CACHE["send_ptr_int"] = ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int
        )(("objc_msgSend", objc))
        _NS_CACHE["ws"] = _NS_CACHE["send_ptr"](
            objc.objc_getClass(b"NSWorkspace"), objc.sel_registerName(b"sharedWorkspace")
        )
        # runningApplicationWithProcessIdentifier: is a *class* method on NSRunningApplication,
        # not an NSWorkspace instance method; sending it to the workspace raises NSInvalidArgumentException.
        _NS_CACHE["cls_running"] = objc.objc_getClass(b"NSRunningApplication")
        _NS_CACHE["sel_front"] = objc.sel_registerName(b"frontmostApplication")
        _NS_CACHE["sel_pid"] = objc.sel_registerName(b"processIdentifier")
        _NS_CACHE["sel_by_pid"] = objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
        _NS_CACHE["sel_activate"] = objc.sel_registerName(b"activateWithOptions:")
        _NS_CACHE["sel_bundle_id"] = objc.sel_registerName(b"bundleIdentifier")
    return _NS_CACHE


def front_pid() -> int | None:
    """Frontmost application PID via NSWorkspace, in-process (lsappinfo subprocesses lie under load)."""
    try:
        c = _ns_objc()
        app = c["send_ptr"](c["ws"], c["sel_front"])
        return int(c["send_int"](app, c["sel_pid"])) if app else None
    except Exception:
        return None


class _ProcessSerialNumber(ctypes.Structure):
    _fields_ = [("high", ctypes.c_uint32), ("low", ctypes.c_uint32)]


def _force_front_pid(pid: int) -> bool:
    """SkyLight front-process call for when cooperative activation refuses.

    macOS 14+ ignores NSRunningApplication.activateWithOptions: from a background process
    while the user is actively using another app; this private call is the only way to
    honour a focus hand-back that the CLI has already promised.
    """
    try:
        _, ax, _ = _load_frameworks()
        if not hasattr(ax, "GetProcessForPID"):
            return False
        ax.GetProcessForPID.argtypes = [ctypes.c_int32, ctypes.POINTER(_ProcessSerialNumber)]
        ax.GetProcessForPID.restype = ctypes.c_int32
        psn = _ProcessSerialNumber()
        if int(ax.GetProcessForPID(int(pid), ctypes.byref(psn))) != 0:
            return False
        sky = ctypes.cdll.LoadLibrary(
            "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
        )
        fn = sky._SLPSSetFrontProcessWithOptions
        fn.argtypes = [ctypes.POINTER(_ProcessSerialNumber), ctypes.c_uint32, ctypes.c_uint32]
        fn.restype = ctypes.c_int32
        return int(fn(ctypes.byref(psn), 0, 0x100)) == 0  # kSLPSUserGenerated
    except Exception:
        return False


def _bundle_id_for_pid(pid: int) -> str | None:
    """Bundle identifier of a running app, read in-process."""
    try:
        c = _ns_objc()
        app = c["send_ptr_int"](c["cls_running"], c["sel_by_pid"], int(pid))
        if not app:
            return None
        raw = c["send_ptr"](app, c["sel_bundle_id"])
        if not raw:
            return None
        cf, _, _ = _load_frameworks()
        length = int(cf.CFStringGetLength(raw))
        size = int(cf.CFStringGetMaximumSizeForEncoding(length, 0x08000100)) + 1
        buf = ctypes.create_string_buffer(size)
        if not cf.CFStringGetCString(raw, buf, size, 0x08000100):
            return None
        return buf.value.decode("utf-8", "replace")
    except Exception:
        return None


def activate_pid(pid: int, settle_s: float = 0.25) -> bool:
    """Bring one application forward and verify it actually became frontmost.

    macOS 14+ cooperative activation ignores NSRunningApplication.activateWithOptions:
    from a background process while the user works elsewhere, and SkyLight's private
    call is ignored in the same situations. LaunchServices (`open -b`) is honoured, so
    it is the last resort; it costs one short-lived system process.
    """
    pid = int(pid)

    def _wait_front(seconds: float) -> bool:
        deadline = time.monotonic() + max(0.02, seconds)
        while time.monotonic() < deadline:
            if front_pid() == pid:
                return True
            time.sleep(0.01)
        return False

    # Cooperative activation is probabilistic: a request right after another app switch is
    # often dropped even when an identical request a second later succeeds. Try the three
    # mechanisms in turn for a short while instead of betting on the first one.
    bundle_id = _bundle_id_for_pid(pid)
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        try:
            c = _ns_objc()
            app = c["send_ptr_int"](c["cls_running"], c["sel_by_pid"], pid)
            if app:
                c["send_bool_ulong"](app, c["sel_activate"], 3)
        except Exception:
            pass
        if _wait_front(settle_s):
            return True

        if _force_front_pid(pid) and _wait_front(settle_s):
            return True

        if bundle_id:
            try:
                subprocess.run(
                    ["/usr/bin/open", "-b", bundle_id],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if _wait_front(max(settle_s, 0.3)):
                return True
    return False


def restore_front_after_show(shown_pid: int, front_before: int | None, timeout_s: float = 1.0) -> bool:
    """After a command that may raise an app, put the previous front app back immediately."""
    if not front_before or front_before == shown_pid:
        return False
    deadline = time.monotonic() + max(0.1, timeout_s)
    while time.monotonic() < deadline:
        if front_pid() == shown_pid:
            return activate_pid(front_before)
        time.sleep(0.01)
    return False


_FRAMEWORKS: tuple[Any, Any, Any] | None = None


def _load_frameworks() -> tuple[Any, Any, Any]:
    global _FRAMEWORKS
    if _FRAMEWORKS is not None:
        return _FRAMEWORKS
    cf_path = ctypes.util.find_library("CoreFoundation") or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    ax_path = ctypes.util.find_library("ApplicationServices") or "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    cg_path = ctypes.util.find_library("CoreGraphics") or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    cf = ctypes.cdll.LoadLibrary(cf_path)
    ax = ctypes.cdll.LoadLibrary(ax_path)
    try:
        cg = ctypes.cdll.LoadLibrary(cg_path)
    except OSError:
        cg = None

    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
    cf.CFStringGetLength.restype = ctypes.c_long
    cf.CFStringGetMaximumSizeForEncoding.argtypes = [ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetMaximumSizeForEncoding.restype = ctypes.c_long
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
    cf.CFGetTypeID.restype = ctypes.c_ulong
    cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFEqual.restype = ctypes.c_bool
    cf.CFStringGetTypeID.restype = ctypes.c_ulong
    cf.CFArrayGetTypeID.restype = ctypes.c_ulong
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
    cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong
    cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFDictionaryGetValue.restype = ctypes.c_void_p
    cf.CFNumberGetTypeID.restype = ctypes.c_ulong
    cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    cf.CFNumberGetValue.restype = ctypes.c_bool
    cf.CFRetain.argtypes = [ctypes.c_void_p]
    cf.CFRetain.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]

    ax.AXIsProcessTrusted.restype = ctypes.c_bool
    ax.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
    ax.AXUIElementCreateApplication.restype = ctypes.c_void_p
    ax.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]
    ax.AXUIElementSetMessagingTimeout.restype = ctypes.c_int32
    ax.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
    ax.AXUIElementSetAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    ax.AXUIElementSetAttributeValue.restype = ctypes.c_int32
    ax.AXUIElementCopyActionNames.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    ax.AXUIElementCopyActionNames.restype = ctypes.c_int32
    ax.AXUIElementPerformAction.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    ax.AXUIElementPerformAction.restype = ctypes.c_int32

    if cg is not None and hasattr(cg, "CGSessionCopyCurrentDictionary"):
        cg.CGSessionCopyCurrentDictionary.argtypes = []
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p

    _FRAMEWORKS = (cf, ax, cg)
    return _FRAMEWORKS


def is_ax_trusted() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        _, ax, _ = _load_frameworks()
        return bool(ax.AXIsProcessTrusted())
    except Exception:
        return False


def is_screen_locked() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        cf, _, cg = _load_frameworks()
        if cg is None or not hasattr(cg, "CGSessionCopyCurrentDictionary"):
            return False
        d = cg.CGSessionCopyCurrentDictionary()
        if not d:
            return False
        try:
            k = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
            if not k:
                return False
            try:
                val = cf.CFDictionaryGetValue(d, k)
                if not val:
                    return False
                tid = cf.CFGetTypeID(val)
                if tid == cf.CFBooleanGetTypeID():
                    return bool(cf.CFBooleanGetValue(val))
                if tid == cf.CFNumberGetTypeID():
                    num = ctypes.c_int(0)
                    if cf.CFNumberGetValue(val, 9, ctypes.byref(num)):  # kCFNumberIntType = 9
                        return num.value != 0
                return False
            finally:
                cf.CFRelease(k)
        finally:
            cf.CFRelease(d)
    except Exception:
        return False


def find_gemini_pid() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        p = subprocess.run(["/usr/bin/pgrep", "-x", "Gemini"], capture_output=True, text=True, timeout=3)
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                s = line.strip()
                if s.isdigit() and int(s) > 0:
                    return int(s)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def pick_main_window_index(candidates: list[dict[str, Any]]) -> int | None:
    """Pick the real Gemini Omnichat window index, ignoring search popups (title=='') and dialogs."""
    best_p2: int | None = None
    best_p3: int | None = None
    best_p4: int | None = None
    for idx, c in enumerate(candidates):
        if c.get("role") != "AXWindow" or c.get("is_minichat"):
            continue
        sub = str(c.get("subrole") or "")
        title = str(c.get("title") or "").strip()
        if sub == "AXStandardWindow" and title.startswith("Gemini"):
            return idx
        if sub == "AXStandardWindow" and title:
            if best_p2 is None:
                best_p2 = idx
        elif sub != "AXDialog" and title:
            if best_p3 is None:
                best_p3 = idx
        elif sub == "AXStandardWindow" and best_p4 is None:
            best_p4 = idx
    return best_p2 if best_p2 is not None else (best_p3 if best_p3 is not None else best_p4)


class MacOSAXBridge:
    """Thread-safe CoreFoundation/ApplicationServices AX wrapper for Gemini.app."""

    _K_CF_STRING_UTF8 = 0x08000100
    _MAX_NODES = 4000
    _MAX_DEPTH = 24
    _singleton: "MacOSAXBridge | None" = None

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("macos_only")
        self.cf, self.ax, self.cg = _load_frameworks()
        self._attrs = {
            name: self._cfstr(name)
            for name in (
                "AXWindows",
                "AXChildren",
                "AXRows",
                "AXRole",
                "AXSubrole",
                "AXIdentifier",
                "AXDescription",
                "AXTitle",
                "AXValue",
                "AXFocused",
                "AXEnabled",
                "AXSelected",
                "AXFrontmost",
                "AXHidden",
                "AXMenuBar",
                "AXSheets",
                "AXPress",
                "AXCancel",
                "AXShowMenu",
            )
        }
        self._k_true = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanTrue").value
        self._k_false = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanFalse").value

    @classmethod
    def get_instance(cls) -> "MacOSAXBridge | None":
        if sys.platform != "darwin":
            return None
        if cls._singleton is None:
            try:
                cls._singleton = cls()
            except Exception:
                return None
        return cls._singleton

    def _cfstr(self, text: str) -> int:
        ref = self.cf.CFStringCreateWithCString(None, text.encode("utf-8"), self._K_CF_STRING_UTF8)
        if not ref:
            raise RuntimeError("CFStringCreateWithCString_failed")
        return int(ref)

    def _attr(self, name: str) -> int:
        if name in self._attrs:
            return self._attrs[name]
        ref = self._cfstr(name)
        self._attrs[name] = ref
        return ref

    def _copy_attr(self, el: int, name: str) -> int | None:
        out = ctypes.c_void_p()
        err = int(self.ax.AXUIElementCopyAttributeValue(el, self._attr(name), ctypes.byref(out)))
        if err != 0 or not out.value:
            return None
        return int(out.value)

    def _get_str(self, el: int, name: str) -> str:
        ref = self._copy_attr(el, name)
        if not ref:
            return ""
        try:
            if self.cf.CFGetTypeID(ref) != self.cf.CFStringGetTypeID():
                return ""
            length = int(self.cf.CFStringGetLength(ref))
            cap = max(64, int(self.cf.CFStringGetMaximumSizeForEncoding(length, self._K_CF_STRING_UTF8)) + 1)
            buf = ctypes.create_string_buffer(cap)
            if self.cf.CFStringGetCString(ref, buf, cap, self._K_CF_STRING_UTF8):
                return buf.value.decode("utf-8", errors="replace")
            return ""
        finally:
            self.cf.CFRelease(ref)

    def _get_bool(self, el: int, name: str, default: bool = False) -> bool:
        ref = self._copy_attr(el, name)
        if not ref:
            return default
        try:
            if self.cf.CFGetTypeID(ref) == self.cf.CFBooleanGetTypeID():
                return bool(self.cf.CFBooleanGetValue(ref))
            return default
        finally:
            self.cf.CFRelease(ref)

    def _get_actions(self, el: int) -> list[str]:
        out = ctypes.c_void_p()
        err = int(self.ax.AXUIElementCopyActionNames(el, ctypes.byref(out)))
        if err != 0 or not out.value:
            return []
        actions: list[str] = []
        try:
            if self.cf.CFGetTypeID(out.value) == self.cf.CFArrayGetTypeID():
                n = int(self.cf.CFArrayGetCount(out.value))
                str_tid = self.cf.CFStringGetTypeID()
                for i in range(n):
                    item = int(self.cf.CFArrayGetValueAtIndex(out.value, i))
                    if self.cf.CFGetTypeID(item) == str_tid:
                        length = int(self.cf.CFStringGetLength(item))
                        cap = max(64, int(self.cf.CFStringGetMaximumSizeForEncoding(length, self._K_CF_STRING_UTF8)) + 1)
                        buf = ctypes.create_string_buffer(cap)
                        if self.cf.CFStringGetCString(item, buf, cap, self._K_CF_STRING_UTF8):
                            actions.append(buf.value.decode("utf-8", errors="replace"))
        finally:
            self.cf.CFRelease(out.value)
        return actions

    def perform_action(self, el: int, action: str = "AXPress") -> int:
        return int(self.ax.AXUIElementPerformAction(el, self._attr(action)))

    def _app_el(self, pid: int, timeout_s: float = 1.5) -> int:
        app_el = int(self.ax.AXUIElementCreateApplication(int(pid)))
        self.ax.AXUIElementSetMessagingTimeout(app_el, float(timeout_s))
        return app_el

    def _is_minichat_window(self, win_el: int) -> bool:
        sub = self._get_str(win_el, "AXSubrole")
        ident = self._get_str(win_el, "AXIdentifier").lower()
        title = self._get_str(win_el, "AXTitle").lower()
        if sub == "AXSystemDialog":
            return True
        if "minichat" in ident or "mini chat" in title or "迷你对话" in title:
            return True
        return False

    def _find_main_window(self, app_el: int) -> int | None:
        wins_ref = self._copy_attr(app_el, "AXWindows")
        if not wins_ref:
            return None
        try:
            if self.cf.CFGetTypeID(wins_ref) != self.cf.CFArrayGetTypeID():
                return None
            count = int(self.cf.CFArrayGetCount(wins_ref))
            win_handles: list[int] = []
            candidates: list[dict[str, Any]] = []
            for i in range(count):
                w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                win_handles.append(w)
                candidates.append({
                    "role": self._get_str(w, "AXRole"),
                    "subrole": self._get_str(w, "AXSubrole"),
                    "title": self._get_str(w, "AXTitle"),
                    "is_minichat": self._is_minichat_window(w),
                })
            chosen_idx = pick_main_window_index(candidates)
            if chosen_idx is not None:
                w = win_handles[chosen_idx]
                self.cf.CFRetain(w)
                return w
            return None
        finally:
            self.cf.CFRelease(wins_ref)

    def close_search_popup(self, pid: int) -> bool:
        """Close Gemini's untitled floating search window if open."""
        app_el = self._app_el(pid)
        closed = False
        try:
            wins_ref = self._copy_attr(app_el, "AXWindows")
            if not wins_ref:
                return False
            try:
                if self.cf.CFGetTypeID(wins_ref) != self.cf.CFArrayGetTypeID():
                    return False
                for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                    w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                    if self._get_str(w, "AXSubrole") == "AXStandardWindow" and not self._get_str(w, "AXTitle").strip():
                        btn = self._find_element(
                            w,
                            lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "gemini_search_close_button",
                            skip_outline=False,
                            max_depth=10,
                        )
                        if btn is not None:
                            try:
                                self.perform_action(btn, "AXPress")
                                closed = True
                            finally:
                                self.cf.CFRelease(btn)
            finally:
                self.cf.CFRelease(wins_ref)
        finally:
            self.cf.CFRelease(app_el)
        return closed

    def _walk(
        self,
        root_el: int,
        visitor: Callable[[int, str], bool],
        *,
        skip_outline: bool = True,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        prune_roles: tuple[str, ...] = (),
    ) -> bool:
        """Walk the AX tree depth-first.

        A False return from visitor means "keep descending", not "skip this subtree";
        callers that need to exclude a subtree pass its role in prune_roles.

        Returns True when the node budget ran out before the whole tree was visited. Long
        conversations can exhaust it in the history region before reaching the newest reply,
        so callers that must see the tail have to retry with a larger budget instead of
        silently treating a truncated walk as the whole window.
        """
        visited = 0
        truncated = False
        depth_limit = self._MAX_DEPTH if max_depth is None else max_depth
        node_limit = self._MAX_NODES if max_nodes is None else max_nodes
        arr_tid = self.cf.CFArrayGetTypeID()

        def _rec(el: int, depth: int) -> bool:
            nonlocal visited, truncated
            if depth > depth_limit:
                return False
            if visited >= node_limit:
                truncated = True
                return False
            visited += 1
            role = self._get_str(el, "AXRole")
            if skip_outline and role == "AXOutline":
                return False
            if role in prune_roles:
                return False
            if visitor(el, role):
                return True
            ch_ref = self._copy_attr(el, "AXChildren")
            if ch_ref:
                try:
                    if self.cf.CFGetTypeID(ch_ref) == arr_tid:
                        n = int(self.cf.CFArrayGetCount(ch_ref))
                        # Long conversations put the newest reply last, so a fixed
                        # per-level cap silently hides it; bound the walk by the
                        # remaining global node budget instead.
                        for idx in range(n):
                            if visited >= node_limit:
                                truncated = True
                                break
                            child = int(self.cf.CFArrayGetValueAtIndex(ch_ref, idx))
                            if _rec(child, depth + 1):
                                return True
                finally:
                    self.cf.CFRelease(ch_ref)
            return False

        _rec(root_el, 0)
        return truncated

    def _find_element(
        self,
        root_el: int,
        predicate: Callable[[int, str], bool],
        *,
        skip_outline: bool = True,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> int | None:
        found: int | None = None

        def _visit(el: int, role: str) -> bool:
            nonlocal found
            if predicate(el, role):
                self.cf.CFRetain(el)
                found = el
                return True
            return False

        self._walk(root_el, _visit, skip_outline=skip_outline, max_depth=max_depth, max_nodes=max_nodes)
        return found

    def _collect_texts(self, root_el: int, max_depth: int = 3) -> list[str]:
        texts: list[str] = []

        def _visit(el: int, _role: str) -> bool:
            for attr in ("AXValue", "AXTitle", "AXDescription"):
                val = self._get_str(el, attr).strip()
                if val and val not in texts:
                    texts.append(val)
            return False

        self._walk(root_el, _visit, skip_outline=False, max_depth=max_depth, max_nodes=40)
        return texts

    def _has_descendant_role(self, root_el: int, role_name: str, max_depth: int = 3) -> bool:
        hit = False

        def _visit(el: int, role: str) -> bool:
            nonlocal hit
            if el != root_el and role == role_name:
                hit = True
                return True
            return False

        self._walk(root_el, _visit, skip_outline=False, max_depth=max_depth, max_nodes=40)
        return hit

    def is_hidden(self, pid: int) -> bool:
        app_el = self._app_el(pid)
        try:
            return self._get_bool(app_el, "AXHidden", False)
        finally:
            self.cf.CFRelease(app_el)

    def set_hidden(self, pid: int, hidden: bool) -> bool:
        app_el = self._app_el(pid)
        try:
            flag = self._k_true if hidden else self._k_false
            return int(self.ax.AXUIElementSetAttributeValue(app_el, self._attr("AXHidden"), flag)) == 0
        finally:
            self.cf.CFRelease(app_el)

    def has_usable_main_window(self, pid: int) -> bool:
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if win is not None:
                self.cf.CFRelease(win)
                return True
            return False
        finally:
            self.cf.CFRelease(app_el)

    def _assert_safe_to_show_window(self, pid: int) -> tuple[bool, str]:
        """Read-only preflight: is it safe to run a command that may restore Gemini's window?

        Pressing File -> New Chat (the only path in Task mode, which has no sidebar button)
        makes Gemini switch to FullViewState. When the app is hidden or has no real
        conversation window, that restores the window and activates the app - a visible
        flash the user sees before focus_guard puts things back. Never trade focus for success.
        """
        if self.is_hidden(pid):
            return False, "app_hidden"
        app_el = self._app_el(pid)
        try:
            wins_ref = self._copy_attr(app_el, "AXWindows")
            if not wins_ref:
                return False, "app_not_full_view"
            try:
                if self.cf.CFGetTypeID(wins_ref) != self.cf.CFArrayGetTypeID():
                    return False, "app_not_full_view"
                for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                    w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                    if self._get_str(w, "AXSubrole") != "AXStandardWindow":
                        continue
                    if not self._get_str(w, "AXTitle").strip():
                        continue
                    if self._is_minichat_window(w):
                        continue
                    return True, "ok"
                return False, "app_not_full_view"
            finally:
                self.cf.CFRelease(wins_ref)
        finally:
            self.cf.CFRelease(app_el)

    def get_window_title(self, pid: int) -> str | None:
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return None
            try:
                return normalize_window_title(self._get_str(win, "AXTitle"))
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def ensure_main_window_silent(
        self,
        pid: int,
        keep_hidden: bool | None = None,
        wait_s: float = 2.5,
    ) -> tuple[bool, bool]:
        """Ensure Gemini Omnichat AXStandardWindow exists without stealing focus."""
        if keep_hidden is None:
            keep_hidden = self.is_hidden(pid)
        if self.has_usable_main_window(pid):
            if keep_hidden:
                self.set_hidden(pid, True)
            return True, False

        # 没有窗口时用「文件 -> 打开应用」把窗口恢复出来（用户允许），但必须在窗口
        # 露头的同一个瞬间把前台还给原来的应用，不能把 Gemini 留在前面。
        front_before = front_pid()
        app_el = self._app_el(pid)
        try:
            mb = self._copy_attr(app_el, "AXMenuBar")
            if not mb:
                return False, False
            try:
                file_menu = self._find_element(
                    mb,
                    lambda el, r: r == "AXMenuBarItem" and self._get_str(el, "AXTitle").strip().lower() in ("文件", "file"),
                    skip_outline=False,
                    max_depth=3,
                )
                root = file_menu if file_menu is not None else mb
                try:
                    open_item = self._find_element(
                        root,
                        lambda el, r: r == "AXMenuItem" and self._get_str(el, "AXTitle").strip().lower() in ("打开应用", "open app"),
                        skip_outline=False,
                        max_depth=5,
                    )
                    if open_item is None:
                        return False, False
                    try:
                        # Menu presses can report a non-zero code while still working; the
                        # window poll after this block decides whether the app was restored.
                        self.perform_action(open_item, "AXPress")
                    finally:
                        self.cf.CFRelease(open_item)
                finally:
                    if file_menu is not None:
                        self.cf.CFRelease(file_menu)
            finally:
                self.cf.CFRelease(mb)
        finally:
            self.cf.CFRelease(app_el)

        restore_front_after_show(pid, front_before)

        deadline = time.monotonic() + max(0.3, wait_s)
        while time.monotonic() < deadline:
            if keep_hidden:
                self.set_hidden(pid, True)
            if self.has_usable_main_window(pid):
                if keep_hidden:
                    self.set_hidden(pid, True)
                return True, True
            time.sleep(0.05)
        return False, False

    def _find_sidebar_outline(self, win_el: int) -> int | None:
        return self._find_element(
            win_el,
            lambda _el, r: r == "AXOutline",
            skip_outline=False,
            max_depth=10,
        )

    def _ensure_sidebar_open(self, pid: int, win_el: int) -> int | None:
        outline = self._find_sidebar_outline(win_el)
        if outline is not None:
            return outline
        toggle = self._find_element(
            win_el,
            lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "sidebar_toggle",
            skip_outline=False,
            max_depth=8,
        )
        if toggle is not None:
            try:
                self.perform_action(toggle, "AXPress")
            finally:
                self.cf.CFRelease(toggle)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                outline = self._find_sidebar_outline(win_el)
                if outline is not None:
                    return outline
                time.sleep(0.05)
        return None

    def _row_primary_button(self, row_el: int, arr_tid: int) -> int | None:
        """Fast 2-level direct child lookup for a sidebar row's AXButton (avoids full _walk per row)."""
        ch1 = self._copy_attr(row_el, "AXChildren")
        if ch1:
            try:
                if self.cf.CFGetTypeID(ch1) == arr_tid and int(self.cf.CFArrayGetCount(ch1)) > 0:
                    c0 = int(self.cf.CFArrayGetValueAtIndex(ch1, 0))
                    if self._get_str(c0, "AXRole") == "AXButton":
                        self.cf.CFRetain(c0)
                        return c0
                    ch2 = self._copy_attr(c0, "AXChildren")
                    if ch2:
                        try:
                            if self.cf.CFGetTypeID(ch2) == arr_tid:
                                for j in range(min(int(self.cf.CFArrayGetCount(ch2)), 4)):
                                    b = int(self.cf.CFArrayGetValueAtIndex(ch2, j))
                                    if self._get_str(b, "AXRole") == "AXButton":
                                        self.cf.CFRetain(b)
                                        return b
                        finally:
                            self.cf.CFRelease(ch2)
            finally:
                self.cf.CFRelease(ch1)
        return self._find_element(row_el, lambda _el, r: r == "AXButton", skip_outline=False, max_depth=4)

    def _iter_sidebar_buttons(
        self,
        outline_el: int,
        *,
        max_items: int | None = None,
        start_row: int = 0,
        max_rows: int | None = None,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Return retained (AXButton, parsed_label) list for sidebar conversation items.

        start_row/max_rows index raw AXRows, so a fast pass and a resumed pass can tile the
        sidebar without overlap even when filter/header rows yield no conversation item.
        """
        rows_ref = self._copy_attr(outline_el, "AXRows") or self._copy_attr(outline_el, "AXChildren")
        if not rows_ref:
            return []
        results: list[tuple[int, dict[str, Any]]] = []
        handed_off = False
        seen_filter = start_row > 12
        arr_tid = self.cf.CFArrayGetTypeID()
        try:
            if self.cf.CFGetTypeID(rows_ref) != arr_tid:
                return []
            cnt = int(self.cf.CFArrayGetCount(rows_ref))
            first_row = max(0, start_row)
            stop_row = cnt if max_rows is None else min(cnt, first_row + max(0, max_rows))
            for i in range(first_row, stop_row):
                if max_items is not None and len(results) >= max_items:
                    break
                row = int(self.cf.CFArrayGetValueAtIndex(rows_ref, i))
                if not seen_filter and i < 20:
                    has_filter = self._find_element(
                        row,
                        lambda el, _r: self._get_str(el, "AXIdentifier") == "sidebar.taskFilterMenu",
                        skip_outline=False,
                        max_depth=4,
                    )
                    if has_filter is not None:
                        self.cf.CFRelease(has_filter)
                        seen_filter = True
                        continue
                btn = self._row_primary_button(row, arr_tid)
                if btn is None:
                    continue
                desc = self._get_str(btn, "AXDescription").strip()
                # Rows carry the label in AXDescription here; reading AXTitle too costs one
                # cross-process IPC per row for a value that is almost always empty.
                title_attr = self._get_str(btn, "AXTitle").strip() if not desc else ""
                raw = desc or title_attr
                if not raw:
                    self.cf.CFRelease(btn)
                    continue
                parsed = parse_sidebar_row_label(raw)
                is_static = parsed["title"] in SIDEBAR_STATIC_LABELS
                if is_static or not seen_filter:
                    actions = self._get_actions(btn)
                    if is_static and "AXShowMenu" not in actions:
                        self.cf.CFRelease(btn)
                        continue
                    if not seen_filter and "AXShowMenu" not in actions:
                        self.cf.CFRelease(btn)
                        continue
                    seen_filter = True
                results.append((btn, parsed))
            handed_off = True
            return results
        finally:
            if not handed_off:
                # An exception mid-scan would otherwise leak every button retained so far:
                # the caller only releases the list this function returns.
                for btn, _ in results:
                    self.cf.CFRelease(btn)
            self.cf.CFRelease(rows_ref)

    def _list_menubar_conversations(self, app_el: int) -> list[str]:
        mb = self._copy_attr(app_el, "AXMenuBar")
        if not mb:
            return []
        names: list[str] = []
        try:
            chat_menu = self._find_element(
                mb,
                lambda el, r: r == "AXMenuBarItem" and self._get_str(el, "AXTitle").strip().lower() in ("对话", "chats", "conversations"),
                skip_outline=False,
                max_depth=3,
            )
            if chat_menu is None:
                return []
            try:
                def _visit(el: int, role: str) -> bool:
                    if role == "AXMenuItem":
                        t = self._get_str(el, "AXTitle").strip()
                        if t and t.lower() not in MENU_ACTION_ITEMS and t not in names:
                            names.append(t)
                    return False

                self._walk(chat_menu, _visit, skip_outline=False, max_depth=4, max_nodes=100)
            finally:
                self.cf.CFRelease(chat_menu)
        finally:
            self.cf.CFRelease(mb)
        return names

    def list_conversations(
        self,
        pid: int,
        include_menubar: bool = True,
        max_sidebar: int | None = None,
    ) -> dict[str, Any]:
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            current_title = None
            items: list[dict[str, Any]] = []
            seen_titles: set[str] = set()
            if win is not None:
                try:
                    current_title = normalize_window_title(self._get_str(win, "AXTitle"))
                    outline = self._find_sidebar_outline(win)
                    if outline is not None:
                        try:
                            btns = self._iter_sidebar_buttons(outline, max_items=max_sidebar)
                            try:
                                for _btn, parsed in btns:
                                    t = parsed["title"]
                                    if t:
                                        # Keep duplicate labels: two rows can render the
                                        # same title/truncation but be different chats. The
                                        # menu merge below still dedupes by title.
                                        seen_titles.add(t)
                                        parsed["source"] = "sidebar"
                                        items.append(parsed)
                            finally:
                                for btn, _ in btns:
                                    self.cf.CFRelease(btn)
                        finally:
                            self.cf.CFRelease(outline)
                finally:
                    self.cf.CFRelease(win)

            if include_menubar:
                for title in self._list_menubar_conversations(app_el):
                    if title not in seen_titles:
                        seen_titles.add(title)
                        items.append({"raw": title, "title": title, "pinned": False, "badge": None, "source": "menubar"})

            return {
                "hasWindow": win is not None,
                "currentTitle": current_title,
                "conversations": items,
            }
        finally:
            self.cf.CFRelease(app_el)

    def _press_menubar_conversation(self, app_el: int, pid: int, target_title: str) -> str:
        def _stem_for(title: str) -> str:
            for cand in (title, target_title):
                if cand.endswith(("…", "...")):
                    s = normalize_title_text(cand).rstrip("….").strip()
                    if len(s) >= 10:
                        return s
            return ""

        mb = self._copy_attr(app_el, "AXMenuBar")
        if not mb:
            return ""
        try:
            chat_menu = self._find_element(
                mb,
                lambda el, r: r == "AXMenuBarItem" and self._get_str(el, "AXTitle").strip().lower() in ("对话", "chats", "conversations"),
                skip_outline=False,
                max_depth=3,
            )
            if chat_menu is None:
                return ""
            try:
                items: list[tuple[int, str]] = []

                def _collect(el: int, role: str) -> bool:
                    if role == "AXMenuItem":
                        title = self._get_str(el, "AXTitle").strip()
                        if not title or title.lower() in MENU_ACTION_ITEMS:
                            return False
                        # _walk releases the borrowed AXChildren array before returning; hold
                        # our own reference until the chosen item has been pressed.
                        self.cf.CFRetain(el)
                        items.append((el, title))
                    return False

                try:
                    self._walk(chat_menu, _collect, skip_outline=False, max_depth=4)
                    exact = [
                        (el, title) for el, title in items if titles_equal(title, target_title)
                    ]
                    ellipsis = [
                        (el, title)
                        for el, title in items
                        if titles_ellipsis_match(title, target_title)
                    ]
                    chosen: int | None = None
                    expected_prefix = ""
                    target_truncated = target_title.endswith(("…", "..."))
                    if target_truncated:
                        # An exact item is also an ellipsis match of the same truncated text;
                        # merge by element so "exact + another prefix row" stays ambiguous.
                        candidates = {el for el, _ in exact} | {el for el, _ in ellipsis}
                        ambiguous = len(candidates) > 1
                    else:
                        # A unique exact item always wins; other chats merely truncating to a
                        # shared prefix are not candidates for this full title.
                        ambiguous = len(exact) > 1 or (not exact and len(ellipsis) > 1)
                    if ambiguous:
                        return "ambiguous"
                    if exact:
                        chosen = exact[0][0]
                        expected_prefix = _stem_for(exact[0][1])
                    elif len(ellipsis) == 1:
                        chosen = ellipsis[0][0]
                        expected_prefix = _stem_for(ellipsis[0][1])
                    if chosen is None:
                        return ""
                    # AXMenuItem presses can report a non-zero code while still switching;
                    # only an observed title change counts. Truncated labels are ambiguous
                    # unless exactly one menu item matches, same as the sidebar.
                    if self._press_and_confirm_title(
                        pid,
                        chosen,
                        target_title,
                        expected_prefix=expected_prefix,
                        timeout_s=0.8,
                    ):
                        return "menubar"
                    return ""
                finally:
                    for el, _ in items:
                        self.cf.CFRelease(el)
            finally:
                self.cf.CFRelease(chat_menu)
        finally:
            self.cf.CFRelease(mb)

    def _search_and_open_conversation(self, app_el: int, pid: int, win_el: int, target_title: str) -> str:
        """Return "search" when the overlay switched chats, "ambiguous" when the visible
        results cannot identify one chat, and "" when the route did not apply."""
        def _find_search_field() -> int | None:
            wins_ref = self._copy_attr(app_el, "AXWindows")
            if wins_ref:
                try:
                    if self.cf.CFGetTypeID(wins_ref) == self.cf.CFArrayGetTypeID():
                        for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                            w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                            f = self._find_element(
                                w,
                                lambda el, r: r in ("AXTextField", "AXSearchField") and self._get_str(el, "AXIdentifier") == "gemini_search_text_field",
                                skip_outline=False,
                                max_depth=10,
                            )
                            if f is not None:
                                return f
                finally:
                    self.cf.CFRelease(wins_ref)
            # Never fall back to an arbitrary text field: when the overlay is not open,
            # the main window can contain an inline rename editor or a card input, and
            # writing the query there corrupts unrelated UI state.
            return None

        field = _find_search_field()
        if field is None:
            search_btn = self._find_element(
                win_el,
                lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "sidebar_header_search",
                skip_outline=False,
                max_depth=10,
            )
            if search_btn is None:
                return ""
            try:
                # The overlay opening is verified by polling for its field below; the AX
                # return code for this toolbar button is not a reliable gate.
                self.perform_action(search_btn, "AXPress")
            finally:
                self.cf.CFRelease(search_btn)

            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                field = _find_search_field()
                if field is not None:
                    break
                time.sleep(0.05)

        if field is None:
            if os.environ.get("GD_SEARCH_DEBUG"):
                print("[search] no field", file=sys.stderr)
            return ""

        def _search_ui_present() -> bool:
            wins_ref = self._copy_attr(app_el, "AXWindows")
            if not wins_ref:
                return False
            try:
                if self.cf.CFGetTypeID(wins_ref) != self.cf.CFArrayGetTypeID():
                    return False
                for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                    w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                    f = self._find_element(
                        w,
                        lambda el, r: r in ("AXTextField", "AXSearchField")
                        and self._get_str(el, "AXIdentifier") == "gemini_search_text_field",
                        skip_outline=False,
                        max_depth=10,
                        max_nodes=600,
                    )
                    if f is not None:
                        self.cf.CFRelease(f)
                        return True
                return False
            finally:
                self.cf.CFRelease(wins_ref)

        def _press_search_close_button() -> bool:
            wins_ref = self._copy_attr(app_el, "AXWindows")
            if not wins_ref:
                return False
            try:
                if self.cf.CFGetTypeID(wins_ref) != self.cf.CFArrayGetTypeID():
                    return False
                for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                    w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                    btn = self._find_element(
                        w,
                        lambda el, r: r == "AXButton"
                        and self._get_str(el, "AXIdentifier") == "gemini_search_close_button",
                        skip_outline=False,
                        max_depth=10,
                        max_nodes=600,
                    )
                    if btn is not None:
                        try:
                            self.perform_action(btn, "AXPress")
                        finally:
                            self.cf.CFRelease(btn)
                        return True
                return False
            finally:
                self.cf.CFRelease(wins_ref)

        def _close_search() -> bool:
            """Dismiss the search overlay and verify it is gone; never leave the user in it."""
            for _ in range(3):
                if not _search_ui_present():
                    return True
                if not _press_search_close_button():
                    btn = self._find_element(
                        win_el,
                        lambda el, r: r == "AXButton"
                        and self._get_str(el, "AXIdentifier") == "sidebar_header_search",
                        skip_outline=False,
                        max_depth=10,
                        max_nodes=900,
                    )
                    if btn is not None:
                        try:
                            self.perform_action(btn, "AXPress")
                        finally:
                            self.cf.CFRelease(btn)
                    else:
                        try:
                            self.perform_action(field, "AXCancel")
                        except Exception:
                            pass
                time.sleep(0.25)
            return not _search_ui_present()

        try:
            # Never write AXFocused: it changes the window's key state and causes visible
            # flicker (see write_prompt_and_submit). Setting AXValue alone is enough.
            # A sidebar-truncated label is a rendering of a longer title. Typing the literal
            # ellipsis would filter the overlay down to nothing (or to titles that really
            # contain it); search by the visible stem instead.
            search_query = target_title
            if target_title.endswith(("…", "...")):
                stem_query = target_title.rstrip("….").strip()
                if len(stem_query) >= 10:
                    search_query = stem_query
            cf_q = self._cfstr(search_query)
            try:
                set_rc = int(self.ax.AXUIElementSetAttributeValue(field, self._attr("AXValue"), cf_q))
            finally:
                self.cf.CFRelease(cf_q)
            if set_rc != 0 or not self._get_str(field, "AXValue").strip():
                return ""

            def _search_overlay_root() -> int | None:
                node = field
                chain: list[int] = []
                try:
                    for _ in range(6):
                        parent = self._copy_attr(node, "AXParent")
                        if not parent:
                            return None
                        if self._get_str(parent, "AXIdentifier") == "gemini_search_view":
                            return parent
                        chain.append(parent)
                        node = parent
                    return None
                finally:
                    for el in chain:
                        self.cf.CFRelease(el)

            match_deadline = time.monotonic() + 1.8
            while time.monotonic() < match_deadline:
                # The overlay lists every chat that matches, and a truncated prefix can
                # match several. Walk the dedicated result rows only, and press one only
                # when it is the sole result. The window array owns its borrowed elements,
                # so the walk must finish before the array is released.
                wins_ref = self._copy_attr(app_el, "AXWindows")
                if wins_ref:
                    try:
                        if self.cf.CFGetTypeID(wins_ref) == self.cf.CFArrayGetTypeID():
                            roots = [
                                int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                                for i in range(int(self.cf.CFArrayGetCount(wins_ref)))
                            ]
                            roots.append(win_el)
                            hit, ambiguous = self._unique_search_row(roots, target_title)
                        else:
                            hit, ambiguous = self._unique_search_row([win_el], target_title)
                    finally:
                        self.cf.CFRelease(wins_ref)
                else:
                    hit, ambiguous = self._unique_search_row([win_el], target_title)
                if os.environ.get("GD_SEARCH_DEBUG"):
                    print(f"[search] hit={hit} ambiguous={ambiguous}", file=sys.stderr)
                if ambiguous:
                    return "ambiguous"
                if hit is None:
                    # Builds without identifiable result rows: walk only the overlay and
                    # accept a unique clickable match, never transcript text or the first
                    # of several same-named results.
                    overlay = _search_overlay_root()
                    if overlay is not None:
                        try:
                            hit, ambiguous = self._unique_search_row(
                                [overlay], target_title, require_identifier=False
                            )
                        finally:
                            self.cf.CFRelease(overlay)
                        if ambiguous:
                            return "ambiguous"
                if hit is not None:
                    try:
                        expected = ""
                        if target_title.endswith(("…", "...")):
                            expected = normalize_title_text(target_title).rstrip("….").strip()
                            if len(expected) < 10:
                                expected = ""
                        pressed = self._press_and_confirm_title(
                            pid, hit, target_title, expected_prefix=expected, timeout_s=0.8
                        )
                        if os.environ.get("GD_SEARCH_DEBUG"):
                            print(f"[search] pressed={pressed} title={self.get_window_title(pid)!r}", file=sys.stderr)
                        if pressed:
                            return "search"
                    finally:
                        self.cf.CFRelease(hit)
                time.sleep(0.08)

            return ""
        finally:
            if not _close_search():
                print("gemini-desktop: warning: search popup left open", file=sys.stderr)
            self.cf.CFRelease(field)

    def _unique_search_row(
        self, roots: list[int], target_title: str, *, require_identifier: bool = True
    ) -> tuple[int | None, bool]:
        """Return (retained search row, ambiguous) for a target title.

        With ``require_identifier`` only ``gemini_search_row_*`` elements count; otherwise
        any clickable row inside the search overlay qualifies. The caller must walk only
        the overlay in that mode: the main window also contains transcript text.
        """
        exact: list[int] = []
        stem_exact: list[int] = []
        prefix: list[int] = []

        def _add(bucket: list[int], el: int) -> None:
            if not any(self.cf.CFEqual(el, other) for other in bucket):
                self.cf.CFRetain(el)
                bucket.append(el)

        def _collect(el: int, role: str) -> bool:
            ident = self._get_str(el, "AXIdentifier")
            if require_identifier:
                if not ident.startswith("gemini_search_row_"):
                    return False
            elif role not in ("AXButton", "AXRow", "AXMenuItem"):
                return False
            raw = self._get_str(el, "AXDescription").strip() or self._get_str(
                el, "AXTitle"
            ).strip()
            if not raw:
                return False
            desc = _SEARCH_TIME_SUFFIX_RE.sub("", parse_sidebar_row_label(raw)["title"]).strip()
            if not desc:
                return False
            if titles_equal(desc, target_title):
                _add(exact, el)
            elif desc.endswith(("…", "...")):
                # A search row can render the full title truncated with "...". When the
                # visible stem equals the requested title it is a weaker exact candidate:
                # a true full-title row (if present) still wins, and two such rows are
                # ambiguous because a longer chat truncating at the same point looks equal.
                stem_only = desc.rstrip("….").strip()
                if stem_only and titles_equal(stem_only, target_title):
                    _add(stem_exact, el)
                elif titles_ellipsis_match(desc, target_title):
                    _add(prefix, el)
            elif titles_ellipsis_match(desc, target_title):
                _add(prefix, el)
            return False

        def _release(items: list[int], keep: int | None = None) -> None:
            for el in items:
                if el != keep:
                    self.cf.CFRelease(el)

        def _release_all() -> None:
            _release(exact)
            _release(stem_exact)
            _release(prefix)

        try:
            for root in roots:
                self._walk(root, _collect, skip_outline=False, max_depth=14, max_nodes=900)
                if exact or stem_exact or prefix:
                    break
            if target_title.endswith(("…", "...")):
                combined = [*exact, *stem_exact, *prefix]
                if len(combined) > 1:
                    _release_all()
                    return None, True
                return (combined[0] if combined else None), False
            if exact:
                if len(exact) > 1:
                    _release_all()
                    return None, True
                _release(stem_exact)
                _release(prefix)
                return exact[0], False
            combined = [*stem_exact, *prefix]
            if len(combined) > 1:
                _release_all()
                return None, True
            return (combined[0] if combined else None), False
        except Exception:
            _release_all()
            raise

    def _ellipsis_title_ambiguous(self, pid: int, target: str) -> bool:
        """True when the sidebar lists more than one title matching an ellipsized target."""
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False
            try:
                outline = self._ensure_sidebar_open(pid, win)
                if outline is None:
                    names = self._list_menubar_conversations(app_el)
                    matches = [n for n in names if titles_ellipsis_match(n, target)]
                    return len(matches) > 1
                try:
                    rows = self._iter_sidebar_buttons(outline, max_items=80)
                    try:
                        matches = [
                            parsed["title"]
                            for _, parsed in rows
                            if titles_ellipsis_match(parsed["title"], target)
                        ]
                        return len(matches) > 1
                    finally:
                        for btn, _ in rows:
                            self.cf.CFRelease(btn)
                finally:
                    self.cf.CFRelease(outline)
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def _press_and_confirm_title(
        self,
        pid: int,
        el: int,
        target: str,
        *,
        expected_prefix: str = "",
        timeout_s: float = 0.8,
        title_reader: Callable[[], str | None] | None = None,
    ) -> bool:
        """Press a SwiftUI control and judge success by the window title, not the AX return code.

        Sidebar rows in this build report -25205 ("action unsupported") while still switching,
        so the return code cannot gate the flow. A prefix that was already present before the
        press proves nothing either; only a title change counts as a successful switch.
        """
        read = title_reader or (lambda: self.get_window_title(pid))
        title_before = read()
        try:
            self.perform_action(el, "AXPress")
        except Exception:
            pass
        deadline = time.monotonic() + max(0.05, timeout_s)
        while time.monotonic() < deadline:
            cur = read()
            if cur:
                if titles_equal(cur, target):
                    return True
                if (
                    expected_prefix
                    and target.endswith(("…", "..."))
                    and title_starts_with(cur, expected_prefix)
                    and not title_starts_with(title_before or "", expected_prefix)
                ):
                    return True
            time.sleep(0.05)
        return False

    def open_conversation(
        self,
        pid: int,
        target_title: str,
        timeout_s: float = 3.0,
        deep: bool = True,
    ) -> tuple[bool, str]:
        """Navigate silently to exact Gemini conversation title and verify AXWindow.AXTitle."""
        target = target_title.strip()
        if not target:
            return False, "empty_target_title"

        # Restoring a hidden app's closed window flashes it on screen only to fail the
        # safe-to-show preflight a moment later; refuse before paying for the restore.
        if self.is_hidden(pid) and not self.has_usable_main_window(pid):
            return False, "app_hidden"

        ok_win, _ = self.ensure_main_window_silent(pid)
        if not ok_win:
            return False, "no_main_window"

        cur = self.get_window_title(pid)
        if titles_equal(cur or "", target):
            return True, "already_open"

        # Switching conversations presses UI; a hidden or minimised window would be
        # restored and brought forward. Refuse instead of flashing the app. This must run
        # before the ambiguity scan, which may open a collapsed sidebar.
        ok_safe, safe_reason = self._assert_safe_to_show_window(pid)
        if not ok_safe:
            return False, safe_reason

        if cur and titles_ellipsis_match(cur, target):
            if self._ellipsis_title_ambiguous(pid, target):
                return False, "ambiguous_title"
            return True, "already_open_ellipsis"

        app_el = self._app_el(pid)
        method = ""
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False, "no_main_window"
            try:
                outline = self._ensure_sidebar_open(pid, win)
                if outline is not None:
                    try:
                        def _press_and_verify(btn: int, expected_prefix: str) -> bool:
                            # SwiftUI row buttons report -25205 (action unsupported) even though
                            # the press does switch the conversation. Trusting the return code
                            # made every open fall through to the slow menu-bar path.
                            # Do not read AXTitle from the retained window handle: after a
                            # conversation switch Gemini replaces the window element, and the
                            # old handle keeps reporting the previous title forever (verified
                            # live), which made every sidebar press look like a failure.
                            return self._press_and_confirm_title(
                                pid,
                                btn,
                                target,
                                expected_prefix=expected_prefix,
                            )

                        def _try_press_in_batch(
                            batch: list[tuple[int, dict[str, Any]]],
                            press: bool = True,
                        ) -> str:
                            def _stem(row_title: str) -> str:
                                # Either side can be ellipsized: Gemini truncates long
                                # sidebar rows, and callers may paste that truncated label
                                # straight back from `chats`.
                                for cand in (row_title, target):
                                    if cand.endswith(("…", "...")):
                                        s = normalize_title_text(cand).rstrip("….").strip()
                                        if len(s) >= 10:
                                            return s
                                return ""

                            exact_hits: list[tuple[int, str]] = []
                            ellipsis_hits: list[tuple[int, str]] = []
                            for btn, parsed in batch:
                                row_title = parsed["title"]
                                if row_title == target or titles_equal(row_title, target):
                                    exact_hits.append((btn, row_title))
                                elif titles_ellipsis_match(row_title, target):
                                    ellipsis_hits.append((btn, row_title))

                            # Several rows carrying the same label are different chats Gemini
                            # rendered identically; pressing the first would silently address
                            # the wrong one, and later fallbacks could see only one of them.
                            target_truncated = target.endswith(("…", "..."))
                            if target_truncated:
                                ambiguous = bool(
                                    len(exact_hits) > 1
                                    or len(ellipsis_hits) > 1
                                    or (exact_hits and ellipsis_hits)
                                )
                            else:
                                ambiguous = len(exact_hits) > 1 or (
                                    not exact_hits and len(ellipsis_hits) > 1
                                )
                            if ambiguous:
                                if press:
                                    return "ambiguous"
                                return (
                                    "match_exact_multi"
                                    if len(exact_hits) > 1
                                    else "match_ellipsis_multi"
                                )
                            if not exact_hits and not ellipsis_hits:
                                return ""
                            if not press:
                                return "match_exact" if exact_hits else "match_ellipsis"

                            if len(exact_hits) == 1:
                                stem = _stem(exact_hits[0][1])
                                if _press_and_verify(exact_hits[0][0], stem):
                                    return "sidebar_ellipsis" if stem else "sidebar"
                                # A unique row matched but the press did not switch. Any
                                # further matching row (in the resumed scan) would make the
                                # target ambiguous, so the caller must know one was seen.
                                return "exact_unpressed"

                            if len(ellipsis_hits) == 1:
                                if _press_and_verify(
                                    ellipsis_hits[0][0], _stem(ellipsis_hits[0][1])
                                ):
                                    return "sidebar_ellipsis"
                                return "ellipsis_unpressed"
                            return ""

                        # Fast pass: check the first 80 sidebar rows (~40ms) before the rest.
                        fast_btns = self._iter_sidebar_buttons(
                            outline, max_items=80, max_rows=80
                        )
                        fast_result = ""
                        try:
                            fast_result = _try_press_in_batch(fast_btns)
                        finally:
                            for btn, _ in fast_btns:
                                self.cf.CFRelease(btn)
                        if fast_result == "ambiguous":
                            return False, "ambiguous_title"
                        if fast_result in ("sidebar", "sidebar_ellipsis"):
                            method = fast_result
                            if deep:
                                # The last addressing attempt must not pick one of two chats
                                # that share a label just because the duplicate sits below the
                                # fast 80-row window. A truncated fast hit counts as a label
                                # match too: its full title verified, but an identical
                                # truncated row below is still indistinguishable.
                                rest_btns = self._iter_sidebar_buttons(
                                    outline, max_items=None, start_row=80
                                )
                                try:
                                    probe = _try_press_in_batch(rest_btns, press=False)
                                finally:
                                    for btn, _ in rest_btns:
                                        self.cf.CFRelease(btn)
                                if probe and (
                                    target.endswith(("…", "..."))
                                    or fast_result == "sidebar_ellipsis"
                                    or probe in ("match_exact", "match_exact_multi")
                                ):
                                    return False, "ambiguous_title"

                        if deep and not method:
                            # The first 80 raw rows were just checked; resume after them instead
                            # of re-parsing the whole sidebar from row 0.
                            all_btns = self._iter_sidebar_buttons(
                                outline, max_items=None, start_row=80
                            )
                            try:
                                if fast_result in ("exact_unpressed", "ellipsis_unpressed"):
                                    probe = _try_press_in_batch(all_btns, press=False)
                                    if target.endswith(("…", "...")):
                                        # A second matching row answers to the same title.
                                        if probe:
                                            return False, "ambiguous_title"
                                    elif fast_result == "exact_unpressed":
                                        # The exact row failed to switch; deeper prefix rows
                                        # are other chats, so retry via menu/search instead.
                                        # Only a second exact row makes this ambiguous.
                                        if probe in ("match_exact", "match_exact_multi"):
                                            return False, "ambiguous_title"
                                    elif probe == "match_exact":
                                        # A full target's exact row sits deeper; the failed
                                        # fast hit was only another chat sharing the prefix.
                                        deep_result = _try_press_in_batch(all_btns)
                                        if deep_result == "ambiguous":
                                            return False, "ambiguous_title"
                                        if deep_result in ("sidebar", "sidebar_ellipsis"):
                                            method = deep_result
                                    elif probe:
                                        return False, "ambiguous_title"
                                else:
                                    deep_result = _try_press_in_batch(all_btns)
                                    if deep_result == "ambiguous":
                                        return False, "ambiguous_title"
                                    if deep_result in ("sidebar", "sidebar_ellipsis"):
                                        method = deep_result
                            finally:
                                for btn, _ in all_btns:
                                    self.cf.CFRelease(btn)
                    finally:
                        self.cf.CFRelease(outline)

                # The Chats menu is the only route in Task mode (no sidebar) and for chats
                # below the materialized rows, so every candidate may use it. It is bounded.
                # The search overlay is the slow, stateful fallback: only the deep (last)
                # candidate pays for it.
                if not method:
                    menu_result = self._press_menubar_conversation(app_el, pid, target)
                    if menu_result == "ambiguous":
                        return False, "ambiguous_title"
                    if menu_result == "menubar":
                        method = "menubar"

                if deep and not method:
                    search_result = self._search_and_open_conversation(app_el, pid, win, target)
                    if search_result == "ambiguous":
                        return False, "ambiguous_title"
                    if search_result == "search":
                        method = "search"
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

        if not method:
            return False, "conversation_not_found"

        deadline = time.monotonic() + max(0.5, timeout_s)
        while time.monotonic() < deadline:
            cur_after = self.get_window_title(pid)
            if cur_after and titles_equal(cur_after, target):
                return True, method
            # Whichever route switched the window (sidebar, Chats menu, search), a truncated
            # label or target is verified by the same ellipsized-prefix rule.
            if cur_after and titles_ellipsis_match(cur_after, target):
                return True, method
            time.sleep(0.08)
        return False, "title_verification_failed"

    def _find_composer(self, win_el: int) -> int | None:
        def _is_named(el: int, role: str) -> bool:
            if role != "AXTextArea":
                return False
            desc = self._get_str(el, "AXDescription").lower()
            return any(tok in desc for tok in (
                "问问 gemini", "分配任务", "描述任务", "接下来做什么",
                "ask gemini", "assign a task", "describe a task", "message gemini",
                "what’s next", "what's next",
            ))

        ta = self._find_element(win_el, _is_named, skip_outline=True, max_depth=12)
        if ta is not None:
            return ta
        return self._find_element(win_el, lambda _el, r: r == "AXTextArea", skip_outline=True, max_depth=12)

    def _is_send_button(self, el: int, role: str) -> bool:
        if role != "AXButton":
            return False
        ident = self._get_str(el, "AXIdentifier").strip()
        if ident in ("mic_button", "stc_button", "sidebar_toggle", "sidebar_header_search", "tempChat_button", "collapse_button", "tab_stop_model_selector"):
            return False
        if ident == "send_button":
            return self._get_bool(el, "AXEnabled", True)
        desc = self._get_str(el, "AXDescription").strip().lower()
        title = self._get_str(el, "AXTitle").strip().lower()
        if desc in ("提交", "发送", "submit", "send", "send message") or title in ("提交", "发送", "submit", "send", "send message"):
            return self._get_bool(el, "AXEnabled", True)
        return False

    def _is_stop_element(self, el: int, role: str) -> bool:
        if role != "AXButton":
            return False
        ident = self._get_str(el, "AXIdentifier").strip()
        if ident in ("stop_button", "AGENT_WORK_PANE_STOP_BUTTON"):
            return True
        desc = self._get_str(el, "AXDescription").strip().lower()
        title = self._get_str(el, "AXTitle").strip().lower()
        label = f"{title} {desc}".strip()
        return (
            desc in ("停止", "停止回答", "stop", "stop response", "stop generating")
            or title in ("停止", "停止回答", "stop", "stop response", "stop generating")
            or "停止回答" in label
            or "stop response" in label
            or "stop generating" in label
        )

    def _has_stop_button(self, win_el: int) -> bool:
        stop_el = self._find_element(win_el, self._is_stop_element, skip_outline=True, max_depth=14)
        if stop_el is not None:
            self.cf.CFRelease(stop_el)
            return True
        return False

    def _press_send_button(self, win_el: int, timeout_s: float = 1.5) -> bool:
        """Find the enabled send button and press it exactly once.

        This app's SwiftUI buttons report -25205/-25204 while still performing their action,
        so the return code is not trusted. Retrying on a non-zero code risked sending the
        same prompt several times; submission is confirmed by the composer/stop-button checks
        in write_prompt_and_submit instead of by re-pressing.
        """
        deadline = time.monotonic() + max(0.05, timeout_s)
        while time.monotonic() < deadline:
            btn = self._find_element(win_el, self._is_send_button, skip_outline=True, max_depth=14)
            if btn is not None:
                try:
                    self.perform_action(btn, "AXPress")
                except Exception:
                    pass
                finally:
                    self.cf.CFRelease(btn)
                return True
            time.sleep(0.05)
        return False

    def write_prompt_and_submit(self, pid: int, prompt_text: str) -> tuple[bool, str]:
        """Inject prompt directly via AXValue and press submit without touching clipboard or focus.

        AXFocused is intentionally not set to avoid AppKit changing the window key state and
        causing visible flicker; AXValue injection works reliably while unfocused.
        """
        if not prompt_text or not prompt_text.strip():
            return False, "empty_prompt"
        # AppKit stores a text view's value with LF line endings. A CRLF prompt would fail
        # the read-back verification below and leave the text sitting in the composer.
        prompt_text = prompt_text.replace("\r\n", "\n").replace("\r", "\n")
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False, "no_main_window"
            try:
                ta = self._find_composer(win)
                if ta is None:
                    return False, "composer_not_found"
                try:
                    cf_empty = self._cfstr("")
                    try:
                        self.ax.AXUIElementSetAttributeValue(ta, self._attr("AXValue"), cf_empty)
                    finally:
                        self.cf.CFRelease(cf_empty)
                    cf_prompt = self._cfstr(prompt_text)
                    try:
                        err = int(self.ax.AXUIElementSetAttributeValue(ta, self._attr("AXValue"), cf_prompt))
                    finally:
                        self.cf.CFRelease(cf_prompt)
                    if err != 0:
                        return False, "ax_set_value_failed"
                    actual = self._get_str(ta, "AXValue")
                    expected_prefix = prompt_text[: min(len(prompt_text), 32)]
                    if not actual or not actual.startswith(expected_prefix):
                        return False, "ax_value_verify_failed"
                finally:
                    self.cf.CFRelease(ta)

                # Wait up to 1.5s for the send button to appear, then press it exactly once.
                # A second press after a dishonest error code would send the prompt twice.
                if not self._press_send_button(win):
                    return False, "send_button_not_found_or_disabled"

                # Confirm submission took effect (allow up to 5s for large prompts to clear composer)
                verify_deadline = time.monotonic() + 5.0
                while time.monotonic() < verify_deadline:
                    if self._has_stop_button(win):
                        return True, "submitted_stop_visible"
                    ta2 = self._find_composer(win)
                    if ta2 is not None:
                        try:
                            cur_val = self._get_str(ta2, "AXValue").strip()
                            if cur_val in (
                                "", "问问 Gemini", "分配任务", "描述任务", "接下来做什么？",
                                "Ask Gemini", "Assign a task", "Describe a task", "Message Gemini",
                                "What’s next?", "What's next?",
                            ):
                                return True, "submitted_composer_cleared"
                        finally:
                            self.cf.CFRelease(ta2)
                    time.sleep(0.06)
                return False, "submit_unconfirmed"
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def press_new_chat(self, pid: int, timeout_s: float = 2.0, allow_menu: bool = True) -> bool:
        app_el = self._app_el(pid)
        started = time.monotonic()
        try:
            win = self._find_main_window(app_el)
            pressed_button = False
            if win is not None:
                try:
                    btn = self._find_element(
                        win,
                        lambda el, r: (
                            r == "AXButton"
                            and (
                                self._get_str(el, "AXDescription").strip() in ("发起新对话", "New chat", "New Chat")
                                or self._get_str(el, "AXTitle").strip() in ("发起新对话", "New chat", "New Chat")
                                or self._get_str(el, "AXIdentifier").strip().lower() in ("new-chat", "new_chat", "actions_bar_new_chat")
                            )
                        ),
                        skip_outline=False,
                        max_depth=10,
                    )
                    if btn is not None:
                        try:
                            if self._get_bool(btn, "AXEnabled", True):
                                self.perform_action(btn, "AXPress")
                                pressed_button = True
                        finally:
                            self.cf.CFRelease(btn)
                finally:
                    self.cf.CFRelease(win)

            def _new_chat_visible() -> bool:
                return self.get_window_title(pid) in NEW_CHAT_TITLES

            if pressed_button:
                # The toolbar button can report -25204 while the chat did open; give the UI
                # a short window to show it before paying for the menu-bar fallback.
                probe_deadline = min(started + timeout_s, time.monotonic() + 0.8)
                while time.monotonic() < probe_deadline:
                    if _new_chat_visible():
                        return True
                    time.sleep(0.06)

            attempted = pressed_button
            if not _new_chat_visible() and allow_menu:
                # Task mode has no sidebar, so the menu item is the only way to start a chat.
                # It restores the window when Gemini is not in full view, which activates the
                # app; only press it after the read-only preflight says the window is already there.
                ok_safe, _safe_reason = self._assert_safe_to_show_window(pid)
                if not ok_safe:
                    return False
                mb = self._copy_attr(app_el, "AXMenuBar")
                if mb:
                    try:
                        item = self._find_element(
                            mb,
                            lambda el, r: r == "AXMenuItem" and self._get_str(el, "AXTitle").strip() in ("发起新对话", "New chat", "New Chat"),
                            skip_outline=False,
                            max_depth=4,
                        )
                        if item is not None:
                            try:
                                if self._get_bool(item, "AXEnabled", True):
                                    self.perform_action(item, "AXPress")
                                    attempted = True
                            finally:
                                self.cf.CFRelease(item)
                    finally:
                        self.cf.CFRelease(mb)
            if not attempted:
                return False
        finally:
            self.cf.CFRelease(app_el)

        deadline = started + timeout_s
        while time.monotonic() < deadline:
            if self.get_window_title(pid) in NEW_CHAT_TITLES:
                return True
            time.sleep(0.06)
        return self.get_window_title(pid) in NEW_CHAT_TITLES

    def ensure_task_mode(self, pid: int, timeout_s: float = 1.5) -> bool:
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False
            try:
                def _is_task_active(w: int) -> bool:
                    btn = self._find_element(
                        w,
                        lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "chat-input-mode-assign",
                        skip_outline=True,
                        max_depth=12,
                    )
                    if btn is not None:
                        try:
                            if self._get_bool(btn, "AXSelected", False):
                                return True
                        finally:
                            self.cf.CFRelease(btn)
                    ta = self._find_composer(w)
                    if ta is not None:
                        try:
                            d = self._get_str(ta, "AXDescription").lower()
                            if any(tok in d for tok in ("分配任务", "描述任务", "assign a task", "describe a task")):
                                return True
                        finally:
                            self.cf.CFRelease(ta)
                    return False

                if _is_task_active(win):
                    return True

                btn = self._find_element(
                    win,
                    lambda el, r: (
                        r == "AXButton"
                        and (
                            self._get_str(el, "AXIdentifier") == "chat-input-mode-assign"
                            or self._get_str(el, "AXDescription").strip() in ("任务", "Task")
                        )
                    ),
                    skip_outline=True,
                    max_depth=12,
                )
                if btn is None:
                    return False
                try:
                    # Non-zero AX codes are common for presses that work; the poll below decides.
                    self.perform_action(btn, "AXPress")
                finally:
                    self.cf.CFRelease(btn)

                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if _is_task_active(win):
                        return True
                    time.sleep(0.05)
                return _is_task_active(win)
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def _has_folder_chip(self, win_el: int, target_dir: str, target_name: str) -> bool:
        target_res = Path(target_dir).resolve()
        matched = False

        def _visit(el: int, role: str) -> bool:
            nonlocal matched
            ident = self._get_str(el, "AXIdentifier")
            desc = self._get_str(el, "AXDescription").strip()
            title = self._get_str(el, "AXTitle").strip()
            if role == "AXButton" and desc.lower() in ("folders", "文件夹") and title.lower() in ("", "folders", "文件夹"):
                return False
            if "folder" in ident.lower() and "chip" in ident.lower():
                for txt in self._collect_texts(el, max_depth=3):
                    if txt in (target_dir, target_name):
                        matched = True
                        return True
                    try:
                        p = Path(txt).expanduser()
                        if p.is_absolute() and p.resolve() == target_res:
                            matched = True
                            return True
                    except OSError:
                        pass
            if role in ("AXButton", "AXGroup"):
                value = self._get_str(el, "AXValue").strip()
                for cand in (value, title, desc):
                    # Bare name matches are not proof: a transcript node that happens to equal
                    # the folder name is not an attachment chip. Only the chip identifier
                    # branch above may trust the short name.
                    if cand in (
                        target_dir,
                        f"Remove {target_name}",
                        f"移除 {target_name}",
                        f"Connected folder: {target_name}",
                    ):
                        matched = True
                        return True
                # The live chip is an anonymous AXButton whose description is just the folder
                # name (verified on Gemini 2026-11). Accept that exact shape, but never a
                # generic group or a labelled transcript button.
                if (
                    role == "AXButton"
                    and not ident
                    and not value
                    and not title
                    and desc == target_name
                ):
                    matched = True
                    return True
            return False

        self._walk(win_el, _visit, skip_outline=True, max_depth=12)
        return matched

    def _find_folders_button(self, win: int) -> int | None:
        return self._find_element(
            win,
            lambda el, r: r == "AXButton" and (
                self._get_str(el, "AXDescription").strip() in ("文件夹", "Folders")
                or self._get_str(el, "AXTitle").strip() in ("文件夹", "Folders")
            ),
            skip_outline=True,
            max_depth=12,
        )

    def _open_folders_menu_items(self, win: int, folders_btn: int) -> tuple[int | None, list[int]]:
        """Open Folders popup menu on daemon thread and return (menu_el, retained_leaf_items)."""
        def _open_menu() -> None:
            try:
                self.perform_action(folders_btn, "AXPress")
            except Exception:
                pass
            finally:
                self.cf.CFRelease(folders_btn)

        self.cf.CFRetain(folders_btn)
        threading.Thread(target=_open_menu, daemon=True).start()

        menu_el = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            menu_el = self._find_element(folders_btn, lambda _el, r: r == "AXMenu", skip_outline=False, max_depth=4)
            if menu_el is None:
                menu_el = self._find_element(win, lambda _el, r: r == "AXMenu", skip_outline=True, max_depth=10)
            if menu_el is not None:
                break
            time.sleep(0.05)
        if menu_el is None:
            # The press thread may still be blocked and pop the menu later; close it so the
            # popover does not linger on screen after this call has already given up.
            try:
                self.perform_action(win, "AXCancel")
            except Exception:
                pass
            return None, []

        items: list[int] = []
        raw_items: list[int] = []
        released: set[int] = set()
        try:
            self._walk(
                menu_el,
                lambda el, r: (self.cf.CFRetain(el), raw_items.append(el), False)[2] if r == "AXMenuItem" else False,
                skip_outline=False,
                max_depth=8,
            )
            for item in raw_items:
                if self._has_descendant_role(item, "AXMenuItem", max_depth=3):
                    self.cf.CFRelease(item)
                    released.add(item)
                else:
                    items.append(item)
        except Exception:
            for item in raw_items:
                if item not in released:
                    self.cf.CFRelease(item)
            self.cf.CFRelease(menu_el)
            raise
        return menu_el, items

    def list_bookmarked_folders(self, pid: int) -> list[str]:
        """Read-only inspect visible bookmarked folders when Folders button is exposed (no state mutation)."""
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return []
            try:
                folders_btn = self._find_folders_button(win)
                if folders_btn is None:
                    return []
                try:
                    menu_el, items = self._open_folders_menu_items(win, folders_btn)
                    if menu_el is None:
                        return []
                    found: list[str] = []
                    try:
                        for item in items:
                            for cand in self._collect_texts(item, max_depth=2):
                                if cand and cand not in ("添加新文件夹…", "Add new folder…", "Add new folder...") and cand not in found:
                                    found.append(cand)
                        try:
                            self.perform_action(menu_el, "AXCancel")
                        except Exception:
                            pass
                        return found
                    finally:
                        for item in items:
                            self.cf.CFRelease(item)
                        self.cf.CFRelease(menu_el)
                finally:
                    self.cf.CFRelease(folders_btn)
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def attach_workspace_folder(
        self, pid: int, workspace_path: str, *, allow_default_removal: bool = False
    ) -> tuple[bool, str]:
        target_res = Path(workspace_path).expanduser().resolve()
        target_dir = str(target_res)
        target_name = target_res.name
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False, "no_main_window"
            try:
                if self._has_folder_chip(win, target_dir, target_name):
                    return True, "already_attached"

                folders_btn = self._find_folders_button(win)
                if folders_btn is None and allow_default_removal:
                    # Gemini attaches default folder (e.g. Documents) with a '移除'/'Remove' chip button.
                    remove_btn = self._find_element(
                        win,
                        lambda el, r: r == "AXButton" and (
                            self._get_str(el, "AXDescription").strip() in ("移除", "Remove")
                            or self._get_str(el, "AXTitle").strip() in ("移除", "Remove")
                        ),
                        skip_outline=True,
                        max_depth=12,
                    )
                    if remove_btn is not None:
                        try:
                            self.perform_action(remove_btn, "AXPress")
                        finally:
                            self.cf.CFRelease(remove_btn)
                        wait_btn = time.monotonic() + 1.5
                        while time.monotonic() < wait_btn:
                            folders_btn = self._find_folders_button(win)
                            if folders_btn is not None:
                                break
                            time.sleep(0.05)

                if folders_btn is None:
                    return False, "folders_button_not_found"

                try:
                    menu_el, items = self._open_folders_menu_items(win, folders_btn)
                    if menu_el is None:
                        return False, "folders_menu_did_not_open"
                    try:
                        matched_item: int | None = None
                        name_matches: list[int] = []
                        available: list[str] = []
                        for item in items:
                            texts = self._collect_texts(item, max_depth=2)
                            for cand in texts:
                                if cand and cand not in available:
                                    available.append(cand)
                                try:
                                    p = Path(cand).expanduser()
                                    if p.is_absolute() and p.resolve() == target_res:
                                        matched_item = item
                                        break
                                except OSError:
                                    pass
                                if cand == target_dir:
                                    matched_item = item
                                    break
                                if cand == target_name:
                                    name_matches.append(item)
                            if matched_item is not None:
                                break

                        if matched_item is None and len(name_matches) == 1:
                            matched_item = name_matches[0]

                        if matched_item is not None:
                            # The chip poll below is the judge; the AX return code is not.
                            self.perform_action(matched_item, "AXPress")
                            chip_deadline = time.monotonic() + 1.5
                            while time.monotonic() < chip_deadline:
                                if self._has_folder_chip(win, target_dir, target_name):
                                    return True, "attached"
                                time.sleep(0.05)
                            return True, "attached_unverified"

                        try:
                            self.perform_action(menu_el, "AXCancel")
                        except Exception:
                            pass
                        return False, "workspace_not_bookmarked_in_gemini:" + ",".join(available[:10])
                    finally:
                        for item in items:
                            self.cf.CFRelease(item)
                        self.cf.CFRelease(menu_el)
                finally:
                    self.cf.CFRelease(folders_btn)
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def rename_conversation(self, pid: int, current_title: str, new_title: str) -> tuple[bool, str]:
        """Attempt to rename a Gemini conversation via sidebar context menu."""
        if current_title == new_title:
            return True, current_title
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return False, current_title
            try:
                outline = self._ensure_sidebar_open(pid, win)
                if outline is None:
                    return False, current_title
                target_btn = None
                try:
                    def _scan(max_items: int | None, wanted: str) -> int | None:
                        btns = self._iter_sidebar_buttons(outline, max_items=max_items)
                        try:
                            exact = [
                                btn
                                for btn, parsed in btns
                                if parsed["title"] == wanted
                                or titles_equal(parsed["title"], wanted)
                            ]
                            ellipsis = [
                                btn
                                for btn, parsed in btns
                                if titles_ellipsis_match(parsed["title"], wanted)
                            ]
                            # A rename must never guess: one exact row, or exactly one
                            # truncated match when no exact row exists. For a truncated
                            # target the exact row is also an ellipsis match, so any second
                            # prefix row makes the choice ambiguous.
                            if wanted.endswith(("…", "...")) and len(ellipsis) > 1:
                                return None
                            chosen = exact[0] if len(exact) == 1 else None
                            if chosen is None and not exact and len(ellipsis) == 1:
                                chosen = ellipsis[0]
                            if chosen is not None:
                                self.cf.CFRetain(chosen)
                            return chosen
                        finally:
                            for btn, _ in btns:
                                self.cf.CFRelease(btn)

                    # Renaming almost always targets a recent chat; only fall back to the full
                    # 700+ row walk when the top of the sidebar does not contain it. When the
                    # fast window does contain one, still confirm against the full list: a
                    # duplicate beyond row 20 must make the rename ambiguous, not guessed.
                    target_btn = None
                    wanted = current_title
                    for _attempt in range(3):
                        wanted = self.get_window_title(pid) or current_title
                        target_btn = _scan(20, wanted)
                        if target_btn is not None:
                            confirmed = _scan(None, wanted)
                            same = confirmed is not None and self.cf.CFEqual(confirmed, target_btn)
                            if confirmed is not None:
                                self.cf.CFRelease(confirmed)
                            if not same:
                                self.cf.CFRelease(target_btn)
                                target_btn = None
                        else:
                            target_btn = _scan(None, wanted)
                        if target_btn is not None:
                            break
                        time.sleep(0.5)
                finally:
                    self.cf.CFRelease(outline)

                if os.environ.get("GD_RENAME_DEBUG"):
                    print(f"[rename] wanted={wanted!r} btn={target_btn}", file=sys.stderr)
                if target_btn is None:
                    return False, current_title

                def _open_ctx() -> None:
                    try:
                        self.perform_action(target_btn, "AXShowMenu")
                    except Exception:
                        pass
                    finally:
                        self.cf.CFRelease(target_btn)

                self.cf.CFRetain(target_btn)
                try:
                    threading.Thread(target=_open_ctx, daemon=True).start()
                    rename_item = None
                    menu_el = None
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        menu_el = self._find_element(
                            target_btn,
                            lambda _el, r: r == "AXMenu",
                            skip_outline=False,
                            max_depth=4,
                        )
                        if menu_el is None:
                            menu_el = self._find_element(win, lambda _el, r: r == "AXMenu", skip_outline=False, max_depth=10)
                        if menu_el is not None:
                            rename_item = self._find_element(
                                menu_el,
                                lambda el, r: r == "AXMenuItem" and self._get_str(el, "AXTitle").strip().lower() in ("重命名", "rename", "重命名…", "rename…"),
                                skip_outline=False,
                                max_depth=4,
                            )
                            if rename_item is not None:
                                break
                            self.cf.CFRelease(menu_el)
                            menu_el = None
                        time.sleep(0.05)

                    if os.environ.get("GD_RENAME_DEBUG"):
                        print(f"[rename] menu={menu_el} item={rename_item}", file=sys.stderr)
                    if rename_item is None:
                        if menu_el is not None:
                            try:
                                self.perform_action(menu_el, "AXCancel")
                            except Exception:
                                pass
                            self.cf.CFRelease(menu_el)
                        return False, current_title

                    try:
                        # The rename dialog poll below is the judge, not the AX return code.
                        self.perform_action(rename_item, "AXPress")
                    finally:
                        self.cf.CFRelease(rename_item)
                        if menu_el is not None:
                            self.cf.CFRelease(menu_el)
                finally:
                    self.cf.CFRelease(target_btn)

                # Wait for rename sheet/dialog and submit new title
                dlg_deadline = time.monotonic() + 1.5
                renamed = False
                while time.monotonic() < dlg_deadline:
                    # Check AXSheets on win or any AXDialog window
                    containers: list[int] = []
                    sheets = self._copy_attr(win, "AXSheets")
                    if sheets and self.cf.CFGetTypeID(sheets) == self.cf.CFArrayGetTypeID():
                        for i in range(int(self.cf.CFArrayGetCount(sheets))):
                            s = int(self.cf.CFArrayGetValueAtIndex(sheets, i))
                            self.cf.CFRetain(s)
                            containers.append(s)
                    if sheets:
                        self.cf.CFRelease(sheets)
                    wins_ref = self._copy_attr(app_el, "AXWindows")
                    if wins_ref and self.cf.CFGetTypeID(wins_ref) == self.cf.CFArrayGetTypeID():
                        for i in range(int(self.cf.CFArrayGetCount(wins_ref))):
                            w = int(self.cf.CFArrayGetValueAtIndex(wins_ref, i))
                            if w != win and self._get_str(w, "AXTitle").strip() in ("重命名此对话", "重命名此任务", "Rename this chat", "Rename this task"):
                                self.cf.CFRetain(w)
                                containers.append(w)
                    if wins_ref:
                        self.cf.CFRelease(wins_ref)

                    # Also check if inline textfield appeared inside sidebar
                    if not containers:
                        containers.append(win)
                        self.cf.CFRetain(win)

                    try:
                        for c in containers:
                            tf = self._find_element(
                                c,
                                lambda el, r: r == "AXTextField" and self._get_str(el, "AXIdentifier") not in ("settings_search_field", "gemini_search_text_field"),
                                skip_outline=False,
                                max_depth=14,
                            )
                            if tf is not None:
                                if os.environ.get("GD_RENAME_DEBUG"):
                                    print(
                                        f"[rename] field={tf} container={c} "
                                        f"role={self._get_str(tf, 'AXRole')!r} "
                                        f"ident={self._get_str(tf, 'AXIdentifier')!r} "
                                        f"title={self._get_str(tf, 'AXTitle')!r} "
                                        f"desc={self._get_str(tf, 'AXDescription')!r}",
                                        file=sys.stderr,
                                    )
                                try:
                                    self.ax.AXUIElementSetAttributeValue(tf, self._attr("AXFocused"), self._k_true)
                                    cf_t = self._cfstr(new_title)
                                    try:
                                        self.ax.AXUIElementSetAttributeValue(tf, self._attr("AXValue"), cf_t)
                                    finally:
                                        self.cf.CFRelease(cf_t)
                                finally:
                                    self.cf.CFRelease(tf)
                                ok_btn = self._find_element(
                                    c,
                                    lambda el, r: (
                                        r == "AXButton"
                                        and (
                                            self._get_str(el, "AXIdentifier").strip() == "action-button-1"
                                            or self._get_str(el, "AXTitle").strip() in ("确认", "确定", "保存", "Confirm", "OK", "Save")
                                            or self._get_str(el, "AXDescription").strip() in ("确认", "确定", "保存", "Confirm", "OK", "Save")
                                        )
                                    ),
                                    skip_outline=False,
                                    max_depth=14,
                                )
                                if os.environ.get("GD_RENAME_DEBUG"):
                                    print(
                                        f"[rename] ok_btn={ok_btn} "
                                        f"role={self._get_str(ok_btn, 'AXRole')!r} "
                                        f"ident={self._get_str(ok_btn, 'AXIdentifier')!r} "
                                        f"title={self._get_str(ok_btn, 'AXTitle')!r} "
                                        f"desc={self._get_str(ok_btn, 'AXDescription')!r}",
                                        file=sys.stderr,
                                    )
                                if ok_btn is not None:
                                    try:
                                        self.perform_action(ok_btn, "AXPress")
                                        renamed = True
                                    finally:
                                        self.cf.CFRelease(ok_btn)
                                break
                    finally:
                        for c in containers:
                            self.cf.CFRelease(c)
                    if renamed:
                        break
                    time.sleep(0.08)

                if os.environ.get("GD_RENAME_DEBUG"):
                    print(f"[rename] renamed={renamed}", file=sys.stderr)
                if renamed:
                    # The editor commits asynchronously and Gemini may still be finishing a
                    # title rewrite; 6s produced false negatives that later became the new
                    # title anyway. Allow up to 10s and only judge by the observed title.
                    wait_end = time.monotonic() + 10.0
                    while time.monotonic() < wait_end:
                        cur = self.get_window_title(pid)
                        if cur == new_title:
                            return True, new_title
                        time.sleep(0.15)
                actual = self.get_window_title(pid) or current_title
                return actual == new_title, actual
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def get_selected_model(self, pid: int) -> str | None:
        """Read the model currently selected in the Gemini composer selector."""
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return None
            try:
                btn = self._find_element(
                    win,
                    lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "tab_stop_model_selector",
                    skip_outline=True,
                    max_depth=16,
                )
                if btn is None:
                    return None
                try:
                    return parse_model_label(self._get_str(btn, "AXDescription"))
                finally:
                    self.cf.CFRelease(btn)
            finally:
                self.cf.CFRelease(win)
        finally:
            self.cf.CFRelease(app_el)

    def _is_thinking_summary_heading(self, el: int, ident: str) -> bool:
        """Detect non-expandable thinking summary headings that precede an assistant reply body."""
        if ident:
            return False
        parent = self._copy_attr(el, "AXParent")
        if not parent:
            return False
        try:
            sibs = self._copy_attr(parent, "AXChildren")
            if not sibs:
                return False
            try:
                if self.cf.CFGetTypeID(sibs) != self.cf.CFArrayGetTypeID():
                    return False
                count = int(self.cf.CFArrayGetCount(sibs))
                if count < 2:
                    return False
                has_body_sibling = False
                for i in range(count):
                    sib = self.cf.CFArrayGetValueAtIndex(sibs, i)
                    if not sib or self.cf.CFEqual(sib, el):
                        continue
                    s_role = self._get_str(sib, "AXRole")
                    if s_role == "AXStaticText":
                        has_body_sibling = True
                        break
                    if s_role == "AXButton":
                        s_ident = self._get_str(sib, "AXIdentifier")
                        if s_ident == "copy-button-copy-button" or s_ident.startswith("code-widget-"):
                            has_body_sibling = True
                            break
                return has_body_sibling
            finally:
                self.cf.CFRelease(sibs)
        finally:
            self.cf.CFRelease(parent)

    def poll_conversation(self, pid: int) -> dict[str, Any]:
        app_el = self._app_el(pid)
        try:
            win = self._find_main_window(app_el)
            if not win:
                return {
                    "has_window": False,
                    "window_title": None,
                    "busy": False,
                    "confirmation_card": None,
                    "has_copy_button": False,
                    "chunks": [],
                    "text": "",
                    "truncated": False,
                }
            win_title = normalize_window_title(self._get_str(win, "AXTitle"))
            busy = False
            has_copy = False
            confirmation_card: str | None = None
            chunks: list[str] = []
            pruned = ("AXTextArea", "AXTextField", "AXSearchField", "AXMenuBar", "AXToolbar")

            def _visit(el: int, role: str) -> bool:
                nonlocal busy, has_copy, confirmation_card
                if role in pruned:
                    return False
                ident = self._get_str(el, "AXIdentifier")
                desc = self._get_str(el, "AXDescription")
                title = self._get_str(el, "AXTitle")

                if ident:
                    if ident in ("stop_button", "AGENT_WORK_PANE_STOP_BUTTON"):
                        busy = True
                    for cid in CONFIRMATION_CARD_IDS:
                        if cid in ident:
                            confirmation_card = cid
                            break

                if role == "AXGroup" and not confirmation_card:
                    flat_desc = desc.strip()
                    # Start-anchored: a reply that merely discusses the phrase must not turn
                    # into an exit-code-3 confirmation request.
                    if len(flat_desc) <= 300 and any(
                        flat_desc.startswith(marker) for marker in CLARIFYING_CARD_MARKERS
                    ):
                        confirmation_card = "clarifying_questions"

                if role == "AXButton" and not busy and self._is_stop_element(el, role):
                    busy = True
                    return False

                extract_text = False
                if role == "AXButton":
                    desc_l = desc.strip().lower()
                    title_l = title.strip().lower()
                    if ident == "copy-button" or desc_l in ("拷贝", "copy", "copy response") or title_l in ("拷贝", "copy", "copy response"):
                        has_copy = True
                    elif ident == "copy-button-copy-button" or ident.startswith("code-widget-"):
                        extract_text = True
                elif role == "AXHeading":
                    if not self._is_thinking_summary_heading(el, ident):
                        extract_text = True
                elif role in ("AXStaticText", "AXWebArea"):
                    extract_text = True
                elif role == "AXGroup":
                    if is_generating_status(self._get_str(el, "AXValue")):
                        busy = True

                if extract_text:
                    ax_val = self._get_str(el, "AXValue")
                    if any(p in desc for p in SENTINEL_PREFIXES) or (desc and len(desc) > len(ax_val)):
                        val = desc
                    else:
                        val = ax_val or desc or title
                    val_s = (val or "").strip()
                    # The welcome greeting only exists in an empty chat. Once there is any
                    # transcript chunk, a stop button, or a copy button, identical text is
                    # the reply itself (audits quote these strings) and must be kept.
                    allow_greeting = (
                        win_title in NEW_CHAT_TITLES
                        and not chunks
                        and not busy
                        and not has_copy
                    )
                    if not is_chrome_text(val_s, allow_greeting=allow_greeting):
                        if is_generating_status(val_s):
                            busy = True
                        if not chunks or chunks[-1] != val_s:
                            chunks.append(val_s)
                return False

            try:
                truncated = self._walk(win, _visit, skip_outline=True, prune_roles=pruned)
                if truncated and not busy and not confirmation_card:
                    # Long conversations spend the whole node budget on history before the
                    # newest reply is reached. Retry once with a larger budget instead of
                    # returning a silently truncated transcript. When the first pass already
                    # found a stop button or a confirmation card, the tail is irrelevant and
                    # the rescan would only hold the UI lock longer.
                    busy = False
                    has_copy = False
                    confirmation_card = None
                    chunks.clear()
                    truncated = self._walk(
                        win,
                        _visit,
                        skip_outline=True,
                        prune_roles=pruned,
                        max_nodes=max(self._MAX_NODES * 5, 20000),
                    )
            finally:
                self.cf.CFRelease(win)

            return {
                "has_window": True,
                "window_title": win_title,
                "busy": busy,
                "confirmation_card": confirmation_card,
                "has_copy_button": has_copy,
                "chunks": chunks,
                "text": "\n".join(chunks),
                "truncated": truncated,
            }
        finally:
            self.cf.CFRelease(app_el)

    def wait_for_chat_title(self, pid: int, timeout_s: float = 3.0) -> str:
        """Return the first real auto-generated title, or "" if Gemini has not named the chat yet."""
        deadline = time.monotonic() + max(0.2, timeout_s)
        title = ""
        while time.monotonic() < deadline:
            title = self.get_window_title(pid) or ""
            if title and title not in NEW_CHAT_TITLES:
                return title
            time.sleep(0.1)
        return "" if title in NEW_CHAT_TITLES else title

    def prepare_new_task_conversation(
        self,
        pid: int,
        workspace_path: str | None = None,
        workspace_required: bool = True,
    ) -> tuple[bool, str]:
        """Open a fresh empty Task conversation and attach optional workspace (~0.4s, zero turns sent)."""
        # Creating a chat always presses UI, and a hidden app is refused by the safe-to-show
        # preflight anyway: refuse before restoring anything. A visible app with a closed
        # window is restored first (ask --create and open already behave this way).
        if self.is_hidden(pid):
            return False, "app_hidden"
        ok_win, _ = self.ensure_main_window_silent(pid)
        if not ok_win:
            return False, "no_main_window"
        ok_safe, safe_reason = self._assert_safe_to_show_window(pid)
        if not ok_safe:
            return False, safe_reason
        if not self.press_new_chat(pid):
            return False, "new_chat_failed"
        if not self.ensure_task_mode(pid):
            return False, "switch_task_mode_failed"
        if workspace_path:
            ok_ws, ws_reason = self.attach_workspace_folder(
                pid, workspace_path, allow_default_removal=True
            )
            if not ok_ws:
                if workspace_required:
                    return False, ws_reason
                print(
                    f"gemini-desktop: warning: workspace '{workspace_path}' not attached: "
                    f"{ws_reason}; continuing without it",
                    file=sys.stderr,
                )
            elif ws_reason == "attached_unverified":
                print(
                    f"gemini-desktop: warning: workspace '{workspace_path}' attach could not be "
                    "verified from the UI; continuing",
                    file=sys.stderr,
                )
        return True, "ready"

    def create_task_conversation(
        self,
        pid: int,
        target_title: str,
        init_prompt: str,
        workspace_path: str | None = None,
        workspace_required: bool = True,
        wait_s: float = 35.0,
        rename: bool = True,
        wait_for_reply: bool = True,
        title_settle: float = 6.0,
    ) -> tuple[bool, str, str]:
        """Create a fresh Gemini Task conversation, bind optional workspace, send init prompt, and return actual title.

        Gemini rewrites an auto-generated title after the first message (measured 2.7-5.0s
        after the first title appears). Rather than sleeping a fixed extra window, this
        tracks the last title change and only keeps waiting while the title is still fresh,
        so a reply that takes longer than title_settle costs nothing extra.
        """
        ok_prep, prep_reason = self.prepare_new_task_conversation(
            pid,
            workspace_path=workspace_path,
            workspace_required=workspace_required,
        )
        if not ok_prep:
            return False, prep_reason, ""

        watcher = DiagnosticLogWatcher()
        watcher.snapshot()
        ok_sub, sub_reason = self.write_prompt_and_submit(pid, init_prompt)
        if not ok_sub:
            return False, sub_reason, ""

        if not wait_for_reply:
            # Fast path for async dispatch: return as soon as Gemini assigns any real title.
            # With rename it is renamed immediately instead of waiting for the reply to
            # settle; Gemini may still rewrite the title later, so the caller keeps aliases
            # and task-marker probing as a fallback.
            title = self.wait_for_chat_title(pid, timeout_s=min(max(2.0, wait_s), 6.0))
            if not title:
                return True, "", "auto_title_pending"
            if not rename:
                return True, title, "auto_titled"
            ok_ren, final_title = self.rename_conversation(pid, title, target_title)
            return True, final_title, ("renamed" if ok_ren else "auto_titled")

        deadline = time.monotonic() + max(10.0, wait_s) + title_settle
        saw_done = False
        settled_since: float | None = None
        actual_title = ""
        last_reply = ""
        title_changed_at = time.monotonic()
        while time.monotonic() < deadline:
            s_start, s_done = watcher.read_updates()
            if s_done:
                saw_done = True
            poll = self.poll_conversation(pid)
            if poll.get("confirmation_card"):
                return False, "init_requires_confirmation", str(poll.get("text") or "")
            title_now = poll.get("window_title") or ""
            if title_now and title_now != actual_title:
                actual_title = title_now
                title_changed_at = time.monotonic()
            last_reply = str(poll.get("text") or "")
            busy = bool(poll.get("busy"))
            if not busy and (saw_done or poll.get("has_copy_button")) and actual_title not in NEW_CHAT_TITLES:
                if settled_since is None:
                    settled_since = time.monotonic()
                elif (
                    time.monotonic() - settled_since >= 1.0
                    and time.monotonic() - title_changed_at >= title_settle
                ):
                    break
            else:
                settled_since = None
            time.sleep(0.3)

        if not actual_title or actual_title in NEW_CHAT_TITLES:
            actual_title = self.get_window_title(pid) or ""
        if not actual_title or actual_title in NEW_CHAT_TITLES:
            return False, "auto_title_not_generated", last_reply

        if not rename:
            return True, actual_title, "auto_titled"

        # Gemini may have rewritten the title once more while the reply settled; use the
        # live title so the sidebar scan targets the row that actually exists now.
        live_title = self.get_window_title(pid) or actual_title
        ok_ren, final_title = self.rename_conversation(pid, live_title, target_title)
        return True, final_title, ("renamed" if ok_ren else "auto_titled")


class DiagnosticLogWatcher:
    """Incrementally tails Gemini diagnostic*.log files across rotations."""

    def __init__(self, log_dir: Path | None = None) -> None:
        self.log_dir = log_dir or (Path.home() / "Library/Caches/com.google.GeminiMacOS/Logs")
        self.current_log: Path | None = None
        self.offset: int = 0
        self.tail_buf: str = ""
        self.saw_start: bool = False
        self.saw_recent_activity: bool = False

    def _newest_log(self) -> Path | None:
        if not self.log_dir.is_dir():
            return None
        candidates: list[tuple[int, str, Path]] = []
        for entry in self.log_dir.glob("diagnostic*.log"):
            try:
                st = entry.stat()
            except OSError:
                continue
            if entry.is_file():
                candidates.append((st.st_mtime_ns, entry.name, entry))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1]))
        return candidates[-1][2]

    def snapshot(self) -> None:
        newest = self._newest_log()
        self.current_log = newest
        self.offset = 0
        self.tail_buf = ""
        self.saw_start = False
        self.saw_recent_activity = False
        if newest is not None:
            try:
                self.offset = newest.stat().st_size
            except OSError:
                self.offset = 0

    def read_updates(self) -> tuple[bool, bool]:
        if not self.log_dir.is_dir():
            return False, False
        newest = self._newest_log()
        chunks: list[str] = []
        if self.current_log is not None and newest is not None and newest != self.current_log:
            try:
                sz = self.current_log.stat().st_size
                if sz > self.offset:
                    with self.current_log.open("rb") as fh:
                        fh.seek(self.offset)
                        chunks.append(fh.read(sz - self.offset).decode("utf-8", errors="replace"))
            except OSError:
                pass
            self.current_log = newest
            self.offset = 0
        elif self.current_log is None and newest is not None:
            self.current_log = newest
            self.offset = 0

        if self.current_log is not None:
            try:
                sz = self.current_log.stat().st_size
                if sz < self.offset:
                    self.offset = 0
                    self.tail_buf = ""
                if sz > self.offset:
                    with self.current_log.open("rb") as fh:
                        fh.seek(self.offset)
                        raw = fh.read(sz - self.offset)
                    self.offset += len(raw)
                    chunks.append(raw.decode("utf-8", errors="replace"))
            except OSError:
                pass

        if not chunks:
            self.saw_recent_activity = False
            return self.saw_start, False

        combined = self.tail_buf + "".join(chunks)
        for m in DIAGNOSTIC_START_MARKERS:
            if m in combined:
                self.saw_start = True
                break
        last_done = max((combined.rfind(m) for m in DIAGNOSTIC_DONE_MARKERS), default=-1)
        last_act = max((combined.rfind(m) for m in DIAGNOSTIC_ACTIVITY_MARKERS), default=-1)
        saw_done = last_done != -1 and last_done > last_act
        self.saw_recent_activity = last_act > last_done
        if saw_done or combined.endswith("\n"):
            self.tail_buf = ""
        else:
            nl = combined.rfind("\n")
            self.tail_buf = (combined[nl + 1:] if nl != -1 else combined)[-256:]
        return self.saw_start, saw_done
