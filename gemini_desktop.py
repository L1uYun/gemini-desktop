#!/usr/bin/env python3
"""Standalone macOS CLI driver for Google Gemini Desktop (Gemini.app)."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import gemini_ax  # noqa: E402
from gemini_protocol import (DEFAULT_MAX_MESSAGE_BYTES, DEFAULT_MAX_MESSAGE_LINES, NEW_CHAT_TITLES, SENTINEL_DONE_PREFIX, SENTINEL_START_PREFIX, SENTINEL_SUFFIX, build_framed_prompt, clip_baseline_chunks, clip_to_limits, extract_gemini_reply, titles_match,)  # noqa: E402, F401
DEFAULT_STATE_DIR = Path.home() / ".local/share/gemini-desktop"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TITLE_REWRITE_SETTLE_SEC = 6.0
NO_SENTINEL_STABLE_SEC_WITH_COPY, NO_SENTINEL_STABLE_SEC_NO_COPY = 12.0, 25.0
RAW_STABLE_SEC_WITH_COPY, RAW_STABLE_SEC_NO_COPY = 4.0, 10.0
DEFAULT_MAX_RECEIPT_BYTES, TASK_RECORD_MAX_BYTES = 262144, 33_554_432
EXIT_OK, EXIT_TIMEOUT, EXIT_ERROR, EXIT_NEEDS_ATTENTION, EXIT_BUSY = 0, 1, 2, 3, 4
_MACOS_SYSTEM_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})
_HIDDEN_WINDOW_MSG = "Gemini 窗口当前隐藏或不是全尺寸，后台模式不会把它唤到前台；请先在菜单栏点一下 Gemini，让窗口出现后重试。"

class GeminiCLIError(Exception):
    def __init__(self, code: str, message: str | None = None, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message or code)
        self.code, self.message, self.exit_code = code, message or code, exit_code
@dataclass

class _DispatchState:
    requested_title: str
    chat_title: str
    tid: str
    ws_path: str | None
    phase: str
    origin: str = "existing"
    title_confirmed: bool = True
    just_created: bool = False
    force_create: bool = False
    prefix_only_match: bool = False
    deadline: float = 0.0
    @property
    def is_fresh(self) -> bool:
        return self.origin in ("fresh", "seeded")
    @property
    def is_seeded(self) -> bool:
        return self.origin == "seeded"
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
def iso_age_seconds(stamp: Any) -> float | None:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError):
        return None
def make_task_id() -> str:
    return f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass
def no_symlink(path: Path) -> None:
    cur = Path(path.anchor) if path.is_absolute() else Path(".")
    for part in path.parts[1 if path.is_absolute() else 0 :]:
        cur = cur / part
        if cur.is_symlink() and not (sys.platform == "darwin" and str(cur) in _MACOS_SYSTEM_SYMLINKS):
            raise GeminiCLIError("symlink_rejected", f"Refusing symlink path: {cur}")
def read_regular_bytes(path: Path, limit: int) -> bytes:
    no_symlink(path.parent)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode) or st1.st_nlink != 1 or st1.st_size > limit:
            raise GeminiCLIError("invalid_file", f"File rejected (not regular/single-link or exceeds {limit}B): {path}")
        chunks, total = [], 0
        while (chunk := os.read(fd, 65536)):
            total += len(chunk)
            if total > limit:
                raise GeminiCLIError("file_too_large", f"File exceeds {limit}B: {path}")
            chunks.append(chunk)
        st2 = os.fstat(fd)
        if (st1.st_size, st1.st_mtime_ns) != (st2.st_size, st2.st_mtime_ns):
            raise GeminiCLIError("file_changed_during_read", f"File modified while reading: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)
def decode_strict_json(raw: bytes | str) -> Any:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        raise GeminiCLIError("invalid_json", f"Invalid JSON: {exc}") from None
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise GeminiCLIError("duplicate_json_key", f"Duplicate JSON key: {k}")
            out[k] = v
        return out
    def _no_const(tok: str) -> Any:
        raise GeminiCLIError("invalid_json_constant", f"Unsupported JSON constant: {tok}")
    try:
        return json.loads(text, object_pairs_hook=_no_dups, parse_constant=_no_const)
    except GeminiCLIError:
        raise
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise GeminiCLIError("invalid_json", f"Invalid JSON: {exc}") from None
def _read_json(path: Path, limit: int, *, default: Any = None, strict: bool = False) -> Any:
    if not path.exists():
        return default
    try:
        return decode_strict_json(read_regular_bytes(path, limit))
    except (GeminiCLIError, OSError):
        if strict:
            raise
        return default
def atomic_write_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
    no_symlink(path.parent)
    if path.is_symlink():
        raise GeminiCLIError("symlink_rejected", f"Refusing to overwrite symlink: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GeminiCLIError("write_failed", f"Could not create {path.parent}: {exc}") from exc
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    except OSError as exc:
        raise GeminiCLIError("write_failed", f"Could not create a temporary file next to {path}: {exc}") from exc
    try:
        gemini_ax._ax_best_effort(lambda: os.fchmod(fd, mode))
        try:
            view = memoryview(payload)
            while view:
                if (written := os.write(fd, view)) <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except OSError as exc:
        gemini_ax._ax_best_effort(tmp.unlink)
        raise GeminiCLIError("write_failed", f"Could not write {path}: {exc}") from exc
def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)
@contextmanager

def file_lock(path: Path, nonblocking: bool = False) -> Iterator[None]:
    no_symlink(path.parent)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise GeminiCLIError("lock_unavailable", f"Could not open lock {path}: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        except OSError as exc:
            raise GeminiCLIError("lock_unavailable", f"Could not lock {path}: {exc}") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
def resolve_tcc_python() -> str:
    cur_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    candidates: list[Path] = [Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"]
    for root in (Path("/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions"), Path("/Library/Frameworks/Python.framework/Versions"), Path("/opt/homebrew/Frameworks/Python.framework/Versions"), Path("/usr/local/Frameworks/Python.framework/Versions"),):
        if root.is_dir():
            candidates.extend(sorted(root.glob("*/Resources/Python.app/Contents/MacOS/Python"), key=lambda p: (p.parents[4].name == cur_ver if len(p.parents) > 4 else False, tuple(int(t) for t in re.split(r"[^0-9]+", p.parents[4].name) if t) if len(p.parents) > 4 else (), str(p),), reverse=True,))
    for s in dict.fromkeys(str(c) for c in candidates):
        if gemini_ax._ax_best_effort(lambda _s=s: Path(_s).is_file() and os.access(_s, os.X_OK) and os.stat(_s).st_nlink == 1, False):
            return s
    exe = os.path.realpath(sys.executable)
    if gemini_ax._ax_best_effort(lambda: os.access(exe, os.X_OK) and os.stat(exe).st_nlink == 1, False):
        return exe
    return shutil.which("python3") or "/usr/bin/python3"

class GeminiDesktopClient:
    """High-level standalone client around gemini_ax.MacOSAXBridge."""
    def __init__(self, state_dir: Path | str = DEFAULT_STATE_DIR, ax_driver: Any = None) -> None:
        self.state_dir, self._ax_driver = Path(state_dir).expanduser(), ax_driver
    def setup(self) -> None:
        os.umask(0o077)
        try:
            for d in (self.state_dir, *(self.state_dir / s for s in ("tasks", "outbox", "done"))):
                no_symlink(d)
                d.mkdir(parents=True, exist_ok=True)
                os.chmod(d, 0o700)
        except OSError as exc:
            raise GeminiCLIError("state_dir_unavailable", f"Could not prepare state directory {self.state_dir}: {exc}") from exc
    def ax(self) -> Any:
        if self._ax_driver is not None:
            return self._ax_driver
        if sys.platform != "darwin":
            raise GeminiCLIError("unsupported_platform", "Gemini.app automation requires macOS.")
        if (drv := gemini_ax.MacOSAXBridge.get_instance()) is None:
            raise GeminiCLIError("ax_bridge_unavailable", "Could not initialize the macOS Accessibility bridge.")
        return drv
    def probes(self) -> dict[str, Any]:
        if self._ax_driver is not None and hasattr(self._ax_driver, "probes"):
            return dict(self._ax_driver.probes())
        pid = gemini_ax.find_gemini_pid()
        return {"platform": sys.platform, "axTrusted": gemini_ax.is_ax_trusted(), "screenLocked": gemini_ax.is_screen_locked(), "geminiRunning": pid is not None, "geminiPid": pid}
    def require_ready_gui(self) -> tuple[Any, int]:
        p = self.probes()
        if not p.get("axTrusted"):
            raise GeminiCLIError("ax_not_trusted", "macOS Accessibility permission is not granted to this process. Enable your terminal app (or resolved TCC Python) in System Settings -> Privacy & Security -> Accessibility.")
        if p.get("screenLocked"):
            raise GeminiCLIError("screen_locked", "macOS screen is locked; GUI automation is paused.")
        if not p.get("geminiRunning") or not p.get("geminiPid"):
            raise GeminiCLIError("gemini_not_running", "Gemini.app is not running. Launch /Applications/Gemini.app first.")
        return self.ax(), int(p["geminiPid"])
    def ui_lock(self) -> Any:
        return file_lock(self.state_dir / ".gemini_ui.lock")
    @staticmethod
    def _refuse_hidden_without_window(drv: Any, pid: int) -> None:
        try:
            if bool(drv.is_hidden(pid)) and not bool(drv.has_usable_main_window(pid)):
                raise GeminiCLIError("app_hidden", "Gemini 窗口当前隐藏且已关闭，后台模式不会把它唤到前台；请先在菜单栏点一下 Gemini，让窗口出现后重试。")
        except (AttributeError, TypeError):
            return
    @contextmanager
    def ui_guard(self, drv: Any, pid: int) -> Iterator[None]:
        with self.ui_lock():
            with focus_guard(drv, pid):
                yield
    @contextmanager
    def _window_session(self, *, refuse_hidden_always: bool = False) -> Iterator[tuple[Any, int]]:
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        if refuse_hidden_always and drv.is_hidden(pid):
            raise GeminiCLIError("app_hidden", "Gemini 当前处于隐藏状态，文件夹菜单无法可靠读取；请先让窗口出现再重试。")
        with self.ui_guard(drv, pid):
            if not drv.ensure_main_window_silent(pid)[0]:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            yield drv, pid
    def config(self, *, strict: bool = False) -> dict[str, Any]:
        default_cfg: dict[str, Any] = {"schemaVersion": 1, "defaultModel": None, "defaultWorkspace": None}
        data = _read_json(self.state_dir / "config.json", 65536, strict=strict)
        return {**default_cfg, **data} if isinstance(data, dict) else default_cfg
    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with file_lock(self.state_dir / ".config.lock"):
            cfg = {**self.config(strict=True), **updates}
            atomic_write_json(self.state_dir / "config.json", cfg)
            return cfg
    def aliases(self, *, strict: bool = False) -> dict[str, list[str]]:
        data = _read_json(self.state_dir / "aliases.json", 262144, strict=strict)
        if not isinstance(data, dict):
            return {}
        out: dict[str, list[str]] = {}
        for k, v in data.items():
            if isinstance(k, str) and (picks := ([v] if isinstance(v, str) and v else ([x for x in v if isinstance(x, str) and x] if isinstance(v, list) else []))):
                out[k] = picks
        return out
    def save_alias_safe(self, requested: str, actual: str) -> None:
        try:
            self.save_alias(requested, actual)
        except (GeminiCLIError, OSError) as exc:
            print(f"gemini-desktop: warning: alias not saved: {exc}", file=sys.stderr)
    def save_alias(self, requested: str, actual: str) -> None:
        if not requested or not actual or requested == actual or actual in NEW_CHAT_TITLES:
            return
        with file_lock(self.state_dir / ".aliases.lock"):
            data = self.aliases(strict=True)
            if actual not in (cur := data.get(requested, [])):
                data[requested] = [*cur, actual][-6:]
                atomic_write_json(self.state_dir / "aliases.json", data)
    def resolve_chat_titles(self, title: str) -> list[str]:
        return list(dict.fromkeys(t for t in (*reversed(self.aliases().get(title, [])), title) if t))
    @staticmethod
    def _list_conversations_with_fallback(drv: Any, pid: int, *, max_sidebar: int | None = None, include_menubar: bool = False) -> tuple[dict[str, Any], bool]:
        try:
            info = drv.list_conversations(pid, include_menubar=include_menubar, max_sidebar=max_sidebar)
        except TypeError:
            return drv.list_conversations(pid), False
        valid = lambda d: [c for c in d.get("conversations", []) if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")]
        if not include_menubar and not valid(info):
            try:
                mb = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
            except TypeError:
                return info, False
            if (fallback := valid(mb)):
                return {**info, "conversations": fallback, "menubarFallback": True}, True
        return info, False
    def current_model(self) -> str:
        drv, pid = self.require_ready_gui()
        with self.ui_guard(drv, pid):
            name = drv.get_selected_model(pid)
        if not name:
            raise GeminiCLIError("model_unavailable", "Could not read the current model from Gemini.app.")
        return name
    def _press_model_menu_unlocked(self, pairs: tuple[tuple[str, str], ...]) -> None:
        last_err = ""
        for menubar, item in pairs:
            script = f'tell application "System Events" to tell process "Gemini" to click menu item "{item}" of menu 1 of menu bar item "{menubar}" of menu bar 1'
            try:
                proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
            except (subprocess.TimeoutExpired, OSError) as exc:
                last_err = str(exc)
                continue
            if proc.returncode == 0:
                return
            last_err = (proc.stderr or proc.stdout or "").strip()
            if "not authorized" in last_err.lower() or "not allowed" in last_err.lower():
                raise GeminiCLIError("automation_permission_denied", "System Events automation is not authorized. Grant Automation/Accessibility access to your terminal app in System Settings -> Privacy & Security -> Automation.")
        raise GeminiCLIError("model_menu_unavailable", f"Could not press the model menu item: {last_err}")
    def _cycle_model_to(self, target: str, *, direction: str = "next", max_steps: int = 8) -> tuple[str, int]:
        target_l = target.strip().lower()
        pairs = (("编辑", "上一个模型"), ("Edit", "Previous Model")) if direction == "prev" else (("编辑", "下一个模型"), ("Edit", "Next Model"))
        drv, pid = self.require_ready_gui()
        seen: list[str] = []
        with self.ui_guard(drv, pid):
            if (name_now := drv.get_selected_model(pid) or "").lower() == target_l:
                return name_now, 0
            for step in range(max_steps):
                self._press_model_menu_unlocked(pairs)
                time.sleep(0.35)
                if (name := drv.get_selected_model(pid) or "").lower() == target_l:
                    return name, step + 1
                if not seen or name != seen[-1]:
                    seen.append(name)
        raise GeminiCLIError("model_not_found", f"Model '{target}' not reachable after {max_steps} steps; saw: {', '.join(seen) or '(none)'}.")
    def set_model(self, target: str, *, direction: str = "next") -> dict[str, Any]:
        current = self.current_model()
        if current.lower() == target.strip().lower():
            return {"ok": True, "changed": False, "model": current}
        try:
            name, steps = self._cycle_model_to(target, direction=direction)
        except GeminiCLIError as exc:
            if exc.code == "model_not_found":
                gemini_ax._ax_best_effort(lambda: self._cycle_model_to(current, direction="next"))
            raise
        return {"ok": True, "changed": True, "from": current, "model": name, "steps": steps}
    def resolve_workspace(self, explicit: str | None, no_workspace: bool = False) -> tuple[str | None, bool]:
        if explicit:
            return explicit, True
        if not no_workspace and isinstance(default := self.config().get("defaultWorkspace"), str) and default.strip():
            if (p := Path(default).expanduser()).is_dir():
                return str(p), False
            print(f"gemini-desktop: warning: defaultWorkspace '{p}' is missing; continuing without a workspace", file=sys.stderr)
        return None, False
    def apply_default_model(self) -> dict[str, Any] | None:
        if not isinstance(dm := self.config().get("defaultModel"), str) or not dm.strip():
            return None
        try:
            current = self.current_model()
        except GeminiCLIError as exc:
            if exc.code == "model_unavailable":
                return None
            raise
        return None if current.lower() == dm.strip().lower() else self.set_model(dm)
    def _align_default_model(self, requested_title: str | None = None) -> dict[str, Any] | None:
        if not isinstance(dm := self.config().get("defaultModel"), str) or not dm.strip():
            return None
        drv, pid = self.require_ready_gui()
        if drv.is_hidden(pid):
            current = gemini_ax._ax_best_effort(lambda: drv.get_window_title(pid) or "", None)
            wanted = (set(self.resolve_chat_titles(requested_title)) | {requested_title}) if requested_title else set()
            if not current or not any(titles_match(w, current, mode="exact") for w in wanted):
                return None
        if not drv.has_usable_main_window(pid):
            with self.ui_guard(drv, pid):
                if not drv.ensure_main_window_silent(pid)[0]:
                    return None
        return self.apply_default_model()
    def _validated_path(self, subdir: str, task_id: str) -> Path:
        if not TASK_ID_RE.fullmatch(task_id):
            raise GeminiCLIError("invalid_task_id", f"Invalid task ID: {task_id}")
        return self.state_dir / subdir / f"{task_id}.json"
    def task_file(self, task_id: str) -> Path:
        return self._validated_path("tasks", task_id)
    def outbox_file(self, task_id: str) -> Path:
        return self._validated_path("outbox", task_id)
    def _task_lock(self, task_id: str) -> Any:
        self.task_file(task_id)
        return file_lock(self.state_dir / "tasks" / f".{task_id}.lock")
    def update_task(self, task_id: str, updates: dict[str, Any], *, base_record: dict[str, Any] | None = None, preserve_completed: bool = True, guard: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
        path = self.task_file(task_id)
        with self._task_lock(task_id):
            loaded = _read_json(path, TASK_RECORD_MAX_BYTES)
            current = loaded if (isinstance(loaded, dict) and loaded.get("taskId") == task_id) else (dict(base_record) if base_record is not None else {})
            if (guard is not None and not guard(current)) or (preserve_completed and current.get("status") == "completed" and current.get("reply") is not None):
                return current
            current.update(updates)
            atomic_write_json(path, current)
            return current
    def load_task(self, task_id: str) -> dict[str, Any]:
        path = self.task_file(task_id)
        if not path.exists():
            raise GeminiCLIError("task_not_found", f"Task not found: {task_id}")
        try:
            data = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
        except OSError as exc:
            raise GeminiCLIError("task_record_unreadable", f"Could not read task record {path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("taskId") != task_id:
            raise GeminiCLIError("corrupt_task_record", f"Corrupt task file: {path}")
        return data
    def list_tasks(self, limit: int = 30, status: str | None = None) -> list[dict[str, Any]]:
        self.setup()
        items: list[dict[str, Any]] = []
        for path in sorted((self.state_dir / "tasks").glob("*.json"), key=lambda p: gemini_ax._ax_best_effort(lambda: p.stat().st_mtime_ns, 0), reverse=True):
            if len(items) >= limit:
                break
            if path.name.startswith(".") or path.is_symlink():
                continue
            if isinstance(rec := _read_json(path, TASK_RECORD_MAX_BYTES), dict) and (status is None or rec.get("status") == status):
                items.append({k: rec.get(k) for k in ("taskId", "chat", "status", "channel", "createdAt", "updatedAt", "completedAt")})
        return items
    def reconcile_tasks(self, older_than_s: float, apply: bool = False) -> list[dict[str, Any]]:
        self.setup()
        now, out = datetime.now(timezone.utc), []
        for path in sorted((self.state_dir / "tasks").glob("*.json")):
            if path.name.startswith(".") or path.is_symlink():
                continue
            if not isinstance(rec := _read_json(path, TASK_RECORD_MAX_BYTES), dict) or rec.get("status") != "in_flight":
                continue
            if not (tid := str(rec.get("taskId") or "")) or not TASK_ID_RE.fullmatch(tid):
                continue
            stamp = rec.get("updatedAt") or rec.get("createdAt")
            if (age_s := iso_age_seconds(stamp)) is None:
                age_s = (now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)).total_seconds()
            if age_s < older_than_s:
                continue
            reason = "chat_deleted" if rec.get("lastLookupError") == "conversation_not_found" else "stale_inactive"
            entry: dict[str, Any] = {"taskId": tid, "chat": rec.get("chat"), "updatedAt": stamp, "ageSeconds": int(age_s), "action": "abandon", "reason": reason}
            outbox = self.state_dir / "outbox" / f"{tid}.json"
            if outbox.exists() and not outbox.is_symlink():
                entry["action"], entry["reason"] = "skip", "outbox_pending"
            elif apply:
                ts = now_iso()
                updated = self.update_task(tid, {"status": "abandoned", "previousStatus": "in_flight", "abandonedAt": ts, "abandonedReason": reason, "updatedAt": ts}, base_record=rec, guard=lambda cur, _tid=tid: cur.get("status") == "in_flight" and not (self.state_dir / "outbox" / f"{_tid}.json").exists() and ((a := iso_age_seconds(cur.get("updatedAt") or cur.get("createdAt"))) is None or a >= older_than_s),)
                if updated.get("status") != "abandoned":
                    entry["action"], entry["reason"] = "skip", "changed_during_reconcile"
            out.append(entry)
        return out
    def list_chats(self, include_menubar: bool = False, max_sidebar: int | None = None) -> dict[str, Any]:
        self.setup()
        with self._window_session() as (drv, pid):
            return self._list_conversations_with_fallback(drv, pid, max_sidebar=max_sidebar, include_menubar=include_menubar)[0]
    def list_folders(self) -> list[dict[str, Any]]:
        self.setup()
        with self._window_session(refuse_hidden_always=True) as (drv, pid):
            return [f if isinstance(f, dict) else {"name": str(f), "path": None} for f in drv.list_bookmarked_folders(pid)]
    def create_chat(self, title: str, *, workspace: str | None = None, workspace_required: bool = True, init_prompt: str | None = None, wait_sec: float = 35.0, rename: bool = False, wait_for_reply: bool = True) -> dict[str, Any]:
        self.setup()
        if not (clean_title := title.strip()):
            raise GeminiCLIError("invalid_title", "Chat title cannot be empty.")
        ws_path: str | None = None
        if workspace:
            if not (p := Path(workspace).expanduser().resolve()).is_dir():
                raise GeminiCLIError("workspace_not_found", f"Workspace directory does not exist: {p}")
            ws_path = str(p)
        drv, pid = self.require_ready_gui()
        with self.ui_guard(drv, pid):
            ok, final_title, detail = drv.create_task_conversation(pid, target_title=clean_title, init_prompt=init_prompt or clean_title, workspace_path=ws_path, workspace_required=workspace_required, wait_s=wait_sec, rename=rename, wait_for_reply=wait_for_reply, title_settle=TITLE_REWRITE_SETTLE_SEC)
        if not ok:
            if final_title == "init_requires_confirmation":
                raise GeminiCLIError("needs_attention", "New chat is waiting on a manual confirmation card in Gemini.app.", exit_code=EXIT_NEEDS_ATTENTION)
            raise GeminiCLIError(final_title or "create_chat_failed", f"Failed to create chat: {final_title} ({detail})")
        if detail == "auto_title_pending":
            final_title = clean_title
        elif final_title and final_title != clean_title:
            self.save_alias_safe(clean_title, final_title)
        return {"ok": True, "requestedTitle": clean_title, "chat": final_title, "renameStatus": detail, "workspace": ws_path}
    @staticmethod
    def _title_has_exact_task_marker(title: str, tid: str) -> bool:
        b = r"A-Za-z0-9_.\-…⋯"
        return bool(title and tid) and (f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}" in title or re.search(rf"(?:^|[^{b}])taskId={re.escape(tid)}(?![{b}])", title) is not None)
    @classmethod
    def _titles_containing_task_id(cls, titles: list[str], tid: str) -> list[str]:
        if not tid:
            return []
        if (hits := [t for t in titles if isinstance(t, str) and cls._title_has_exact_task_marker(t, tid)]):
            return list(dict.fromkeys(hits))
        if re.fullmatch(r"\d{8}-\d{6}-[0-9A-Za-z]+", tid):
            pat = re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(tid)}(?![A-Za-z0-9_.-])")
            return list(dict.fromkeys(t for t in titles if isinstance(t, str) and pat.search(t)))
        return []
    @staticmethod
    def _poll_starts_with_seed(poll: dict[str, Any], seed: str) -> bool:
        if not (want := seed.strip()):
            return False
        if isinstance(chunks := poll.get("chunks"), list) and (first := next((str(c).strip() for c in chunks if c is not None and str(c).strip()), "")):
            return first == want or first.startswith(want + "\n")
        body = str(poll.get("text") or "").strip()
        return bool(body) and (body == want or body.startswith(want + "\n"))
    def _open_any_title(self, drv: Any, pid: int, titles: list[str]) -> tuple[bool, str, str]:
        return self._open_task_chat(drv, pid, titles, (), [])[:3]
    def _open_task_chat(self, drv: Any, pid: int, titles: list[str], marker: tuple[str, ...], own_titles: list[str]) -> tuple[bool, str, str, dict[str, Any] | None]:
        last_reason, last_idx, own_exact = "conversation_not_found", len(titles) - 1, set(own_titles)
        for idx, cand in enumerate(titles):
            with focus_guard(drv, pid):
                try:
                    ok, reason = drv.open_conversation(pid, cand, deep=(idx == last_idx))
                except TypeError:
                    ok, reason = drv.open_conversation(pid, cand)
            if not ok:
                if reason == "ambiguous_title":
                    return False, "", reason, None
                last_reason = reason
                continue
            actual = drv.get_window_title(pid) or ""
            if not titles_match(cand, actual):
                last_reason = "title_verification_failed"
                continue
            if not marker or any(titles_match(t, cand, mode="exact") for t in own_exact):
                return True, actual or cand, reason, None
            probe = drv.poll_conversation(pid)
            if any(m and m in " ".join(str(probe.get("text") or "").split()) for m in marker):
                return True, actual or cand, reason, probe
            last_reason = f"title_mismatch:{actual or '(empty)'}"
        return False, "", last_reason, None
    @staticmethod
    def _is_fresh_task(record: dict[str, Any], window_sec: float = 900.0) -> bool:
        return isinstance(created := record.get("createdAt"), str) and (age_s := iso_age_seconds(created)) is not None and age_s <= window_sec
    def _recent_chat_titles(self, drv: Any, pid: int, limit: int = 5) -> list[str]:
        collect = lambda info, skip_p: list(dict.fromkeys(str(c["title"]) for c in info.get("conversations", []) if isinstance(c, dict) and c.get("title") and not (skip_p and c.get("pinned"))))[:limit]
        info, used_fb = self._list_conversations_with_fallback(drv, pid, max_sidebar=max(limit * 4, 40))
        out = collect(info, not used_fb)
        return out if (out or used_fb) else collect(self._list_conversations_with_fallback(drv, pid, max_sidebar=0, include_menubar=True)[0], False)
    def open_chat(self, chat_title: str) -> dict[str, Any]:
        self.setup()
        with self._window_session() as (drv, pid):
            ok, actual, reason = self._open_any_title(drv, pid, self.resolve_chat_titles(chat_title))
        if not ok:
            raise GeminiCLIError(reason, f"Failed to open chat '{chat_title}': {reason}")
        return {"ok": True, "chat": actual, "method": reason}
    def read_chat(self, chat_title: str | None = None) -> dict[str, Any]:
        self.setup()
        titles = self.resolve_chat_titles(chat_title) if chat_title else []
        with self._window_session() as (drv, pid):
            if titles:
                ok, _, reason = self._open_any_title(drv, pid, titles)
                if not ok:
                    raise GeminiCLIError(reason, f"Failed to open chat '{chat_title}': {reason}")
            poll = drv.poll_conversation(pid)
        actual = str(poll.get("window_title") or "")
        if titles and not any(titles_match(t, actual) for t in titles):
            raise GeminiCLIError("title_verification_failed", f"Expected window title '{chat_title}', got '{actual}'.")
        return {"ok": True, **poll}
    def _attach_completed_outputs(self, result: dict[str, Any], *, out_path: str | None, on_done_cmd: str | None) -> None:
        if out_path:
            raw_out = Path(out_path).expanduser()
            no_symlink(raw_out.parent)
            out_p = raw_out.parent.resolve() / raw_out.name
            atomic_write_bytes(out_p, ((result.get("reply") or "") + "\n").encode("utf-8"), mode=0o644)
            result["outFile"] = str(out_p)
        if on_done_cmd:
            result["onDone"] = self._run_on_done(on_done_cmd, result)
            if result["onDone"]["exitCode"] != 0:
                print(f"gemini-desktop: warning: --on-done exited {result['onDone']['exitCode']}", file=sys.stderr)
    def _run_on_done(self, cmd: str, result: dict[str, Any]) -> dict[str, Any]:
        env = {**os.environ, "GEMINI_TASK_ID": str(result.get("taskId") or ""), "GEMINI_CHAT": str(result.get("chat") or ""), "GEMINI_STATUS": str(result.get("status") or ""), "GEMINI_CHANNEL": str(result.get("channel") or "")}
        try:
            proc = subprocess.run(["/bin/sh", "-c", cmd], input=str(result.get("reply") or ""), text=True, encoding="utf-8", capture_output=True, timeout=60, env=env)
            return {"command": cmd, "exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        except subprocess.TimeoutExpired:
            return {"command": cmd, "exitCode": 124, "stdout": "", "stderr": "on-done command timed out after 60s"}
        except OSError as exc:
            return {"command": cmd, "exitCode": 125, "stdout": "", "stderr": str(exc)}
    def _attach_workspace_for_existing(self, drv: Any, pid: int, ws_path: str, *, workspace_required: bool) -> None:
        if drv.is_hidden(pid):
            msg = "Gemini 处于隐藏状态，无法附加工作区；请先让 Gemini 窗口出现再重试"
            if workspace_required:
                raise GeminiCLIError("workspace_attach_failed", msg)
            print(f"gemini-desktop: warning: {msg}; continuing without it", file=sys.stderr)
            return
        ok_ws, ws_reason = drv.attach_workspace_folder(pid, ws_path, allow_default_removal=False)
        if not ok_ws:
            msg = f"Workspace '{ws_path}' not attached: {ws_reason}"
            if workspace_required:
                raise GeminiCLIError("workspace_attach_failed", msg)
            print(f"gemini-desktop: warning: {msg}; continuing without it", file=sys.stderr)
        elif ws_reason == "attached_unverified":
            print(f"gemini-desktop: warning: workspace '{ws_path}' attach could not be verified from the UI; continuing", file=sys.stderr)
    def _verify_dispatch_window_unlocked(self, drv: Any, pid: int, poll: dict[str, Any], st: _DispatchState) -> dict[str, Any]:
        active = str(poll.get("window_title") or "")
        seed_matches = st.is_seeded and self._poll_starts_with_seed(poll, st.requested_title)
        hijacked = lambda t: (st.is_seeded and st.title_confirmed and (not t or t in NEW_CHAT_TITLES)) or (bool(t) and t not in NEW_CHAT_TITLES and not titles_match(st.chat_title, t))
        if st.is_fresh and not seed_matches and hijacked(active):
            if not self._open_any_title(drv, pid, list(dict.fromkeys([st.chat_title, *self.resolve_chat_titles(st.requested_title)])))[0]:
                raise GeminiCLIError("fresh_chat_lost", "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。")
            poll = drv.poll_conversation(pid)
            if hijacked(active := str(poll.get("window_title") or "")):
                raise GeminiCLIError("fresh_chat_lost", "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。")
        if st.is_fresh:
            if active and active not in NEW_CHAT_TITLES:
                if active != st.chat_title:
                    self.save_alias_safe(st.requested_title, active)
                st.chat_title, st.title_confirmed = active, True
        elif not titles_match(st.chat_title, active):
            raise GeminiCLIError("title_verification_failed", f"Expected '{st.chat_title}', active window is '{active}'.")
        elif active and active != st.chat_title:
            self.save_alias_safe(st.requested_title, active)
            st.chat_title = active
        return poll
    def _advance_dispatch_unlocked(self, drv: Any, pid: int, st: _DispatchState, *, create_if_missing: bool, rename_on_create: bool, workspace_required: bool, busy_wait_timeout: float) -> bool:
        if st.phase == "dedupe":
            found, st.prefix_only_match = False, False
            if not st.force_create:
                info, _ = self._list_conversations_with_fallback(drv, pid, max_sidebar=80)
                existing = {c["title"] for c in info.get("conversations", []) if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")}
                if info.get("currentTitle"):
                    existing.add(str(info["currentTitle"]))
                wanted = set(self.resolve_chat_titles(st.requested_title)) | {st.chat_title}
                exact = any(titles_match(w, e, mode="exact") for w in wanted for e in existing)
                found = exact or any(titles_match(w, e) for w in wanted for e in existing)
                st.prefix_only_match = found and not exact
            if found:
                st.phase = "open"
            elif rename_on_create:
                st.phase = "rename_create"
                return False
            else:
                ok_prep, prep_reason = drv.prepare_new_task_conversation(pid, workspace_path=st.ws_path, workspace_required=workspace_required)
                if not ok_prep:
                    raise GeminiCLIError(prep_reason, _HIDDEN_WINDOW_MSG if prep_reason in ("app_hidden", "app_not_full_view") else f"Could not create a new chat: {prep_reason}.")
                st.origin, st.just_created, st.title_confirmed = "fresh", True, False
                st.chat_title, st.phase, st.deadline = st.requested_title, "ready", time.monotonic() + max(1.0, float(busy_wait_timeout))
        if st.phase == "open":
            ok_open, opened_title, open_reason = self._open_any_title(drv, pid, list(dict.fromkeys([st.chat_title, *self.resolve_chat_titles(st.requested_title)])))
            if not ok_open:
                if create_if_missing and st.prefix_only_match and open_reason in ("title_verification_failed", "conversation_not_found"):
                    st.force_create, st.phase = True, "dedupe"
                    return True
                raise GeminiCLIError(open_reason, f"Could not open chat '{st.chat_title}': {open_reason}")
            if opened_title and opened_title != st.chat_title:
                self.save_alias_safe(st.requested_title, opened_title)
                st.chat_title = opened_title
            st.phase = "ready"
        return False
    def dispatch_task(self, chat_title: str, message: str, *, task_id: str | None = None, reply_mode: str = "ax", raw_mode: bool = False, create_if_missing: bool = False, workspace: str | None = None, workspace_required: bool = False, rename_on_create: bool = False, wait_for_reply_on_create: bool = True, fail_if_busy: bool = False, busy_wait_timeout: float = 60.0, poll_interval: float = 1.5, max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES, max_message_lines: int = DEFAULT_MAX_MESSAGE_LINES,) -> dict[str, Any]:
        self.setup()
        req = (chat_title or "").strip()
        resolved_titles = self.resolve_chat_titles(req)
        if not req or not resolved_titles:
            raise GeminiCLIError("invalid_chat", "Chat title cannot be empty.")
        if not message or not message.strip() or "\x00" in message:
            raise GeminiCLIError("invalid_message", "Message must be non-empty UTF-8 text without NUL bytes.")
        if len(message.encode("utf-8")) > max_message_bytes or len(message.splitlines()) > max_message_lines:
            raise GeminiCLIError("message_limit_exceeded", f"Message exceeds limit ({max_message_bytes} bytes / {max_message_lines} lines).")
        if reply_mode not in ("auto", "outbox", "ax"):
            raise GeminiCLIError("invalid_reply_mode", f"Unsupported reply mode: {reply_mode}")
        tid = task_id or make_task_id()
        if not TASK_ID_RE.fullmatch(tid):
            raise GeminiCLIError("invalid_task_id", f"Invalid task ID: {tid}")
        if self.task_file(tid).exists():
            raise GeminiCLIError("duplicate_task_id", f"Task ID already exists: {tid}")
        ws_path: str | None = None
        if workspace:
            if not (p := Path(workspace).expanduser().resolve()).is_dir():
                raise GeminiCLIError("workspace_not_found", f"Workspace directory does not exist: {p}")
            ws_path = str(p)
        self._align_default_model(req)
        with self._task_lock(tid):
            if self.task_file(tid).exists():
                raise GeminiCLIError("duplicate_task_id", f"Task ID already exists: {tid}")
            st = _DispatchState(req, resolved_titles[0], tid, ws_path, "dedupe" if create_if_missing else "open", deadline=time.monotonic() + max(1.0, float(busy_wait_timeout)))
            poll, sub_reason = {}, ""
            while True:
                with self._window_session() as (drv, pid):
                    if self._advance_dispatch_unlocked(drv, pid, st, create_if_missing=create_if_missing, rename_on_create=rename_on_create, workspace_required=workspace_required, busy_wait_timeout=busy_wait_timeout):
                        continue
                    if st.phase == "ready":
                        poll = self._verify_dispatch_window_unlocked(drv, pid, drv.poll_conversation(pid), st)
                        if poll.get("confirmation_card"):
                            raise GeminiCLIError("needs_attention", f"Chat '{st.chat_title}' is waiting on a manual confirmation card ({poll.get('confirmation_card')}).", exit_code=EXIT_NEEDS_ATTENTION)
                        if poll.get("busy"):
                            if (fail_if_busy and not st.just_created) or time.monotonic() >= st.deadline:
                                raise GeminiCLIError("chat_busy", f"Chat '{st.chat_title}' is currently busy generating a response.", exit_code=EXIT_BUSY)
                            if not st.is_fresh:
                                st.phase = "open"
                        else:
                            st.just_created = False
                            if st.ws_path and not st.is_fresh:
                                self._attach_workspace_for_existing(drv, pid, st.ws_path, workspace_required=workspace_required)
                            prompt = message if raw_mode else build_framed_prompt(st.tid, message, self.outbox_file(st.tid), reply_mode=reply_mode, title_hint=st.chat_title if st.is_fresh else "")
                            ok_sub, sub_reason = drv.write_prompt_and_submit(pid, prompt)
                            if not ok_sub:
                                raise GeminiCLIError(sub_reason, f"Failed to submit prompt to '{st.chat_title}': {sub_reason}", exit_code=EXIT_BUSY if sub_reason == "chat_busy" else EXIT_ERROR)
                            if st.is_fresh:
                                named = drv.wait_for_chat_title(pid, timeout_s=3.0)
                                st.title_confirmed = bool(named) or st.title_confirmed
                                if named:
                                    self.save_alias_safe(st.requested_title, named)
                                    st.chat_title = named
                            break
                if st.phase == "rename_create":
                    created = self.create_chat(st.requested_title, workspace=st.ws_path, workspace_required=workspace_required, rename=True, wait_for_reply=wait_for_reply_on_create)
                    st.chat_title, st.title_confirmed = created["chat"], created.get("renameStatus") != "auto_title_pending"
                    st.origin, st.just_created, st.phase, st.deadline = "seeded", True, "ready", time.monotonic() + max(1.0, float(busy_wait_timeout))
                    continue
                time.sleep(min(poll_interval, 2.0))
            now_ts = now_iso()
            record: dict[str, Any] = {"schemaVersion": 1, "taskId": tid, "chat": st.chat_title, "requestedChat": st.requested_title, "titleConfirmed": st.title_confirmed, "status": "in_flight", "replyMode": reply_mode, "rawMode": raw_mode, "sentMessage": message if raw_mode else "", "outboxPath": str(self.outbox_file(tid)), "submitDetail": sub_reason, "baselineTextLen": len(str(poll.get("text") or "")), "baselineChunks": clip_baseline_chunks(poll.get("chunks")), "createdAt": now_ts, "updatedAt": now_ts, "completedAt": None, "channel": None, "reply": None,}
            atomic_write_json(self.task_file(tid), record)
            return record
    def _scan_recent_sidebar(self, drv: Any, pid: int) -> tuple[list[tuple[str, Any]], list[str], set[str], bool, str]:
        observed_rows, seen_titles, sidebar_titles, sidebar_ok, cur_title = [], [], set(), False, ""
        try:
            with self.ui_guard(drv, pid):
                conv_info, _ = self._list_conversations_with_fallback(drv, pid, max_sidebar=40)
            sidebar_ok, cur_title = True, str(conv_info.get("currentTitle") or "")
            for c in conv_info.get("conversations", []):
                if isinstance(c, dict) and isinstance(t := c.get("title"), str) and t:
                    sidebar_titles.add(t)
                    if len(seen_titles) < 10 and t not in seen_titles:
                        seen_titles.append(t)
                    observed_rows.append((t, c.get("badge")))
        except Exception:
            observed_rows.clear()
        return observed_rows, seen_titles, sidebar_titles, sidebar_ok, cur_title
    def _task_match_context(self, record: dict[str, Any]) -> tuple[list[str], list[str], tuple[str, ...]]:
        tid, chat_title, req = record["taskId"], record["chat"], str(record.get("requestedChat") or record["chat"])
        resolved = self.resolve_chat_titles(req)
        candidates = list(dict.fromkeys([chat_title, *resolved])) if chat_title != req else resolved
        own_titles = list(dict.fromkeys([*([chat_title] if record.get("titleConfirmed", True) else []), *(t for t in (record.get("observedTitles") or []) if isinstance(t, str) and t)]))
        if not bool(record.get("rawMode", False)):
            markers: tuple[str, ...] = (f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}", f"{SENTINEL_DONE_PREFIX}{tid}{SENTINEL_SUFFIX}")
        else:
            sent = " ".join(str(record.get("sentMessage") or "").split())
            markers = (sent[:120],) if len(sent) >= 24 else ()
        return candidates, own_titles, markers
    def _persist_task(self, record: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        record.update(self.update_task(record["taskId"], updates, base_record=record))
        return record
    def _complete_task(self, record: dict[str, Any], channel: str, reply: str) -> dict[str, Any]:
        ts = now_iso()
        return self._persist_task(record, {"status": "completed", "channel": channel, "reply": reply, "completedAt": ts, "updatedAt": ts, "lastLookupError": None})
    def _reset_task_clocks(self, record: dict[str, Any], *, status: str = "in_flight", clear_lookup_error: bool = False, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        u: dict[str, Any] = {"status": status, "idleSince": None, "stableSince": None, "stableCount": 0, "lastReplyHash": None, "updatedAt": now_iso(), **(extra or {})}
        if clear_lookup_error:
            u["lastLookupError"] = None
        return self._persist_task(record, u)
    def _complete_from_outbox(self, record: dict[str, Any], *, max_bytes: int, max_lines: int) -> dict[str, Any] | None:
        if bool(record.get("rawMode", False)):
            return None
        tid = record["taskId"]
        data = _read_json(self.outbox_file(tid), max(max_bytes * 2, DEFAULT_MAX_RECEIPT_BYTES))
        if not isinstance(data, dict) or data.get("taskId") != tid or not isinstance(msg := data.get("message"), str) or not msg.strip() or "\x00" in msg:
            return None
        res = self._complete_task(record, "outbox_json", clip_to_limits(msg.strip(), max_bytes=max_bytes, max_lines=max_lines))
        gemini_ax._ax_best_effort(lambda: os.replace(self.outbox_file(tid), self.state_dir / "done" / f"{tid}.outbox.json"))
        return res
    def _record_lookup_failure(self, record: dict[str, Any], reason: str, seen_titles: list[str]) -> dict[str, Any]:
        ts = now_iso()
        return self._persist_task(record, {"lastLookupError": reason, "lastSeenTitles": seen_titles, "lastLookupAt": ts, "lookupFailures": int(record.get("lookupFailures") or 0) + 1, "updatedAt": ts})
    def _probe_recent_task_chat(self, drv: Any, pid: int, record: dict[str, Any], *, candidates: list[str], task_marker: tuple[str, ...]) -> tuple[bool, str, dict[str, Any] | None, list[str]]:
        if not task_marker:
            return False, "conversation_not_found", None, candidates
        for recent in self._recent_chat_titles(drv, pid, limit=5):
            if recent and any(titles_match(c, recent) for c in candidates):
                continue
            ok_try, opened_title, reason_try = self._open_any_title(drv, pid, [recent])
            if not ok_try:
                continue
            cand_probe = drv.poll_conversation(pid)
            if any(m and m in " ".join(str(cand_probe.get("text") or "").split()) for m in task_marker):
                resolved = opened_title or recent
                self.save_alias_safe(str(record.get("requestedChat") or record["chat"]), resolved)
                return True, reason_try, cand_probe, [resolved, *candidates]
        return False, "conversation_not_found", None, candidates
    def _open_and_poll_task_unlocked(self, drv: Any, pid: int, record: dict[str, Any], *, candidates: list[str], own_titles: list[str], task_marker: tuple[str, ...], sidebar_ok: bool, sidebar_titles: set[str], current_win_title: str,) -> tuple[bool, str, bool, str, dict[str, Any], list[str]]:
        try:
            self._refuse_hidden_without_window(drv, pid)
            ok_win, _ = drv.ensure_main_window_silent(pid)
        except GeminiCLIError as exc:
            return False, exc.code, False, "conversation_not_found", {}, candidates
        if not ok_win:
            return False, "no_main_window", False, "conversation_not_found", {}, candidates
        is_own = lambda t: bool(t) and any(titles_match(c, t) for c in own_titles)
        ok_open, open_reason, probe, tried_recent = False, "conversation_not_found", None, False
        if sidebar_ok and self._is_fresh_task(record) and not any(is_own(t) for t in sidebar_titles) and not is_own(current_win_title):
            tried_recent = True
            ok_open, open_reason, probe, candidates = self._probe_recent_task_chat(drv, pid, record, candidates=candidates, task_marker=task_marker)
        if not ok_open:
            ok_open, _, open_reason, verified_probe = self._open_task_chat(drv, pid, candidates, task_marker, own_titles)
            if ok_open and verified_probe is not None:
                probe = verified_probe
        if not ok_open and not tried_recent and self._is_fresh_task(record) and open_reason not in ("ambiguous_title", "app_hidden", "app_not_full_view"):
            p_ok, p_reason, p_poll, p_cands = self._probe_recent_task_chat(drv, pid, record, candidates=candidates, task_marker=task_marker)
            if p_ok:
                ok_open, open_reason, probe, candidates = True, p_reason, p_poll, p_cands
        return True, "", ok_open, open_reason, ((probe if probe is not None else drv.poll_conversation(pid)) if ok_open else {}), candidates
    def check_task_once(self, record: dict[str, Any], *, grace_seconds: float = 4.0, max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES, max_lines: int = DEFAULT_MAX_MESSAGE_LINES) -> dict[str, Any]:
        if record.get("status") == "completed" and record.get("reply") is not None:
            return record
        candidates, own_titles, task_marker = self._task_match_context(record)
        if (outbox_res := self._complete_from_outbox(record, max_bytes=max_bytes, max_lines=max_lines)) is not None:
            return outbox_res
        drv, pid = self.require_ready_gui()
        observed_rows, seen_titles, sidebar_titles, sidebar_ok, current_win_title = self._scan_recent_sidebar(drv, pid)
        if not record.get("rawMode", False) and (tid_titles := self._titles_containing_task_id(sorted(sidebar_titles), tid := record["taskId"])):
            candidates = list(dict.fromkeys([*tid_titles, *candidates]))
            if (marked := [t for t in tid_titles if self._title_has_exact_task_marker(t, tid)]):
                own_titles = list(dict.fromkeys([*marked, *own_titles]))
        matched_rows = [(t, b) for t, b in observed_rows if t and any(titles_match(c, t) for c in own_titles)]
        badge = None
        if len(matched_rows) == 1:
            rt, rb = matched_rows[0]
            if any(titles_match(c, rt, mode="exact") for c in own_titles) or any(c.endswith(("…", "...")) and titles_match(c, rt, mode="ellipsis") for c in own_titles):
                badge = rb
        if badge == "needs_attention":
            return self._reset_task_clocks(record, status="needs_attention")
        if badge == "in_progress":
            return self._reset_task_clocks(record) if (record.get("status") != "in_flight" or any(record.get(k) for k in ("idleSince", "stableSince", "lastReplyHash"))) else record
        eff_grace = 0.0 if (record.get("replyMode", "auto") == "ax" and badge == "ready") else grace_seconds
        if eff_grace > 0 and record.get("status") != "needs_attention":
            elapsed = iso_age_seconds(record.get("idleSince")) if record.get("idleSince") else None
            if elapsed is None or elapsed < 0:
                return self._persist_task(record, {"idleSince": now_iso(), "updatedAt": now_iso()})
            if elapsed < eff_grace:
                return record
        if (outbox_res := self._complete_from_outbox(record, max_bytes=max_bytes, max_lines=max_lines)) is not None:
            return outbox_res
        with self.ui_guard(drv, pid):
            ok_win, win_failure, ok_open, open_reason, poll, candidates = self._open_and_poll_task_unlocked(drv, pid, record, candidates=candidates, own_titles=own_titles, task_marker=task_marker, sidebar_ok=sidebar_ok, sidebar_titles=sidebar_titles, current_win_title=current_win_title,)
        if not ok_win:
            return self._record_lookup_failure(record, win_failure, seen_titles)
        if not ok_open:
            return self._record_lookup_failure(record, open_reason or "conversation_not_found", seen_titles)
        active_now = str(poll.get("window_title") or "")
        if not any(titles_match(t, active_now) for t in candidates) and not any(m and m in " ".join(str(poll.get("text") or "").split()) for m in task_marker):
            return self._record_lookup_failure(record, f"title_mismatch:{active_now or '(empty)'}", seen_titles)
        updates: dict[str, Any] = {}
        if active_now and active_now != record["chat"] and active_now not in NEW_CHAT_TITLES:
            self.save_alias_safe(str(record.get("requestedChat") or record["chat"]), active_now)
            updates["chat"] = active_now
        observed = list(dict.fromkeys(t for t in [active_now, *record.get("observedTitles", [])] if t and t not in NEW_CHAT_TITLES))[:6]
        if observed != list(record.get("observedTitles") or []):
            updates["observedTitles"] = observed
        if updates or record.get("lastLookupError"):
            self._persist_task(record, {**updates, "lastLookupError": None, "updatedAt": now_iso()})
        if poll.get("confirmation_card"):
            return self._reset_task_clocks(record, status="needs_attention", clear_lookup_error=True, extra={"confirmationCard": poll.get("confirmation_card")})
        if record.get("status") == "needs_attention":
            self._persist_task(record, {"status": "in_flight", "confirmationCard": None, "updatedAt": now_iso()})
        if poll.get("busy"):
            return self._reset_task_clocks(record, clear_lookup_error=True) if (record.get("status") != "in_flight" or any(record.get(k) for k in ("lastLookupError", "idleSince", "stableSince", "lastReplyHash"))) else record
        raw_mode = bool(record.get("rawMode", False))
        has_sentinel, reply_text = extract_gemini_reply(poll_text=str(poll.get("text") or ""), task_id=record["taskId"], baseline_chunks=record.get("baselineChunks"), current_chunks=poll.get("chunks"), raw_mode=raw_mode, sent_message=str(record.get("sentMessage") or ""), max_bytes=max_bytes, max_lines=max_lines,)
        if poll.get("truncated") and not has_sentinel:
            return self._persist_task(record, {"lastLookupError": "ax_tree_truncated", "stableSince": None, "stableCount": 0, "lastReplyHash": None, "updatedAt": now_iso()})
        if not reply_text:
            return record
        poll_text = str(poll.get("text") or "")
        if not has_sentinel and f"{SENTINEL_START_PREFIX}{record['taskId']}{SENTINEL_SUFFIX}" not in poll_text and len(poll_text) <= int(record.get("baselineTextLen") or 0) + 4:
            if not raw_mode or reply_text.strip() in {str(c).strip() for c in (record.get("baselineChunks") or [])}:
                return record
        if has_sentinel:
            return self._complete_task(record, "ax_sentinel", reply_text)
        reply_hash, stable_since = hashlib.sha256(reply_text.encode("utf-8")).hexdigest(), str(record.get("stableSince") or "")
        if not (record.get("lastReplyHash") == reply_hash and stable_since):
            return self._persist_task(record, {"stableSince": now_iso(), "stableCount": 1, "lastReplyHash": reply_hash, "updatedAt": now_iso()})
        stable_count, elapsed = int(record.get("stableCount") or 0) + 1, iso_age_seconds(stable_since)
        if elapsed is None or elapsed < 0:
            stable_count, elapsed = 1, 0.0
            self._persist_task(record, {"stableSince": now_iso(), "updatedAt": now_iso()})
        has_copy = bool(poll.get("has_copy_button"))
        min_count, min_sec = (((2, RAW_STABLE_SEC_WITH_COPY) if has_copy else (3, RAW_STABLE_SEC_NO_COPY)) if raw_mode else ((3, NO_SENTINEL_STABLE_SEC_WITH_COPY) if has_copy else (4, NO_SENTINEL_STABLE_SEC_NO_COPY)))
        return self._complete_task(record, "ax_stable", reply_text) if (stable_count >= min_count and elapsed >= min_sec) else self._persist_task(record, {"stableCount": stable_count, "updatedAt": now_iso()})
    def wait_for_task(self, task_id: str, *, timeout: float = 600.0, poll_interval: float = 1.5, grace_seconds: float = 4.0, wait_attention: bool = False, out_path: str | None = None, on_done_cmd: str | None = None, max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES, max_lines: int = DEFAULT_MAX_MESSAGE_LINES,) -> tuple[int, dict[str, Any]]:
        record, started, attention_warned = self.load_task(task_id), time.monotonic(), False
        deadline = started + max(1.0, float(timeout))
        def _completed(rec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            result: dict[str, Any] = {"ok": True, "taskId": task_id, "chat": rec["chat"], "status": "completed", "channel": rec.get("channel"), "durationMs": round((time.monotonic() - started) * 1000.0, 1), "reply": rec.get("reply") or ""}
            self._attach_completed_outputs(result, out_path=out_path, on_done_cmd=on_done_cmd)
            return EXIT_OK, result
        while True:
            try:
                record = self.load_task(task_id)
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _completed(record)
            except GeminiCLIError:
                pass
            record = self.check_task_once(record, grace_seconds=grace_seconds, max_bytes=max_bytes, max_lines=max_lines)
            status = record.get("status")
            if status == "completed":
                return _completed(record)
            if status == "needs_attention":
                if not wait_attention:
                    return EXIT_NEEDS_ATTENTION, {"ok": False, "taskId": task_id, "chat": record["chat"], "status": "needs_attention", "confirmationCard": record.get("confirmationCard"), "message": f"Chat '{record['chat']}' requires manual confirmation in Gemini.app. After confirming, run: gemini-desktop poll {task_id} --wait"}
                if not attention_warned:
                    attention_warned = True
                    print(f"[gemini-desktop] Waiting for manual confirmation in Gemini.app chat '{record['chat']}'...", file=sys.stderr, flush=True)
            if time.monotonic() >= deadline:
                record.update(self.update_task(task_id, {"status": "timeout", "updatedAt": now_iso()}, base_record=record))
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _completed(record)
                err_suffix = f" (lastLookupError={record['lastLookupError']})" if record.get("lastLookupError") else ""
                res: dict[str, Any] = {"ok": False, "taskId": task_id, "chat": record["chat"], "status": "timeout", "message": f"Timed out after {timeout}s waiting for task {task_id}{err_suffix}. Resume checking with: gemini-desktop poll {task_id} --wait"}
                if record.get("lastLookupError"):
                    res["lastLookupError"], res["lastSeenTitles"] = record["lastLookupError"], record.get("lastSeenTitles") or []
                return EXIT_TIMEOUT, res
            time.sleep(max(0.2, float(poll_interval)))
def _frontmost_app_pid() -> int | None:
    return gemini_ax.front_pid()
def _activate_app(pid: int) -> None:
    gemini_ax._ax_best_effort(lambda: gemini_ax.activate_pid(pid))
@contextmanager

def focus_guard(drv: Any, pid: int) -> Iterator[None]:
    was_hidden, front_before = gemini_ax._ax_best_effort(lambda: bool(drv.is_hidden(pid)), False), _frontmost_app_pid()
    try:
        yield
    finally:
        def _restore() -> None:
            if was_hidden:
                drv.set_hidden(pid, True)
            if front_before and front_before != pid and _frontmost_app_pid() == pid:
                _activate_app(front_before)
        gemini_ax._ax_best_effort(_restore)
def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))
def read_gemini_app_info() -> dict[str, Any]:
    for app_path in (Path("/Applications/Gemini.app"), Path.home() / "Applications/Gemini.app"):
        if (info_plist := app_path / "Contents/Info.plist").exists():
            plist = gemini_ax._ax_best_effort(lambda: plistlib.loads(info_plist.read_bytes()), None)
            return {"installed": True, "path": str(app_path), "version": plist.get("CFBundleShortVersionString") if isinstance(plist, dict) else None}
    return {"installed": False, "path": None, "version": None}
def _wait_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    return {"timeout": args.timeout, "poll_interval": args.poll_interval, "grace_seconds": args.grace, "wait_attention": args.wait_attention, "out_path": args.out, "on_done_cmd": args.on_done, "max_bytes": args.max_bytes, "max_lines": args.max_lines,}
def _emit_wait_result(code: int, res: dict[str, Any], as_json: bool) -> int:
    if as_json:
        _print_json(res)
    elif code == EXIT_OK:
        print(res.get("reply") or "")
    else:
        print(res.get("message") or res.get("status"), file=sys.stderr)
    return code
def cmd_doctor(client: GeminiDesktopClient, as_json: bool) -> int:
    client.setup()
    probes, app_info, tcc_py = client.probes(), read_gemini_app_info(), resolve_tcc_python()
    win_title = gemini_ax._ax_best_effort(lambda: client.ax().get_window_title(int(probes["geminiPid"])), None) if probes.get("axTrusted") and probes.get("geminiPid") else None
    ready = bool(app_info["installed"] and probes.get("geminiRunning") and probes.get("axTrusted") and not probes.get("screenLocked"))
    report = {"ok": ready, "python": sys.version.split()[0], "pythonExecutable": os.path.realpath(sys.executable), "tccPython": tcc_py, "stateDir": str(client.state_dir), "geminiApp": app_info, "probes": probes, "geminiWindowTitle": win_title}
    if as_json:
        _print_json(report)
    else:
        print(f"Ready        : {ready}\nState Dir    : {client.state_dir}\nPython       : {report['python']} ({report['pythonExecutable']})\nTCC Python   : {tcc_py}")
        print(f"Gemini.app   : installed={app_info['installed']} version={app_info['version']} running={probes['geminiRunning']} pid={probes['geminiPid']}")
        print(f"AX Trusted   : {probes['axTrusted']} | Screen Locked: {probes['screenLocked']}\nActive Title : {win_title!r}")
        if not probes.get("axTrusted"):
            print("Hint         : Grant Accessibility permission to your terminal app (or TCC Python above) in System Settings -> Privacy & Security -> Accessibility.")
    return EXIT_OK if ready else EXIT_ERROR
def cmd_model(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    client.setup()
    if args.set_default and not args.name and not args.clear_default:
        raise GeminiCLIError("model_name_required", "model --set-default requires a model name.")
    if args.clear_default:
        client.update_config({"defaultModel": None})
        res: dict[str, Any] = {"ok": True, "defaultModel": None, "model": None}
        try:
            res["model"] = client.current_model()
        except GeminiCLIError as exc:
            res["modelError"] = exc.code
        _print_json(res) if args.json else print("Default model cleared.")
        return EXIT_OK
    if args.name:
        res = client.set_model(args.name, direction=args.direction)
        res["defaultModel"] = client.update_config({"defaultModel": res["model"]})["defaultModel"] if args.set_default else client.config().get("defaultModel")
        _print_json(res) if args.json else print(f"{res['from']} -> {res['model']}" if res.get("changed") else res["model"])
        return EXIT_OK
    res = {"ok": True, "model": client.current_model(), "defaultModel": client.config().get("defaultModel")}
    _print_json(res) if args.json else print(f"Current model : {res['model']}\nDefault model : {res['defaultModel'] or '(none)'}")
    return EXIT_OK
def _read_message_arg(args: argparse.Namespace) -> str:
    msg_arg, use_stdin = (None, True) if args.message == "-" else (args.message, bool(args.stdin))
    if sum(bool(x) for x in (msg_arg is not None, args.file is not None, use_stdin)) != 1:
        raise GeminiCLIError("invalid_message_source", "Specify exactly one of --message, --file, or --stdin.")
    if msg_arg is not None:
        return msg_arg
    limit = max(1, int(getattr(args, "max_bytes", DEFAULT_MAX_MESSAGE_BYTES))) + 1
    if args.file is not None:
        try:
            raw, src = read_regular_bytes(Path(args.file).expanduser(), limit), "--file"
        except OSError as exc:
            raise GeminiCLIError("invalid_file", f"Could not read --file: {exc}") from exc
    else:
        raw, src = sys.stdin.buffer.read(limit), "stdin"
        if len(raw) > limit - 1:
            raise GeminiCLIError("message_limit_exceeded", f"stdin exceeds the {limit - 1}B limit.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GeminiCLIError("invalid_message", f"{src} is not valid UTF-8: {exc}") from exc
def cmd_ask(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    message = _read_message_arg(args)
    ws, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
    record = client.dispatch_task(args.chat, message, task_id=args.task_id, reply_mode=args.reply_mode, raw_mode=args.raw, create_if_missing=args.create, workspace=ws, workspace_required=ws_explicit, rename_on_create=args.rename, wait_for_reply_on_create=bool(args.wait), fail_if_busy=args.fail_if_busy, busy_wait_timeout=min(float(args.timeout), 60.0), poll_interval=args.poll_interval, max_message_bytes=args.max_bytes, max_message_lines=args.max_lines,)
    if not args.wait:
        out = {"ok": True, "taskId": record["taskId"], "chat": record["chat"], "status": "in_flight", "outboxPath": record["outboxPath"]}
        _print_json(out) if args.json else print(record["taskId"])
        return EXIT_OK
    return _emit_wait_result(*client.wait_for_task(record["taskId"], **_wait_kwargs(args)), args.json)
def cmd_poll(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    client.setup()
    if args.wait:
        return _emit_wait_result(*client.wait_for_task(args.task_id, **_wait_kwargs(args)), args.json)
    rec = client.check_task_once(client.load_task(args.task_id), grace_seconds=0.0, max_bytes=args.max_bytes, max_lines=args.max_lines)
    status = rec.get("status")
    res: dict[str, Any] = {"ok": status == "completed", "taskId": rec["taskId"], "chat": rec["chat"], "status": status, "channel": rec.get("channel"), "reply": rec.get("reply")}
    if status == "needs_attention":
        res["confirmationCard"] = rec.get("confirmationCard")
    if status != "completed" and rec.get("lastLookupError"):
        res["lastLookupError"], res["lastSeenTitles"] = rec["lastLookupError"], rec.get("lastSeenTitles") or []
    if status == "completed":
        client._attach_completed_outputs(res, out_path=args.out, on_done_cmd=args.on_done)
    if args.json:
        _print_json(res)
    elif status == "completed":
        print(rec.get("reply") or "")
    else:
        print(f"{rec['taskId']}: {status}", file=sys.stderr)
    return EXIT_OK if status == "completed" else (EXIT_NEEDS_ATTENTION if status == "needs_attention" else EXIT_TIMEOUT)
def cmd_tasks(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    if args.reconcile:
        if not (m := re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])\s*", args.older_than or "")):
            raise GeminiCLIError("invalid_duration", f"Invalid duration: {args.older_than!r} (use e.g. 30m, 2h, 1d)")
        entries = client.reconcile_tasks(float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)], apply=bool(args.apply))
        res = {"ok": True, "dryRun": not args.apply, "olderThan": args.older_than, "wouldAbandon": sum(1 for e in entries if e["action"] == "abandon"), "skipped": sum(1 for e in entries if e["action"] == "skip"), "tasks": entries}
        if args.json:
            _print_json(res)
        else:
            for e in entries:
                flag = "ABANDONED" if args.apply and e["action"] == "abandon" else e["action"].upper()
                print(f"{e['taskId']}  [{flag}:{e['reason']}]  age={e['ageSeconds']}s  chat={e.get('chat')!r}")
            if not entries:
                print("(nothing to reconcile)")
            elif not args.apply:
                print("dry-run: re-run with --apply to mark these records abandoned")
        return EXIT_OK
    items = client.list_tasks(limit=args.limit, status=args.status)
    if args.json:
        _print_json({"ok": True, "tasks": items})
    elif not items:
        print("(no tasks recorded)")
    else:
        for it in items:
            print(f"{it.get('taskId')}  [{it.get('status')}]  chat={it.get('chat')!r}  channel={it.get('channel')}")
    return EXIT_OK
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gemini-desktop", description="Standalone macOS CLI to automate Google Gemini Desktop (Gemini.app) Task conversations via native Accessibility.")
    p.add_argument("--state-dir", default=os.environ.get("GEMINI_DESKTOP_STATE_DIR") or str(DEFAULT_STATE_DIR), help="Runtime state/outbox/lock directory (default: ~/.local/share/gemini-desktop)")
    sub = p.add_subparsers(dest="cmd", required=True)
    ws_args = ((("--workspace",), {"help": "Workspace folder to attach (default: config defaultWorkspace)"}), (("--no-workspace",), {"action": "store_true", "help": "Do not attach any workspace folder"}), (("--rename",), {"action": "store_true", "help": "Ask Gemini to rename the new chat (opens its inline editor and briefly activates the app)"}),)
    specs: tuple[tuple[str, str, tuple[tuple[tuple[str, ...], dict[str, Any]], ...], str | None], ...] = (("doctor", "Check Accessibility permission, lock state, and Gemini.app readiness", (), None), ("chats", "List conversations in Gemini.app sidebar", ((("--all",), {"action": "store_true", "help": "Scan full history including menu bar"}), (("--limit",), {"type": int, "default": 100, "help": "Max recent chats when --all is not set (default: 100)"})), None), ("folders", "List bookmarked folders visible in Gemini.app", (), None), ("model", "Show or switch the Gemini model (Edit -> Next/Previous Model)", ((("name",), {"nargs": "?", "help": "Target model name, e.g. Neon"}), (("--set-default",), {"action": "store_true", "help": "Also persist as the default model for future ask calls"}), (("--clear-default",), {"action": "store_true", "help": "Clear the persisted default model"}), (("--direction",), {"choices": ("next", "prev"), "default": "next", "help": "Cycle direction while searching for the model"}),), None), ("new", "Create a new Task-mode conversation and optionally attach a workspace folder", ((("--title",), {"required": True, "help": "Target conversation title"}), *ws_args, (("--init-prompt",), {"help": "Custom initialization prompt"}), (("--wait-sec",), {"type": float, "default": 35.0, "help": "Seconds to wait for the auto title to settle"}),), None), ("open", "Silently switch Gemini.app to a conversation by exact title", ((("--chat",), {"required": True, "help": "Exact conversation title"}),), None), ("read", "Read current text and status of a Gemini.app conversation", ((("--chat",), {"help": "Optional exact conversation title to open before reading"}),), None), ("ask", "Send a prompt to a Gemini.app conversation and wait for (or queue) its reply", ((("--chat",), {"required": True, "help": "Exact Gemini.app conversation title"}), (("-m", "--message"), {"help": "Prompt text (use '-' to read from stdin)"}), (("-f", "--file"), {"help": "Read prompt text from file"}), (("--stdin",), {"action": "store_true", "help": "Read prompt text from stdin"}), (("--create",), {"action": "store_true", "help": "Create the Task conversation first if it does not exist"}), *ws_args, (("--raw",), {"action": "store_true", "help": "Send raw message without sentinel/outbox framing"}), (("--reply-mode",), {"choices": ("ax", "auto", "outbox"), "default": "ax", "help": "Reply collection channel (default: ax)"}), (("--wait",), {"dest": "wait", "action": "store_true", "default": True, "help": "Wait synchronously for the reply (default)"}), (("--no-wait", "--async"), {"dest": "wait", "action": "store_false", "help": "Submit and return taskId immediately"}), (("--fail-if-busy",), {"action": "store_true", "help": "Fail immediately with exit code 4 if target chat is busy"}), (("--task-id",), {"help": "Optional custom task ID"}),), "Grace window in seconds after idle before AX capture (default: 2.0)"), ("poll", "Check or wait for an async task submitted via 'ask --no-wait'", ((("task_id",), {"help": "Task ID returned by 'ask --no-wait'"}), (("--wait",), {"action": "store_true", "help": "Block until task completes or times out"}),), "Grace window after idle; only applies with --wait (default: 2.0)"), ("tasks", "List recent tasks recorded in state-dir", ((("--limit",), {"type": int, "default": 30, "help": "Maximum number of tasks to show"}), (("--status",), {"help": "Only show tasks in this status (e.g. in_flight, completed, abandoned)"}), (("--reconcile",), {"action": "store_true", "help": "Mark stale in-flight records abandoned (dry-run unless --apply)"}), (("--older-than",), {"default": "2h", "help": "Idle threshold for --reconcile (default: 2h)"}), (("--apply",), {"action": "store_true", "help": "With --reconcile: actually write the abandoned status"}),), None),)
    for name, help_text, arg_specs, grace_help in specs:
        sp = sub.add_parser(name, help=help_text)
        for flags, kw in arg_specs:
            sp.add_argument(*flags, **kw)
        if grace_help is not None:
            for flags, kw in ((("--timeout",), {"type": float, "default": 600.0, "help": "Wait timeout in seconds (default: 600)"}), (("--poll-interval",), {"type": float, "default": 1.5, "help": "Polling interval in seconds (default: 1.5)"}), (("--grace",), {"type": float, "default": 2.0, "help": grace_help}), (("--wait-attention",), {"action": "store_true", "help": "Keep waiting if Gemini shows a manual confirmation card"}), (("--out",), {"help": "Write final reply text atomically to this file"}), (("--on-done",), {"help": "Optional shell command to run upon completion (reply fed via stdin)"}), (("--max-bytes",), {"type": int, "default": DEFAULT_MAX_MESSAGE_BYTES, "help": "Max UTF-8 bytes for message/reply"}), (("--max-lines",), {"type": int, "default": DEFAULT_MAX_MESSAGE_LINES, "help": "Max lines for message/reply"}),):
                sp.add_argument(*flags, **kw)  # type: ignore[arg-type]
        sp.add_argument("--json", action="store_true", help="Output structured JSON")
    return p
def main(argv: list[str] | None = None, *, ax_driver: Any = None) -> int:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = build_parser().parse_args(argv)
    client, as_json = GeminiDesktopClient(state_dir=args.state_dir, ax_driver=ax_driver), bool(getattr(args, "json", False))
    def _emit(data: Any, text: str) -> int:
        _print_json(data) if as_json else print(text)
        return EXIT_OK
    def _chats() -> int:
        info = client.list_chats(include_menubar=bool(args.all), max_sidebar=None if args.all else max(1, args.limit))
        lines = [f"Active window: {info.get('currentTitle') or info.get('window_title')!r}"]
        for idx, c in enumerate(info.get("conversations", []), 1):
            flags = [f for f in ("pinned" if c.get("pinned") else "", str(c["badge"]) if c.get("badge") else "") if f]
            lines.append(f"{idx:2d}. {c.get('title')}" + ("  [" + ", ".join(flags) + "]" if flags else ""))
        return _emit({"ok": True, **info}, "\n".join(lines))
    def _folders() -> int:
        folders = client.list_folders()
        return _emit({"ok": True, "folders": folders}, "\n".join(f"- {f.get('name')}  ({f.get('path') or 'path unknown'})" for f in folders) or "(no bookmarked folders found in Gemini.app)")
    def _new() -> int:
        ws, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
        res = client.create_chat(args.title, workspace=ws, workspace_required=ws_explicit, init_prompt=args.init_prompt, wait_sec=args.wait_sec, rename=args.rename)
        return _emit(res, str(res["chat"]))
    handlers: dict[str, Callable[[], int]] = {"doctor": lambda: cmd_doctor(client, as_json), "chats": _chats, "folders": _folders, "model": lambda: cmd_model(client, args), "new": _new, "open": lambda: _emit(r := client.open_chat(args.chat), f"Opened: {r['chat']} ({r['method']})"), "read": lambda: _emit(r := client.read_chat(args.chat), str(r.get("text") or "")), "ask": lambda: cmd_ask(client, args), "poll": lambda: cmd_poll(client, args), "tasks": lambda: cmd_tasks(client, args),}
    def _err(code: str, msg: str, rc: int) -> int:
        _print_json({"ok": False, "error": code, "message": msg}) if as_json else print(f"Error [{code}]: {msg}", file=sys.stderr)
        return rc
    try:
        if (handler := handlers.get(args.cmd)) is None:
            raise GeminiCLIError("unknown_command", f"Unknown command: {args.cmd}")
        return handler()
    except GeminiCLIError as exc:
        return _err(exc.code, exc.message, exc.exit_code)
    except OSError as exc:
        return _err("os_error", str(exc), EXIT_ERROR)
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error": "interrupted", "message": "Interrupted by user"}, ensure_ascii=False)) if as_json else print("Interrupted.", file=sys.stderr)
        return 130
if __name__ == "__main__":
    sys.exit(main())
