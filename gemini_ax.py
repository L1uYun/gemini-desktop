#!/usr/bin/python3
"""macOS Accessibility (AXUIElement) and diagnostic-log driver for Gemini.app.

Derived from xsj0413abc-ui/t3-gemini-bridge (MIT License), decoupled from T3 Code
for standalone CLI and general agent usage.
Python 3.9+ standard library only (zero external pip dependencies).
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import ctypes.util
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Iterator, TypeVar

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from gemini_protocol import (  # noqa: E402, F401
    AddressingPolicy,
    CHROME_TEXTS,
    MENU_ACTION_ITEMS,
    NEW_CHAT_TITLES,
    SENTINEL_PREFIXES,
    SIDEBAR_STATIC_LABELS,
    TitleHit,
    TitleMatch,
    classify_title_hits,
    ellipsis_stem,
    is_chrome_text,
    is_generating_status,
    normalize_title_text,
    normalize_window_title,
    parse_model_label,
    parse_sidebar_row_label,
    strip_search_time_suffix,
    titles_match,
)

T = TypeVar("T")

SIDEBAR_POLICY = AddressingPolicy("sidebar", fast_rows=80)
MENUBAR_POLICY = AddressingPolicy("menubar")
SEARCH_POLICY = AddressingPolicy("search", allow_stem_exact=True)

CONFIRMATION_CARD_IDS = (
    "ActionCardRemyConfirmationCard",
    "ActionCardRemyElicitationCard",
    "AgentWaitingForInputRow",
    "InlineConfirmationSlotView",
    "tab_stop_Continue",
)

CLARIFYING_CARD_MARKERS = ("Clarifying questions", "澄清问题")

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

_POLL_PRUNED_ROLES = ("AXTextArea", "AXTextField", "AXSearchField", "AXMenuBar", "AXToolbar")

_NS_CACHE: dict[str, Any] = {}
_FRAMEWORKS: tuple[Any, Any, Any] | None = None


def _ax_best_effort(fn: Callable[[], T], default: T = None) -> T:  # type: ignore[assignment]
    """Boundary guard for macOS ctypes / Accessibility / AppKit calls that may fail benignly."""
    try:
        return fn()
    except Exception:
        return default


def _ns_objc() -> dict[str, Any]:
    if not _NS_CACHE:
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "libobjc.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        vp = ctypes.c_void_p
        _NS_CACHE["send_ptr"] = ctypes.CFUNCTYPE(vp, vp, vp)(("objc_msgSend", objc))
        _NS_CACHE["send_int"] = ctypes.CFUNCTYPE(ctypes.c_int, vp, vp)(("objc_msgSend", objc))
        # activateWithOptions: takes NSUInteger; c_bool would coerce 3 to 1 and drop IgnoringOtherApps.
        _NS_CACHE["send_bool_ulong"] = ctypes.CFUNCTYPE(ctypes.c_bool, vp, vp, ctypes.c_ulong)(
            ("objc_msgSend", objc)
        )
        _NS_CACHE["send_ptr_int"] = ctypes.CFUNCTYPE(vp, vp, vp, ctypes.c_int)(
            ("objc_msgSend", objc)
        )
        _NS_CACHE["ws"] = _NS_CACHE["send_ptr"](
            objc.objc_getClass(b"NSWorkspace"), objc.sel_registerName(b"sharedWorkspace")
        )
        _NS_CACHE["cls_running"] = objc.objc_getClass(b"NSRunningApplication")
        for key, sel in (
            ("sel_front", b"frontmostApplication"),
            ("sel_pid", b"processIdentifier"),
            ("sel_by_pid", b"runningApplicationWithProcessIdentifier:"),
            ("sel_activate", b"activateWithOptions:"),
            ("sel_bundle_id", b"bundleIdentifier"),
        ):
            _NS_CACHE[key] = objc.sel_registerName(sel)
    return _NS_CACHE


def front_pid() -> int | None:
    """Frontmost application PID via NSWorkspace, in-process."""
    def _read() -> int | None:
        c = _ns_objc()
        app = c["send_ptr"](c["ws"], c["sel_front"])
        return int(c["send_int"](app, c["sel_pid"])) if app else None
    return _ax_best_effort(_read, None)


class _ProcessSerialNumber(ctypes.Structure):
    _fields_ = [("high", ctypes.c_uint32), ("low", ctypes.c_uint32)]


def _force_front_pid(pid: int) -> bool:
    """SkyLight front-process call for when cooperative activation refuses on macOS 14+."""
    def _call() -> bool:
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
    return _ax_best_effort(_call, False)


def _cfstr_to_py(cf: Any, ref: int) -> str:
    """Decode a CFString reference to Python ("" when it is not a string)."""
    if cf.CFGetTypeID(ref) != cf.CFStringGetTypeID():
        return ""
    length = int(cf.CFStringGetLength(ref))
    cap = max(64, int(cf.CFStringGetMaximumSizeForEncoding(length, 0x08000100)) + 1)
    buf = ctypes.create_string_buffer(cap)
    if not cf.CFStringGetCString(ref, buf, cap, 0x08000100):
        return ""
    return buf.value.decode("utf-8", errors="replace")


def _bundle_id_for_pid(pid: int) -> str | None:
    """Bundle identifier of a running app, read in-process."""
    def _read() -> str | None:
        c = _ns_objc()
        app = c["send_ptr_int"](c["cls_running"], c["sel_by_pid"], int(pid))
        raw = c["send_ptr"](app, c["sel_bundle_id"]) if app else None
        if not raw:
            return None
        cf, _, _ = _load_frameworks()
        return _cfstr_to_py(cf, int(raw)) or None
    return _ax_best_effort(_read, None)


def activate_pid(pid: int, settle_s: float = 0.25) -> bool:
    """Bring one application forward and verify it actually became frontmost."""
    pid = int(pid)

    def _wait_front(seconds: float) -> bool:
        deadline = time.monotonic() + max(0.02, seconds)
        while time.monotonic() < deadline:
            if front_pid() == pid:
                return True
            time.sleep(0.01)
        return False

    def _coop_activate() -> None:
        c = _ns_objc()
        app = c["send_ptr_int"](c["cls_running"], c["sel_by_pid"], pid)
        if app:
            c["send_bool_ulong"](app, c["sel_activate"], 3)

    bundle_id = _bundle_id_for_pid(pid)
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        _ax_best_effort(_coop_activate)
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


def _bind_sigs(lib: Any, specs: tuple[tuple[str, list[Any] | None, Any], ...]) -> None:
    for name, argtypes, restype in specs:
        fn = getattr(lib, name)
        if argtypes is not None:
            fn.argtypes = argtypes
        if restype is not None:
            fn.restype = restype


def _load_frameworks() -> tuple[Any, Any, Any]:
    global _FRAMEWORKS
    if _FRAMEWORKS is not None:
        return _FRAMEWORKS
    vp = ctypes.c_void_p
    pvp = ctypes.POINTER(vp)
    cf = ctypes.cdll.LoadLibrary(
        ctypes.util.find_library("CoreFoundation")
        or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    ax = ctypes.cdll.LoadLibrary(
        ctypes.util.find_library("ApplicationServices")
        or "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    )
    try:
        cg = ctypes.cdll.LoadLibrary(
            ctypes.util.find_library("CoreGraphics")
            or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
    except OSError:
        cg = None

    _bind_sigs(cf, (
        ("CFStringCreateWithCString", [vp, ctypes.c_char_p, ctypes.c_uint32], vp),
        ("CFStringGetLength", [vp], ctypes.c_long),
        ("CFStringGetMaximumSizeForEncoding", [ctypes.c_long, ctypes.c_uint32], ctypes.c_long),
        ("CFStringGetCString", [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32], ctypes.c_bool),
        ("CFGetTypeID", [vp], ctypes.c_ulong),
        ("CFEqual", [vp, vp], ctypes.c_bool),
        ("CFStringGetTypeID", None, ctypes.c_ulong),
        ("CFArrayGetTypeID", None, ctypes.c_ulong),
        ("CFArrayGetCount", [vp], ctypes.c_long),
        ("CFArrayGetValueAtIndex", [vp, ctypes.c_long], vp),
        ("CFBooleanGetTypeID", None, ctypes.c_ulong),
        ("CFBooleanGetValue", [vp], ctypes.c_bool),
        ("CFDictionaryGetTypeID", None, ctypes.c_ulong),
        ("CFDictionaryGetValue", [vp, vp], vp),
        ("CFNumberGetTypeID", None, ctypes.c_ulong),
        ("CFNumberGetValue", [vp, ctypes.c_int, vp], ctypes.c_bool),
        ("CFRetain", [vp], vp),
        ("CFRelease", [vp], None),
    ))
    _bind_sigs(ax, (
        ("AXIsProcessTrusted", None, ctypes.c_bool),
        ("AXUIElementCreateApplication", [ctypes.c_int32], vp),
        ("AXUIElementSetMessagingTimeout", [vp, ctypes.c_float], ctypes.c_int32),
        ("AXUIElementCopyAttributeValue", [vp, vp, pvp], ctypes.c_int32),
        ("AXUIElementSetAttributeValue", [vp, vp, vp], ctypes.c_int32),
        ("AXUIElementCopyActionNames", [vp, pvp], ctypes.c_int32),
        ("AXUIElementPerformAction", [vp, vp], ctypes.c_int32),
    ))
    if cg is not None and hasattr(cg, "CGSessionCopyCurrentDictionary"):
        cg.CGSessionCopyCurrentDictionary.argtypes = []
        cg.CGSessionCopyCurrentDictionary.restype = vp

    _FRAMEWORKS = (cf, ax, cg)
    return _FRAMEWORKS


def is_ax_trusted() -> bool:
    if sys.platform != "darwin":
        return False
    return _ax_best_effort(lambda: bool(_load_frameworks()[1].AXIsProcessTrusted()), False)


def is_screen_locked() -> bool:
    if sys.platform != "darwin":
        return False

    def _check() -> bool:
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
                    if cf.CFNumberGetValue(val, 9, ctypes.byref(num)):  # kCFNumberIntType
                        return num.value != 0
                return False
            finally:
                cf.CFRelease(k)
        finally:
            cf.CFRelease(d)

    return _ax_best_effort(_check, False)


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
            best_p2 = idx if best_p2 is None else best_p2
        elif sub != "AXDialog" and title:
            best_p3 = idx if best_p3 is None else best_p3
        elif sub == "AXStandardWindow" and best_p4 is None:
            best_p4 = idx
    return best_p2 if best_p2 is not None else (best_p3 if best_p3 is not None else best_p4)


@dataclass
class _PollState:
    win_title: str
    busy: bool = False
    has_copy: bool = False
    confirmation_card: str | None = None
    chunks: list[str] = field(default_factory=list)


class MacOSAXBridge:
    """Thread-safe CoreFoundation/ApplicationServices AX wrapper for Gemini.app."""

    _K_CF_STRING_UTF8 = 0x08000100
    _MAX_NODES = 4000
    _MAX_DEPTH = 24
    _singleton: "MacOSAXBridge | None" = None

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("macos_only")
        self.cf, self.ax, _ = _load_frameworks()
        self._attrs = {
            name: self._cfstr(name)
            for name in (
                "AXWindows", "AXChildren", "AXRows", "AXRole", "AXSubrole",
                "AXIdentifier", "AXDescription", "AXTitle", "AXValue",
                "AXFocused", "AXEnabled", "AXSelected", "AXFrontmost",
                "AXHidden", "AXMenuBar", "AXSheets", "AXPress", "AXCancel", "AXShowMenu",
            )
        }
        self._k_true = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanTrue").value
        self._k_false = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanFalse").value

    @classmethod
    def get_instance(cls) -> "MacOSAXBridge | None":
        if sys.platform != "darwin":
            return None
        if cls._singleton is None:
            cls._singleton = _ax_best_effort(cls, None)
        return cls._singleton

    # --- Low-level CF / AX helpers ---

    def _cfstr(self, text: str) -> int:
        ref = self.cf.CFStringCreateWithCString(None, text.encode("utf-8"), self._K_CF_STRING_UTF8)
        if not ref:
            raise RuntimeError("CFStringCreateWithCString_failed")
        return int(ref)

    def _attr(self, name: str) -> int:
        ref = self._attrs.get(name)
        if ref is None:
            ref = self._cfstr(name)
            self._attrs[name] = ref
        return ref

    @contextmanager
    def _cf_scope(self, ref: int | None) -> Iterator[int | None]:
        try:
            yield ref
        finally:
            if ref:
                self.cf.CFRelease(ref)

    @contextmanager
    def _app_window(self, pid: int) -> Iterator[tuple[int, int | None]]:
        app_el = self._app_el(pid)
        win: int | None = None
        try:
            win = self._find_main_window(app_el)
            yield app_el, win
        finally:
            if win:
                self.cf.CFRelease(win)
            self.cf.CFRelease(app_el)

    def _release_all(self, refs: Iterable[int]) -> None:
        for ref in refs:
            if ref:
                self.cf.CFRelease(ref)

    def _cf_array(self, ref: int | None, limit: int | None = None) -> list[int]:
        if not ref or self.cf.CFGetTypeID(ref) != self.cf.CFArrayGetTypeID():
            return []
        cnt = int(self.cf.CFArrayGetCount(ref))
        if limit is not None:
            cnt = min(cnt, limit)
        return [int(self.cf.CFArrayGetValueAtIndex(ref, i)) for i in range(cnt)]

    def _copy_attr(self, el: int, name: str) -> int | None:
        out = ctypes.c_void_p()
        err = int(self.ax.AXUIElementCopyAttributeValue(el, self._attr(name), ctypes.byref(out)))
        return int(out.value) if err == 0 and out.value else None

    def _set_str_attr(self, el: int, name: str, value: str) -> int:
        with self._cf_scope(self._cfstr(value)) as cf_val:
            return int(self.ax.AXUIElementSetAttributeValue(el, self._attr(name), cf_val))

    def _get_str(self, el: int, name: str) -> str:
        with self._cf_scope(self._copy_attr(el, name)) as ref:
            return _cfstr_to_py(self.cf, ref) if ref else ""

    def _get_bool(self, el: int, name: str, default: bool = False) -> bool:
        with self._cf_scope(self._copy_attr(el, name)) as ref:
            if ref and self.cf.CFGetTypeID(ref) == self.cf.CFBooleanGetTypeID():
                return bool(self.cf.CFBooleanGetValue(ref))
            return default

    def _get_actions(self, el: int) -> list[str]:
        out = ctypes.c_void_p()
        err = int(self.ax.AXUIElementCopyActionNames(el, ctypes.byref(out)))
        if err != 0 or not out.value:
            return []
        with self._cf_scope(int(out.value)) as arr:
            str_tid = self.cf.CFStringGetTypeID()
            actions: list[str] = []
            for item in self._cf_array(arr):
                if self.cf.CFGetTypeID(item) == str_tid:
                    val = _cfstr_to_py(self.cf, item)
                    if val:
                        actions.append(val)
            return actions

    def perform_action(self, el: int, action: str = "AXPress") -> int:
        return int(self.ax.AXUIElementPerformAction(el, self._attr(action)))

    def _try_action(self, el: int, action: str = "AXPress") -> None:
        _ax_best_effort(lambda: self.perform_action(el, action))

    def _app_el(self, pid: int, timeout_s: float = 1.5) -> int:
        app_el = int(self.ax.AXUIElementCreateApplication(int(pid)))
        self.ax.AXUIElementSetMessagingTimeout(app_el, float(timeout_s))
        return app_el

    def _is_minichat_window(self, win_el: int) -> bool:
        if self._get_str(win_el, "AXSubrole") == "AXSystemDialog":
            return True
        ident = self._get_str(win_el, "AXIdentifier").lower()
        title = self._get_str(win_el, "AXTitle").lower()
        return "minichat" in ident or "mini chat" in title or "迷你对话" in title

    def _find_main_window(self, app_el: int) -> int | None:
        with self._cf_scope(self._copy_attr(app_el, "AXWindows")) as wins_ref:
            win_handles = self._cf_array(wins_ref)
            if not win_handles:
                return None
            candidates = [
                {
                    "role": self._get_str(w, "AXRole"),
                    "subrole": self._get_str(w, "AXSubrole"),
                    "title": self._get_str(w, "AXTitle"),
                    "is_minichat": self._is_minichat_window(w),
                }
                for w in win_handles
            ]
            chosen_idx = pick_main_window_index(candidates)
            if chosen_idx is None:
                return None
            w = win_handles[chosen_idx]
            self.cf.CFRetain(w)
            return w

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
        """Walk the AX tree depth-first; return True when the node budget ran out."""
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
            if (skip_outline and role == "AXOutline") or role in prune_roles:
                return False
            if visitor(el, role):
                return True
            ch_ref = self._copy_attr(el, "AXChildren")
            if ch_ref:
                try:
                    if self.cf.CFGetTypeID(ch_ref) == arr_tid:
                        for idx in range(int(self.cf.CFArrayGetCount(ch_ref))):
                            if visited >= node_limit:
                                truncated = True
                                break
                            if _rec(int(self.cf.CFArrayGetValueAtIndex(ch_ref, idx)), depth + 1):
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

    # --- Window & visibility helpers ---

    def is_hidden(self, pid: int) -> bool:
        with self._cf_scope(self._app_el(pid)) as app_el:
            return self._get_bool(app_el, "AXHidden", False)  # type: ignore[arg-type]

    def set_hidden(self, pid: int, hidden: bool) -> bool:
        with self._cf_scope(self._app_el(pid)) as app_el:
            flag = self._k_true if hidden else self._k_false
            return int(self.ax.AXUIElementSetAttributeValue(app_el, self._attr("AXHidden"), flag)) == 0

    def has_usable_main_window(self, pid: int) -> bool:
        with self._app_window(pid) as (_app_el, win):
            return win is not None

    def _assert_safe_to_show_window(self, pid: int) -> tuple[bool, str]:
        """Read-only preflight: refuse UI actions that would restore a hidden/closed window."""
        if self.is_hidden(pid):
            return False, "app_hidden"
        with self._cf_scope(self._app_el(pid)) as app_el:
            with self._cf_scope(self._copy_attr(app_el, "AXWindows")) as wins_ref:  # type: ignore[arg-type]
                for w in self._cf_array(wins_ref):
                    if (
                        self._get_str(w, "AXSubrole") == "AXStandardWindow"
                        and self._get_str(w, "AXTitle").strip()
                        and not self._is_minichat_window(w)
                    ):
                        return True, "ok"
                return False, "app_not_full_view"

    def get_window_title(self, pid: int) -> str | None:
        with self._app_window(pid) as (_app_el, win):
            return normalize_window_title(self._get_str(win, "AXTitle")) if win else None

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

        front_before = front_pid()
        with self._cf_scope(self._app_el(pid)) as app_el:
            with self._cf_scope(self._copy_attr(app_el, "AXMenuBar")) as mb:  # type: ignore[arg-type]
                if not mb:
                    return False, False
                file_menu = self._find_element(
                    mb,
                    lambda el, r: r == "AXMenuBarItem" and self._get_str(el, "AXTitle").strip().lower() in ("文件", "file"),
                    skip_outline=False,
                    max_depth=3,
                )
                with self._cf_scope(file_menu):
                    root = file_menu if file_menu is not None else mb
                    with self._cf_scope(
                        self._find_element(
                            root,
                            lambda el, r: r == "AXMenuItem" and self._get_str(el, "AXTitle").strip().lower() in ("打开应用", "open app"),
                            skip_outline=False,
                            max_depth=5,
                        )
                    ) as open_item:
                        if open_item is None:
                            return False, False
                        self.perform_action(open_item, "AXPress")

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

    # --- Sidebar & Chats menu collection ---

    def _find_sidebar_outline(self, win_el: int) -> int | None:
        return self._find_element(win_el, lambda _el, r: r == "AXOutline", skip_outline=False, max_depth=10)

    def _ensure_sidebar_open(self, pid: int, win_el: int) -> int | None:
        outline = self._find_sidebar_outline(win_el)
        if outline is not None:
            return outline
        with self._cf_scope(
            self._find_element(
                win_el,
                lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "sidebar_toggle",
                skip_outline=False,
                max_depth=8,
            )
        ) as toggle:
            if toggle is None:
                return None
            self.perform_action(toggle, "AXPress")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            outline = self._find_sidebar_outline(win_el)
            if outline is not None:
                return outline
            time.sleep(0.05)
        return None

    def _row_primary_button(self, row_el: int) -> int | None:
        """Fast 2-level direct child lookup for a sidebar row's AXButton."""
        with self._cf_scope(self._copy_attr(row_el, "AXChildren")) as ch1:
            items1 = self._cf_array(ch1, limit=1)
            if items1:
                c0 = items1[0]
                if self._get_str(c0, "AXRole") == "AXButton":
                    self.cf.CFRetain(c0)
                    return c0
                with self._cf_scope(self._copy_attr(c0, "AXChildren")) as ch2:
                    for b in self._cf_array(ch2, limit=4):
                        if self._get_str(b, "AXRole") == "AXButton":
                            self.cf.CFRetain(b)
                            return b
        return self._find_element(row_el, lambda _el, r: r == "AXButton", skip_outline=False, max_depth=4)

    def _iter_sidebar_buttons(
        self,
        outline_el: int,
        *,
        max_items: int | None = None,
        start_row: int = 0,
        max_rows: int | None = None,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Return retained (AXButton, parsed_label) list for sidebar conversation items."""
        rows_ref = self._copy_attr(outline_el, "AXRows") or self._copy_attr(outline_el, "AXChildren")
        if not rows_ref:
            return []
        results: list[tuple[int, dict[str, Any]]] = []
        handed_off = False
        seen_filter = start_row > 12
        try:
            all_rows = self._cf_array(rows_ref)
            first_row = max(0, start_row)
            stop_row = len(all_rows) if max_rows is None else min(len(all_rows), first_row + max(0, max_rows))
            for i in range(first_row, stop_row):
                if max_items is not None and len(results) >= max_items:
                    break
                row = all_rows[i]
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
                btn = self._row_primary_button(row)
                if btn is None:
                    continue
                desc = self._get_str(btn, "AXDescription").strip()
                raw = desc or self._get_str(btn, "AXTitle").strip()
                if not raw:
                    self.cf.CFRelease(btn)
                    continue
                parsed = parse_sidebar_row_label(raw)
                is_static = parsed["title"] in SIDEBAR_STATIC_LABELS
                if is_static or not seen_filter:
                    if "AXShowMenu" not in self._get_actions(btn):
                        self.cf.CFRelease(btn)
                        continue
                    seen_filter = True
                results.append((btn, parsed))
            handed_off = True
            return results
        finally:
            if not handed_off:
                self._release_all(btn for btn, _ in results)
            self.cf.CFRelease(rows_ref)

    def _collect_menubar_items(
        self, app_el: int, *, retain: bool = False, max_nodes: int | None = None
    ) -> list[tuple[int, str]]:
        """Collect (el, title) items from the Chats menu (retained only when retain=True)."""
        with self._cf_scope(self._copy_attr(app_el, "AXMenuBar")) as mb:
            if not mb:
                return []
            chat_menu = self._find_element(
                mb,
                lambda el, r: r == "AXMenuBarItem"
                and self._get_str(el, "AXTitle").strip().lower() in ("对话", "chats", "conversations"),
                skip_outline=False,
                max_depth=3,
            )
            with self._cf_scope(chat_menu):
                if chat_menu is None:
                    return []
                items: list[tuple[int, str]] = []
                seen: set[str] = set()
                handed_off = False

                def _collect(el: int, role: str) -> bool:
                    if role == "AXMenuItem":
                        title = self._get_str(el, "AXTitle").strip()
                        if title and title.lower() not in MENU_ACTION_ITEMS:
                            if retain:
                                self.cf.CFRetain(el)
                                items.append((el, title))
                            elif title not in seen:
                                seen.add(title)
                                items.append((el, title))
                    return False

                try:
                    self._walk(chat_menu, _collect, skip_outline=False, max_depth=4, max_nodes=max_nodes)
                    handed_off = True
                    return items
                finally:
                    if not handed_off and retain:
                        self._release_all(el for el, _ in items)

    def _list_menubar_conversations(self, app_el: int) -> list[str]:
        return [title for _, title in self._collect_menubar_items(app_el, retain=False, max_nodes=100)]

    def list_conversations(
        self,
        pid: int,
        include_menubar: bool = True,
        max_sidebar: int | None = None,
    ) -> dict[str, Any]:
        with self._app_window(pid) as (app_el, win):
            current_title = None
            items: list[dict[str, Any]] = []
            seen_titles: set[str] = set()
            if win is not None:
                current_title = normalize_window_title(self._get_str(win, "AXTitle"))
                with self._cf_scope(self._find_sidebar_outline(win)) as outline:
                    if outline is not None:
                        btns = self._iter_sidebar_buttons(outline, max_items=max_sidebar)
                        try:
                            for _btn, parsed in btns:
                                t = parsed["title"]
                                if t:
                                    seen_titles.add(t)
                                    parsed["source"] = "sidebar"
                                    items.append(parsed)
                        finally:
                            self._release_all(btn for btn, _ in btns)

            if include_menubar:
                for title in self._list_menubar_conversations(app_el):
                    if title not in seen_titles:
                        seen_titles.add(title)
                        items.append({"raw": title, "title": title, "pinned": False, "badge": None, "source": "menubar"})

            return {"hasWindow": win is not None, "currentTitle": current_title, "conversations": items}

    # --- Unified Addressing Policy Layer (5 routing methods) ---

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
        """Press a SwiftUI control and judge success by the window title, not the AX return code."""
        read = title_reader or (lambda: self.get_window_title(pid))
        title_before = read()
        self._try_action(el, "AXPress")
        deadline = time.monotonic() + max(0.05, timeout_s)
        while time.monotonic() < deadline:
            cur = read()
            if cur:
                if titles_match(target, cur, mode="exact"):
                    return True
                if (
                    expected_prefix
                    and target.endswith(("…", "..."))
                    and titles_match(expected_prefix, cur, mode="prefix")
                    and not titles_match(expected_prefix, title_before or "", mode="prefix")
                ):
                    return True
            time.sleep(0.05)
        return False

    def _resolve_and_press(
        self,
        pid: int,
        candidates: list[tuple[int, str]],
        target: str,
        policy: AddressingPolicy,
        *,
        press: bool = True,
    ) -> tuple[str, TitleMatch]:
        """Classify candidates under policy, press a unique hit when requested, and report outcome."""
        match = classify_title_hits(candidates, target, allow_stem_exact=policy.allow_stem_exact)
        if match.ambiguous:
            return "ambiguous", match
        if not match.has_any:
            return "", match
        if not press:
            return "matched", match
        hit = match.unique_hit
        if hit is None:
            return "", match
        stem = ellipsis_stem(hit.title, target)
        if self._press_and_confirm_title(
            pid, hit.element, target, expected_prefix=stem, timeout_s=policy.press_timeout_s
        ):
            if policy.name == "sidebar":
                return ("sidebar_ellipsis" if (hit.kind != "exact" or stem) else "sidebar"), match
            return policy.name, match
        return ("exact_unpressed" if hit.kind == "exact" else "ellipsis_unpressed"), match

    def _reconcile_unpressed_deep(
        self, pid: int, deep_items: list[tuple[int, str]], target: str, fast_res: str
    ) -> str:
        probe_res, probe_match = self._resolve_and_press(pid, deep_items, target, SIDEBAR_POLICY, press=False)
        if target.endswith(("…", "...")):
            return "ambiguous" if (probe_res or probe_match.has_any) else ""
        if fast_res == "exact_unpressed":
            return "ambiguous" if probe_match.exact else ""
        if probe_match.exact and not probe_match.ambiguous:
            deep_res, _ = self._resolve_and_press(pid, deep_items, target, SIDEBAR_POLICY)
            return deep_res if deep_res in ("ambiguous", "sidebar", "sidebar_ellipsis") else ""
        return "ambiguous" if (probe_res or probe_match.has_any) else ""

    def _open_via_sidebar(self, pid: int, outline: int, target: str, *, deep: bool) -> str:
        """Fast 80-row scan, then the deep resume pass beyond row 80 when requested."""
        fast_btns = self._iter_sidebar_buttons(
            outline, max_items=SIDEBAR_POLICY.fast_rows, max_rows=SIDEBAR_POLICY.fast_rows
        )
        try:
            fast_res, _ = self._resolve_and_press(
                pid, [(b, p["title"]) for b, p in fast_btns], target, SIDEBAR_POLICY
            )
        finally:
            self._release_all(b for b, _ in fast_btns)
        terminal = ("ambiguous", "sidebar", "sidebar_ellipsis")
        if fast_res in terminal or not deep:
            return fast_res if fast_res in terminal else ""
        deep_btns = self._iter_sidebar_buttons(outline, max_items=None, start_row=SIDEBAR_POLICY.fast_rows or 80)
        try:
            deep_items = [(b, p["title"]) for b, p in deep_btns]
            if fast_res in ("exact_unpressed", "ellipsis_unpressed"):
                return self._reconcile_unpressed_deep(pid, deep_items, target, fast_res)
            deep_res, _ = self._resolve_and_press(pid, deep_items, target, SIDEBAR_POLICY)
            return deep_res if deep_res in terminal else ""
        finally:
            self._release_all(b for b, _ in deep_btns)

    def _open_via_menubar(self, app_el: int, pid: int, target_title: str) -> str:
        menu_items = self._collect_menubar_items(app_el, retain=True)
        try:
            res, _ = self._resolve_and_press(pid, menu_items, target_title, MENUBAR_POLICY)
            return res if res in ("ambiguous", "menubar") else ""
        finally:
            self._release_all(el for el, _ in menu_items)

    def _find_in_windows(
        self, app_el: int, predicate: Callable[[int, str], bool], *, max_nodes: int | None = None
    ) -> int | None:
        with self._cf_scope(self._copy_attr(app_el, "AXWindows")) as wins_ref:
            for w in self._cf_array(wins_ref):
                found = self._find_element(w, predicate, skip_outline=False, max_depth=10, max_nodes=max_nodes)
                if found is not None:
                    return found
        return None

    def _find_search_field(self, app_el: int, *, max_nodes: int | None = None) -> int | None:
        return self._find_in_windows(
            app_el,
            lambda el, r: r in ("AXTextField", "AXSearchField")
            and self._get_str(el, "AXIdentifier") == "gemini_search_text_field",
            max_nodes=max_nodes,
        )

    def _collect_search_candidates(
        self, roots: list[int], target: str, *, require_identifier: bool = True
    ) -> list[tuple[int, str]]:
        """Collect retained rows from the first root that actually contains a target match."""
        for root in roots:
            items: list[tuple[int, str]] = []
            handed_off = False

            def _collect(el: int, role: str) -> bool:
                if require_identifier:
                    if not self._get_str(el, "AXIdentifier").startswith("gemini_search_row_"):
                        return False
                elif role not in ("AXButton", "AXRow", "AXMenuItem"):
                    return False
                raw = self._get_str(el, "AXDescription").strip() or self._get_str(el, "AXTitle").strip()
                desc = strip_search_time_suffix(raw) if raw else ""
                if desc and not any(self.cf.CFEqual(el, other) for other, _ in items):
                    self.cf.CFRetain(el)
                    items.append((el, desc))
                return False

            try:
                self._walk(root, _collect, skip_outline=False, max_depth=14, max_nodes=900)
                match = classify_title_hits(
                    items, target, allow_stem_exact=SEARCH_POLICY.allow_stem_exact
                )
                if match.has_any:
                    handed_off = True
                    return items
            finally:
                if not handed_off:
                    self._release_all(el for el, _ in items)
        return []

    def _close_search_overlay(self, app_el: int, win_el: int, field: int) -> bool:
        """Dismiss the search overlay and verify it is gone."""
        def _present() -> bool:
            with self._cf_scope(self._find_search_field(app_el, max_nodes=600)) as f:
                return f is not None

        for _ in range(3):
            if not _present():
                return True
            close_btn = self._find_in_windows(
                app_el,
                lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "gemini_search_close_button",
                max_nodes=600,
            )
            if close_btn is not None:
                with self._cf_scope(close_btn):
                    self.perform_action(close_btn, "AXPress")
            else:
                btn = self._find_element(
                    win_el,
                    lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "sidebar_header_search",
                    skip_outline=False,
                    max_depth=10,
                    max_nodes=900,
                )
                if btn is not None:
                    with self._cf_scope(btn):
                        self.perform_action(btn, "AXPress")
                else:
                    self._try_action(field, "AXCancel")
            time.sleep(0.25)
        return not _present()

    def _open_search_field(self, app_el: int, win_el: int) -> int | None:
        field = self._find_search_field(app_el)
        if field is not None:
            return field
        with self._cf_scope(
            self._find_element(
                win_el,
                lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "sidebar_header_search",
                skip_outline=False,
                max_depth=10,
            )
        ) as search_btn:
            if search_btn is None:
                return None
            self.perform_action(search_btn, "AXPress")
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            field = self._find_search_field(app_el)
            if field is not None:
                return field
            time.sleep(0.05)
        return None

    def _search_overlay_root(self, field: int) -> int | None:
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
            self._release_all(chain)

    def _open_via_search(self, app_el: int, pid: int, win_el: int, target_title: str) -> str:
        """Open conversation via the search overlay; always dismisses the overlay before returning."""
        field = self._open_search_field(app_el, win_el)
        if field is None:
            return ""
        try:
            query = ellipsis_stem(target_title) or target_title
            if self._set_str_attr(field, "AXValue", query) != 0 or not self._get_str(field, "AXValue").strip():
                return ""
            deadline = time.monotonic() + 1.8
            while time.monotonic() < deadline:
                with self._cf_scope(self._copy_attr(app_el, "AXWindows")) as wins_ref:
                    roots = [*self._cf_array(wins_ref), win_el]
                    candidates = self._collect_search_candidates(roots, target_title, require_identifier=True)
                try:
                    res, _ = self._resolve_and_press(pid, candidates, target_title, SEARCH_POLICY)
                finally:
                    self._release_all(el for el, _ in candidates)
                if res in ("ambiguous", "search"):
                    return res
                if not res:
                    with self._cf_scope(self._search_overlay_root(field)) as overlay:
                        if overlay is not None:
                            fb = self._collect_search_candidates([overlay], target_title, require_identifier=False)
                            try:
                                res, _ = self._resolve_and_press(pid, fb, target_title, SEARCH_POLICY)
                            finally:
                                self._release_all(el for el, _ in fb)
                            if res in ("ambiguous", "search"):
                                return res
                time.sleep(0.08)
            return ""
        finally:
            if not self._close_search_overlay(app_el, win_el, field):
                print("gemini-desktop: warning: search popup left open", file=sys.stderr)
            self.cf.CFRelease(field)

    def _is_ellipsis_ambiguous(self, pid: int, app_el: int, win: int, target: str) -> bool:
        """True when visible sidebar (or Chats menu in Task mode) has >1 ellipsis match."""
        with self._cf_scope(self._ensure_sidebar_open(pid, win)) as outline:
            if outline is None:
                titles = self._list_menubar_conversations(app_el)
            else:
                rows = self._iter_sidebar_buttons(outline, max_items=80)
                try:
                    titles = [p["title"] for _, p in rows]
                finally:
                    self._release_all(b for b, _ in rows)
        return sum(1 for t in titles if titles_match(t, target, mode="ellipsis")) > 1

    def _wait_window_title_match(self, pid: int, target: str, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.5, timeout_s)
        while time.monotonic() < deadline:
            cur = self.get_window_title(pid)
            if cur and (titles_match(target, cur, mode="exact") or titles_match(target, cur, mode="ellipsis")):
                return True
            time.sleep(0.08)
        return False

    def _try_open_routes(self, app_el: int, pid: int, win: int, target: str, *, deep: bool) -> str:
        with self._cf_scope(self._ensure_sidebar_open(pid, win)) as outline:
            if outline is not None:
                res = self._open_via_sidebar(pid, outline, target, deep=deep)
                if res:
                    return res
        res = self._open_via_menubar(app_el, pid, target)
        if res:
            return res
        return self._open_via_search(app_el, pid, win, target) if deep else ""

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
        if self.is_hidden(pid) and not self.has_usable_main_window(pid):
            return False, "app_hidden"
        ok_win, _ = self.ensure_main_window_silent(pid)
        if not ok_win:
            return False, "no_main_window"
        cur = self.get_window_title(pid)
        if titles_match(target, cur or "", mode="exact"):
            return True, "already_open"
        ok_safe, safe_reason = self._assert_safe_to_show_window(pid)
        if not ok_safe:
            return False, safe_reason

        with self._app_window(pid) as (app_el, win):
            if not win:
                return False, "no_main_window"
            if cur and titles_match(target, cur, mode="ellipsis"):
                if self._is_ellipsis_ambiguous(pid, app_el, win, target):
                    return False, "ambiguous_title"
                return True, "already_open_ellipsis"
            method = self._try_open_routes(app_el, pid, win, target, deep=deep)

        if method == "ambiguous":
            return False, "ambiguous_title"
        if not method:
            return False, "conversation_not_found"
        return (True, method) if self._wait_window_title_match(pid, target, timeout_s) else (False, "title_verification_failed")

    # --- Composer, submit, new chat, task mode ---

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
        labels = ("提交", "发送", "submit", "send", "send message")
        if self._get_str(el, "AXDescription").strip().lower() in labels or self._get_str(el, "AXTitle").strip().lower() in labels:
            return self._get_bool(el, "AXEnabled", True)
        return False

    def _is_stop_element(self, el: int, role: str) -> bool:
        if role != "AXButton":
            return False
        if self._get_str(el, "AXIdentifier").strip() in ("stop_button", "AGENT_WORK_PANE_STOP_BUTTON"):
            return True
        desc = self._get_str(el, "AXDescription").strip().lower()
        title = self._get_str(el, "AXTitle").strip().lower()
        label = f"{title} {desc}".strip()
        exact_stop = ("停止", "停止回答", "stop", "stop response", "stop generating")
        return desc in exact_stop or title in exact_stop or any(
            k in label for k in ("停止回答", "stop response", "stop generating")
        )

    def _has_stop_button(self, win_el: int) -> bool:
        with self._cf_scope(self._find_element(win_el, self._is_stop_element, skip_outline=True, max_depth=14)) as stop_el:
            return stop_el is not None

    def _press_send_button(self, win_el: int, timeout_s: float = 1.5) -> bool:
        """Find the enabled send button and press it exactly once."""
        deadline = time.monotonic() + max(0.05, timeout_s)
        while time.monotonic() < deadline:
            with self._cf_scope(self._find_element(win_el, self._is_send_button, skip_outline=True, max_depth=14)) as btn:
                if btn is not None:
                    self._try_action(btn, "AXPress")
                    return True
            time.sleep(0.05)
        return False

    def write_prompt_and_submit(self, pid: int, prompt_text: str) -> tuple[bool, str]:
        """Inject prompt directly via AXValue and press submit without touching clipboard or focus."""
        if not prompt_text or not prompt_text.strip():
            return False, "empty_prompt"
        prompt_text = prompt_text.replace("\r\n", "\n").replace("\r", "\n")
        cleared_placeholders = (
            "", "问问 Gemini", "分配任务", "描述任务", "接下来做什么？",
            "Ask Gemini", "Assign a task", "Describe a task", "Message Gemini",
            "What’s next?", "What's next?",
        )
        with self._app_window(pid) as (_app_el, win):
            if not win:
                return False, "no_main_window"
            if self._has_stop_button(win):
                return False, "chat_busy"
            with self._cf_scope(self._find_composer(win)) as ta:
                if ta is None:
                    return False, "composer_not_found"
                # Gemini 的 SwiftUI 在连续两次 AXValue 写入时会进入 accessibility 循环
                # （清空 + 写入叠在一次 selection change 上，主线程 100% CPU）。
                # AXValue 本身就是整段替换，只写一次。
                if self._set_str_attr(ta, "AXValue", prompt_text) != 0:
                    return False, "ax_set_value_failed"
                actual = self._get_str(ta, "AXValue")
                if not actual or not actual.startswith(prompt_text[: min(len(prompt_text), 32)]):
                    return False, "ax_value_verify_failed"
            time.sleep(0.25)  # let TextKit finish the selection update before walking for the send button
            if not self._press_send_button(win):
                return False, "send_button_not_found_or_disabled"
            verify_deadline = time.monotonic() + 5.0
            while time.monotonic() < verify_deadline:
                if self._has_stop_button(win):
                    return True, "submitted_stop_visible"
                with self._cf_scope(self._find_composer(win)) as ta2:
                    if ta2 is not None and self._get_str(ta2, "AXValue").strip() in cleared_placeholders:
                        return True, "submitted_composer_cleared"
                time.sleep(0.06)
            return False, "submit_unconfirmed"

    def _press_enabled_control(
        self, root: int, pred: Callable[[int, str], bool], *, max_depth: int
    ) -> bool:
        with self._cf_scope(self._find_element(root, pred, skip_outline=False, max_depth=max_depth)) as el:
            if el is not None and self._get_bool(el, "AXEnabled", True):
                self.perform_action(el, "AXPress")
                return True
        return False

    def _wait_new_chat_title(self, pid: int, deadline: float) -> bool:
        while time.monotonic() < deadline:
            if self.get_window_title(pid) in NEW_CHAT_TITLES:
                return True
            time.sleep(0.06)
        return self.get_window_title(pid) in NEW_CHAT_TITLES

    def press_new_chat(self, pid: int, timeout_s: float = 2.0, allow_menu: bool = True) -> bool:
        started = time.monotonic()
        new_labels = ("发起新对话", "New chat", "New Chat")
        new_ids = ("new-chat", "new_chat", "actions_bar_new_chat")
        with self._app_window(pid) as (app_el, win):
            pressed = bool(win is not None and self._press_enabled_control(
                win,
                lambda el, r: r == "AXButton" and (
                    self._get_str(el, "AXDescription").strip() in new_labels
                    or self._get_str(el, "AXTitle").strip() in new_labels
                    or self._get_str(el, "AXIdentifier").strip().lower() in new_ids
                ),
                max_depth=10,
            ))
            if pressed and self._wait_new_chat_title(pid, min(started + timeout_s, time.monotonic() + 0.8)):
                return True
            attempted = pressed
            if self.get_window_title(pid) not in NEW_CHAT_TITLES and allow_menu:
                ok_safe, _ = self._assert_safe_to_show_window(pid)
                if not ok_safe:
                    return False
                with self._cf_scope(self._copy_attr(app_el, "AXMenuBar")) as mb:
                    if mb and self._press_enabled_control(
                        mb,
                        lambda el, r: r == "AXMenuItem" and self._get_str(el, "AXTitle").strip() in new_labels,
                        max_depth=4,
                    ):
                        attempted = True
            if not attempted:
                return False
        return self._wait_new_chat_title(pid, started + timeout_s)

    def ensure_task_mode(self, pid: int, timeout_s: float = 1.5) -> bool:
        with self._app_window(pid) as (_app_el, win):
            if not win:
                return False

            def _is_task_active() -> bool:
                with self._cf_scope(
                    self._find_element(
                        win,
                        lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "chat-input-mode-assign",
                        skip_outline=True,
                        max_depth=12,
                    )
                ) as btn:
                    if btn is not None and self._get_bool(btn, "AXSelected", False):
                        return True
                with self._cf_scope(self._find_composer(win)) as ta:
                    if ta is not None:
                        d = self._get_str(ta, "AXDescription").lower()
                        if any(tok in d for tok in ("分配任务", "描述任务", "assign a task", "describe a task")):
                            return True
                return False

            if _is_task_active():
                return True
            with self._cf_scope(
                self._find_element(
                    win,
                    lambda el, r: r == "AXButton" and (
                        self._get_str(el, "AXIdentifier") == "chat-input-mode-assign"
                        or self._get_str(el, "AXDescription").strip() in ("任务", "Task")
                    ),
                    skip_outline=True,
                    max_depth=12,
                )
            ) as btn:
                if btn is None:
                    return False
                self.perform_action(btn, "AXPress")

            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if _is_task_active():
                    return True
                time.sleep(0.05)
            return _is_task_active()

    # --- Workspace folders ---

    def _has_folder_chip(self, win_el: int, target_dir: str, target_name: str) -> bool:
        target_res = Path(target_dir).resolve()
        matched = False
        chip_markers = (target_dir, f"Remove {target_name}", f"移除 {target_name}", f"Connected folder: {target_name}")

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
                if any(c in chip_markers for c in (value, title, desc)) or (
                    role == "AXButton" and not ident and not value and not title and desc == target_name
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
                self._try_action(folders_btn, "AXPress")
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
            self._try_action(win, "AXCancel")
            return None, []

        items: list[int] = []
        raw_items: list[int] = []
        released: set[int] = set()
        handed_off = False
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
            handed_off = True
            return menu_el, items
        finally:
            if not handed_off:
                self._release_all(item for item in raw_items if item not in released)
                self.cf.CFRelease(menu_el)

    def list_bookmarked_folders(self, pid: int) -> list[str]:
        """Read-only inspect visible bookmarked folders when Folders button is exposed."""
        with self._app_window(pid) as (_app_el, win):
            if not win:
                return []
            with self._cf_scope(self._find_folders_button(win)) as folders_btn:
                if folders_btn is None:
                    return []
                menu_el, items = self._open_folders_menu_items(win, folders_btn)
                if menu_el is None:
                    return []
                try:
                    skip = ("添加新文件夹…", "Add new folder…", "Add new folder...")
                    found: list[str] = []
                    for item in items:
                        for cand in self._collect_texts(item, max_depth=2):
                            if cand and cand not in skip and cand not in found:
                                found.append(cand)
                    self._try_action(menu_el, "AXCancel")
                    return found
                finally:
                    self._release_all(items)
                    self.cf.CFRelease(menu_el)

    def _pick_folder_menu_item(
        self, items: list[int], target_res: Path, target_dir: str, target_name: str
    ) -> tuple[int | None, list[str]]:
        matched_item: int | None = None
        name_matches: list[int] = []
        available: list[str] = []
        for item in items:
            for cand in self._collect_texts(item, max_depth=2):
                if cand and cand not in available:
                    available.append(cand)
                try:
                    p = Path(cand).expanduser()
                    if p.is_absolute() and p.resolve() == target_res:
                        return item, available
                except OSError:
                    pass
                if cand == target_dir:
                    return item, available
                if cand == target_name:
                    name_matches.append(item)
        if len(name_matches) == 1:
            matched_item = name_matches[0]
        return matched_item, available

    def attach_workspace_folder(
        self, pid: int, workspace_path: str, *, allow_default_removal: bool = False
    ) -> tuple[bool, str]:
        target_res = Path(workspace_path).expanduser().resolve()
        target_dir, target_name = str(target_res), target_res.name
        with self._app_window(pid) as (_app_el, win):
            if not win:
                return False, "no_main_window"
            if self._has_folder_chip(win, target_dir, target_name):
                return True, "already_attached"

            folders_btn = self._find_folders_button(win)
            if folders_btn is None and allow_default_removal:
                with self._cf_scope(
                    self._find_element(
                        win,
                        lambda el, r: r == "AXButton" and (
                            self._get_str(el, "AXDescription").strip() in ("移除", "Remove")
                            or self._get_str(el, "AXTitle").strip() in ("移除", "Remove")
                        ),
                        skip_outline=True,
                        max_depth=12,
                    )
                ) as remove_btn:
                    if remove_btn is not None:
                        self.perform_action(remove_btn, "AXPress")
                        wait_btn = time.monotonic() + 1.5
                        while time.monotonic() < wait_btn and folders_btn is None:
                            folders_btn = self._find_folders_button(win)
                            if folders_btn is None:
                                time.sleep(0.05)

            if folders_btn is None:
                return False, "folders_button_not_found"

            with self._cf_scope(folders_btn):
                menu_el, items = self._open_folders_menu_items(win, folders_btn)
                if menu_el is None:
                    return False, "folders_menu_did_not_open"
                try:
                    matched_item, available = self._pick_folder_menu_item(items, target_res, target_dir, target_name)
                    if matched_item is not None:
                        self.perform_action(matched_item, "AXPress")
                        chip_deadline = time.monotonic() + 1.5
                        while time.monotonic() < chip_deadline:
                            if self._has_folder_chip(win, target_dir, target_name):
                                return True, "attached"
                            time.sleep(0.05)
                        return True, "attached_unverified"
                    self._try_action(menu_el, "AXCancel")
                    return False, "workspace_not_bookmarked_in_gemini:" + ",".join(available[:10])
                finally:
                    self._release_all(items)
                    self.cf.CFRelease(menu_el)

    # --- Rename ---

    def _find_rename_target_button(self, pid: int, outline: int, current_title: str) -> tuple[int | None, str]:
        """Locate the single unambiguous sidebar button for rename; caller releases it."""
        def _scan(max_items: int | None, wanted: str) -> int | None:
            btns = self._iter_sidebar_buttons(outline, max_items=max_items)
            try:
                hit = classify_title_hits([(b, p["title"]) for b, p in btns], wanted).unique_hit
                if hit is not None:
                    self.cf.CFRetain(hit.element)
                    return int(hit.element)
                return None
            finally:
                self._release_all(b for b, _ in btns)

        wanted = current_title
        for _ in range(3):
            wanted = self.get_window_title(pid) or current_title
            target_btn = _scan(20, wanted)
            if target_btn is not None:
                with self._cf_scope(_scan(None, wanted)) as confirmed:
                    if confirmed is None or not self.cf.CFEqual(confirmed, target_btn):
                        self.cf.CFRelease(target_btn)
                        target_btn = None
            else:
                target_btn = _scan(None, wanted)
            if target_btn is not None:
                return target_btn, wanted
            time.sleep(0.5)
        return None, wanted

    def _open_rename_menu_and_press(self, win: int, target_btn: int) -> bool:
        def _open_ctx() -> None:
            try:
                self._try_action(target_btn, "AXShowMenu")
            finally:
                self.cf.CFRelease(target_btn)

        self.cf.CFRetain(target_btn)
        threading.Thread(target=_open_ctx, daemon=True).start()
        rename_item = None
        menu_el = None
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            menu_el = self._find_element(target_btn, lambda _el, r: r == "AXMenu", skip_outline=False, max_depth=4)
            if menu_el is None:
                menu_el = self._find_element(win, lambda _el, r: r == "AXMenu", skip_outline=False, max_depth=10)
            if menu_el is not None:
                rename_item = self._find_element(
                    menu_el,
                    lambda el, r: r == "AXMenuItem"
                    and self._get_str(el, "AXTitle").strip().lower() in ("重命名", "rename", "重命名…", "rename…"),
                    skip_outline=False,
                    max_depth=4,
                )
                if rename_item is not None:
                    break
                self._try_action(menu_el, "AXCancel")
                self.cf.CFRelease(menu_el)
                menu_el = None
            time.sleep(0.05)

        if rename_item is None:
            if menu_el is not None:
                self._try_action(menu_el, "AXCancel")
                self.cf.CFRelease(menu_el)
            return False
        try:
            self.perform_action(rename_item, "AXPress")
            return True
        finally:
            self.cf.CFRelease(rename_item)
            if menu_el is not None:
                self.cf.CFRelease(menu_el)

    def _rename_dialog_containers(self, app_el: int, win: int) -> list[int]:
        containers: list[int] = []
        with self._cf_scope(self._copy_attr(win, "AXSheets")) as sheets:
            for s in self._cf_array(sheets):
                self.cf.CFRetain(s)
                containers.append(s)
        dlg_titles = ("重命名此对话", "重命名此任务", "Rename this chat", "Rename this task")
        with self._cf_scope(self._copy_attr(app_el, "AXWindows")) as wins_ref:
            for w in self._cf_array(wins_ref):
                if w != win and self._get_str(w, "AXTitle").strip() in dlg_titles:
                    self.cf.CFRetain(w)
                    containers.append(w)
        if not containers:
            self.cf.CFRetain(win)
            containers.append(win)
        return containers

    def _fill_and_confirm_rename(self, container: int, new_title: str) -> bool | None:
        """Fill a rename editor and press confirm; None means this container has no editor."""
        tf = self._find_element(
            container,
            lambda el, r: r == "AXTextField"
            and self._get_str(el, "AXIdentifier") not in ("settings_search_field", "gemini_search_text_field"),
            skip_outline=False,
            max_depth=14,
        )
        if tf is None:
            return None
        with self._cf_scope(tf):
            self.ax.AXUIElementSetAttributeValue(tf, self._attr("AXFocused"), self._k_true)
            self._set_str_attr(tf, "AXValue", new_title)
        ok_labels = ("确认", "确定", "保存", "Confirm", "OK", "Save")
        with self._cf_scope(
            self._find_element(
                container,
                lambda el, r: r == "AXButton" and (
                    self._get_str(el, "AXIdentifier").strip() == "action-button-1"
                    or self._get_str(el, "AXTitle").strip() in ok_labels
                    or self._get_str(el, "AXDescription").strip() in ok_labels
                ),
                skip_outline=False,
                max_depth=14,
            )
        ) as ok_btn:
            if ok_btn is not None:
                self.perform_action(ok_btn, "AXPress")
                return True
        return False

    def _submit_rename_dialog(self, app_el: int, win: int, new_title: str) -> bool:
        dlg_deadline = time.monotonic() + 1.5
        while time.monotonic() < dlg_deadline:
            containers = self._rename_dialog_containers(app_el, win)
            try:
                for c in containers:
                    result = self._fill_and_confirm_rename(c, new_title)
                    if result:
                        return True
                    if result is False:
                        # A container with an editor but no confirm button is the dialog we
                        # are already looking at; retry it instead of pressing another
                        # container's confirm button.
                        break
            finally:
                self._release_all(containers)
            time.sleep(0.08)
        return False

    def rename_conversation(self, pid: int, current_title: str, new_title: str) -> tuple[bool, str]:
        """Attempt to rename a Gemini conversation via sidebar context menu."""
        if current_title == new_title:
            return True, current_title
        with self._app_window(pid) as (app_el, win):
            if not win:
                return False, current_title
            with self._cf_scope(self._ensure_sidebar_open(pid, win)) as outline:
                if outline is None:
                    return False, current_title
                target_btn, _ = self._find_rename_target_button(pid, outline, current_title)
            if target_btn is None:
                return False, current_title
            with self._cf_scope(target_btn):
                if not self._open_rename_menu_and_press(win, target_btn):
                    return False, current_title
            if self._submit_rename_dialog(app_el, win, new_title):
                wait_end = time.monotonic() + 10.0
                while time.monotonic() < wait_end:
                    if self.get_window_title(pid) == new_title:
                        return True, new_title
                    time.sleep(0.15)
            actual = self.get_window_title(pid) or current_title
            return actual == new_title, actual

    def get_selected_model(self, pid: int) -> str | None:
        """Read the model currently selected in the Gemini composer selector."""
        with self._app_window(pid) as (_app_el, win):
            if not win:
                return None
            with self._cf_scope(
                self._find_element(
                    win,
                    lambda el, r: r == "AXButton" and self._get_str(el, "AXIdentifier") == "tab_stop_model_selector",
                    skip_outline=True,
                    max_depth=16,
                )
            ) as btn:
                return parse_model_label(self._get_str(btn, "AXDescription")) if btn is not None else None

    # --- Conversation polling (layered node classification & text extraction) ---

    def _is_thinking_summary_heading(self, el: int, ident: str) -> bool:
        """Detect non-expandable thinking summary headings that precede an assistant reply body."""
        if ident:
            return False
        with self._cf_scope(self._copy_attr(el, "AXParent")) as parent:
            if not parent:
                return False
            with self._cf_scope(self._copy_attr(parent, "AXChildren")) as sibs:
                items = self._cf_array(sibs)
                if len(items) < 2:
                    return False
                for sib in items:
                    if not sib or self.cf.CFEqual(sib, el):
                        continue
                    s_role = self._get_str(sib, "AXRole")
                    if s_role == "AXStaticText":
                        return True
                    if s_role == "AXButton":
                        s_ident = self._get_str(sib, "AXIdentifier")
                        if s_ident == "copy-button-copy-button" or "code-widget" in s_ident:
                            return True
                return False

    def _extract_poll_text(self, el: int, desc: str, title: str, state: _PollState) -> None:
        ax_val = self._get_str(el, "AXValue")
        if any(p in desc for p in SENTINEL_PREFIXES) or (desc and len(desc) > len(ax_val)):
            val = desc
        else:
            val = ax_val or desc or title
        val_s = (val or "").strip()
        allow_greeting = (
            state.win_title in NEW_CHAT_TITLES
            and not state.chunks
            and not state.busy
            and not state.has_copy
        )
        if not is_chrome_text(val_s, allow_greeting=allow_greeting):
            if is_generating_status(val_s):
                state.busy = True
            if not state.chunks or state.chunks[-1] != val_s:
                state.chunks.append(val_s)

    def _detect_poll_signals(self, ident: str, role: str, desc: str, state: _PollState) -> None:
        if ident:
            if ident in ("stop_button", "AGENT_WORK_PANE_STOP_BUTTON"):
                state.busy = True
            for cid in CONFIRMATION_CARD_IDS:
                if cid in ident:
                    state.confirmation_card = cid
                    break
        if role == "AXGroup" and not state.confirmation_card:
            flat = desc.strip()
            if len(flat) <= 300 and any(flat.startswith(m) for m in CLARIFYING_CARD_MARKERS):
                state.confirmation_card = "clarifying_questions"

    def _classify_poll_node(self, el: int, role: str, state: _PollState) -> None:
        if role in _POLL_PRUNED_ROLES:
            return
        ident, desc, title = self._get_str(el, "AXIdentifier"), self._get_str(el, "AXDescription"), self._get_str(el, "AXTitle")
        self._detect_poll_signals(ident, role, desc, state)
        if role == "AXButton":
            if not state.busy and self._is_stop_element(el, role):
                state.busy = True
                return
            copy_labels = ("拷贝", "copy", "copy response")
            if ident == "copy-button" or desc.strip().lower() in copy_labels or title.strip().lower() in copy_labels:
                state.has_copy = True
            elif ident == "copy-button-copy-button" or "code-widget" in ident:
                self._extract_poll_text(el, desc, title, state)
        elif role == "AXHeading" and not self._is_thinking_summary_heading(el, ident):
            self._extract_poll_text(el, desc, title, state)
        elif role in ("AXStaticText", "AXWebArea"):
            self._extract_poll_text(el, desc, title, state)
        elif role == "AXGroup" and is_generating_status(self._get_str(el, "AXValue")):
            state.busy = True

    def poll_conversation(self, pid: int) -> dict[str, Any]:
        with self._app_window(pid) as (_app_el, win):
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
            state = _PollState(win_title=win_title)

            def _visit(el: int, role: str) -> bool:
                self._classify_poll_node(el, role, state)
                return False

            truncated = self._walk(win, _visit, skip_outline=True, prune_roles=_POLL_PRUNED_ROLES)
            if truncated and not state.busy and not state.confirmation_card:
                state = _PollState(win_title=win_title)
                truncated = self._walk(
                    win,
                    _visit,
                    skip_outline=True,
                    prune_roles=_POLL_PRUNED_ROLES,
                    max_nodes=max(self._MAX_NODES * 5, 20000),
                )
            return {
                "has_window": True,
                "window_title": win_title,
                "busy": state.busy,
                "confirmation_card": state.confirmation_card,
                "has_copy_button": state.has_copy,
                "chunks": state.chunks,
                "text": "\n".join(state.chunks),
                "truncated": truncated,
            }

    # --- Conversation creation ---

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
            ok_ws, ws_reason = self.attach_workspace_folder(pid, workspace_path, allow_default_removal=True)
            if not ok_ws:
                if workspace_required:
                    return False, ws_reason
                print(
                    f"gemini-desktop: warning: workspace '{workspace_path}' not attached: {ws_reason}; continuing without it",
                    file=sys.stderr,
                )
            elif ws_reason == "attached_unverified":
                print(
                    f"gemini-desktop: warning: workspace '{workspace_path}' attach could not be verified from the UI; continuing",
                    file=sys.stderr,
                )
        return True, "ready"

    def _wait_for_init_settle(
        self, pid: int, watcher: "DiagnosticLogWatcher", wait_s: float, title_settle: float
    ) -> tuple[bool, str, str]:
        deadline = time.monotonic() + max(10.0, wait_s) + title_settle
        saw_done, settled_since = False, None
        actual_title, last_reply = "", ""
        title_changed_at = time.monotonic()
        while time.monotonic() < deadline:
            saw_done = saw_done or watcher.read_updates()
            poll = self.poll_conversation(pid)
            if poll.get("confirmation_card"):
                return False, "init_requires_confirmation", str(poll.get("text") or "")
            title_now = poll.get("window_title") or ""
            if title_now and title_now != actual_title:
                actual_title, title_changed_at = title_now, time.monotonic()
            last_reply = str(poll.get("text") or "")
            ready = not poll.get("busy") and (saw_done or bool(poll.get("has_copy_button"))) and actual_title not in NEW_CHAT_TITLES
            if ready:
                now = time.monotonic()
                settled_since = now if settled_since is None else settled_since
                if now - settled_since >= 1.0 and now - title_changed_at >= title_settle:
                    break
            else:
                settled_since = None
            time.sleep(0.3)
        if actual_title in NEW_CHAT_TITLES:
            actual_title = self.get_window_title(pid) or ""
        if actual_title in NEW_CHAT_TITLES:
            return False, "auto_title_not_generated", last_reply
        return True, actual_title, ""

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
        """Create a fresh Gemini Task conversation, bind optional workspace, send init prompt, and return actual title."""
        ok_prep, prep_reason = self.prepare_new_task_conversation(
            pid, workspace_path=workspace_path, workspace_required=workspace_required
        )
        if not ok_prep:
            return False, prep_reason, ""

        watcher = DiagnosticLogWatcher()
        watcher.snapshot()
        ok_sub, sub_reason = self.write_prompt_and_submit(pid, init_prompt)
        if not ok_sub:
            return False, sub_reason, ""

        if not wait_for_reply:
            title = self.wait_for_chat_title(pid, timeout_s=min(max(2.0, wait_s), 6.0))
            if not title:
                return True, "", "auto_title_pending"
            if not rename:
                return True, title, "auto_titled"
            ok_ren, final_title = self.rename_conversation(pid, title, target_title)
            return True, final_title, ("renamed" if ok_ren else "auto_titled")

        ok_settle, actual_title, err_reply = self._wait_for_init_settle(pid, watcher, wait_s, title_settle)
        if not ok_settle:
            return False, actual_title, err_reply
        if not rename:
            return True, actual_title, "auto_titled"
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
        if newest is not None:
            try:
                self.offset = newest.stat().st_size
            except OSError:
                self.offset = 0

    def _read_tail(self, path: Path, offset: int) -> tuple[str, int]:
        try:
            sz = path.stat().st_size
            if sz < offset:
                offset = 0
                self.tail_buf = ""
            if sz > offset:
                with path.open("rb") as fh:
                    fh.seek(offset)
                    raw = fh.read(sz - offset)
                return raw.decode("utf-8", errors="replace"), offset + len(raw)
        except OSError:
            pass
        return "", offset

    def read_updates(self) -> bool:
        if not self.log_dir.is_dir():
            return False
        newest = self._newest_log()
        chunks: list[str] = []
        if self.current_log is not None and newest is not None and newest != self.current_log:
            tail, _ = self._read_tail(self.current_log, self.offset)
            if tail:
                chunks.append(tail)
            self.current_log, self.offset = newest, 0
        elif self.current_log is None and newest is not None:
            self.current_log, self.offset = newest, 0

        if self.current_log is not None:
            tail, self.offset = self._read_tail(self.current_log, self.offset)
            if tail:
                chunks.append(tail)

        if not chunks:
            return False
        combined = self.tail_buf + "".join(chunks)
        last_done = max((combined.rfind(m) for m in DIAGNOSTIC_DONE_MARKERS), default=-1)
        last_act = max((combined.rfind(m) for m in DIAGNOSTIC_ACTIVITY_MARKERS), default=-1)
        saw_done = last_done != -1 and last_done > last_act
        if saw_done or combined.endswith("\n"):
            self.tail_buf = ""
        else:
            nl = combined.rfind("\n")
            self.tail_buf = (combined[nl + 1 :] if nl != -1 else combined)[-256:]
        return saw_done
