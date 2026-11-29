#!/usr/bin/env python3
"""Standalone macOS CLI driver for Google Gemini Desktop (Gemini.app).

Zero external dependencies (Python 3.9+ standard library only).
Derived from xsj0413abc-ui/t3-gemini-bridge (MIT License), decoupled from T3 Code
so any shell script or coding agent can drive Gemini.app Task conversations directly.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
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
from gemini_protocol import (  # noqa: E402, F401
    DEFAULT_MAX_MESSAGE_BYTES,
    DEFAULT_MAX_MESSAGE_LINES,
    NEW_CHAT_TITLES,
    SENTINEL_DONE_PREFIX,
    SENTINEL_START_PREFIX,
    SENTINEL_SUFFIX,
    build_framed_prompt,
    clip_baseline_chunks,
    clip_to_limits,
    extract_gemini_reply,
    titles_match,
)

DEFAULT_STATE_DIR = Path.home() / ".local/share/gemini-desktop"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TITLE_REWRITE_SETTLE_SEC = 6.0

NO_SENTINEL_STABLE_SEC_WITH_COPY = 12.0
NO_SENTINEL_STABLE_SEC_NO_COPY = 25.0
RAW_STABLE_SEC_WITH_COPY = 4.0
RAW_STABLE_SEC_NO_COPY = 10.0

DEFAULT_MAX_RECEIPT_BYTES = 262144
TASK_RECORD_MAX_BYTES = 33_554_432

EXIT_OK = 0
EXIT_TIMEOUT = 1
EXIT_ERROR = 2
EXIT_NEEDS_ATTENTION = 3
EXIT_BUSY = 4

_MACOS_SYSTEM_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})


class GeminiCLIError(Exception):
    def __init__(self, code: str, message: str | None = None, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.exit_code = exit_code


class _DispatchPhase(Enum):
    DEDUPE = "dedupe"
    OPEN = "open"
    RENAME_CREATE = "rename_create"
    READY = "ready"


@dataclass
class _DispatchState:
    requested_title: str
    chat_title: str
    tid: str
    ws_path: str | None
    phase: _DispatchPhase
    origin: str = "existing"  # "existing" | "fresh" | "seeded"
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
    """Seconds since an ISO timestamp; None when missing, naive, or malformed."""
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - when).total_seconds()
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
        if cur.is_symlink():
            if sys.platform == "darwin" and str(cur) in _MACOS_SYSTEM_SYMLINKS:
                continue
            raise GeminiCLIError("symlink_rejected", f"Refusing symlink path: {cur}")


def read_regular_bytes(path: Path, limit: int) -> bytes:
    no_symlink(path.parent)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode) or st1.st_nlink != 1 or st1.st_size > limit:
            raise GeminiCLIError("invalid_file", f"File rejected (not regular/single-link or exceeds {limit}B): {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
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


def atomic_write_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
    no_symlink(path.parent)
    if path.is_symlink():
        raise GeminiCLIError("symlink_rejected", f"Refusing to overwrite symlink: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GeminiCLIError("write_failed", f"Could not create {path.parent}: {exc}") from exc
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, mode)
    except OSError as exc:
        raise GeminiCLIError("write_failed", f"Could not create a temporary file next to {path}: {exc}") from exc
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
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


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    return tuple(int(tok) for tok in re.split(r"[^0-9]+", version_str) if tok)


def _discover_framework_python_apps(base_glob_parent: Path) -> list[Path]:
    if not base_glob_parent.is_dir():
        return []
    cur_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    matches = list(base_glob_parent.glob("*/Resources/Python.app/Contents/MacOS/Python"))
    matches.sort(
        key=lambda p: (
            p.parents[4].name == cur_ver if len(p.parents) > 4 else False,
            _parse_version_tuple(p.parents[4].name) if len(p.parents) > 4 else (),
            str(p),
        ),
        reverse=True,
    )
    return matches


def resolve_tcc_python() -> str:
    """Resolve a dedicated single-link Python executable to avoid macOS TCC shim misattribution."""
    candidates: list[Path] = [Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"]
    for fw_versions in (
        Path("/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions"),
        Path("/Library/Frameworks/Python.framework/Versions"),
        Path("/opt/homebrew/Frameworks/Python.framework/Versions"),
        Path("/usr/local/Frameworks/Python.framework/Versions"),
    ):
        candidates.extend(_discover_framework_python_apps(fw_versions))
    seen: set[str] = set()
    for cand in candidates:
        s = str(cand)
        if s in seen:
            continue
        seen.add(s)
        try:
            if cand.is_file() and os.access(s, os.X_OK) and cand.stat().st_nlink == 1:
                return s
        except OSError:
            continue
    exe = os.path.realpath(sys.executable)
    try:
        if os.access(exe, os.X_OK) and os.stat(exe).st_nlink == 1:
            return exe
    except OSError:
        pass
    return shutil.which("python3") or "/usr/bin/python3"


class GeminiDesktopClient:
    """High-level standalone client around gemini_ax.MacOSAXBridge."""

    def __init__(self, state_dir: Path | str = DEFAULT_STATE_DIR, ax_driver: Any = None) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self._ax_driver = ax_driver

    def setup(self) -> None:
        os.umask(0o077)
        no_symlink(self.state_dir)
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            for sub in ("tasks", "outbox", "done"):
                d = self.state_dir / sub
                no_symlink(d)
                d.mkdir(parents=True, exist_ok=True)
                os.chmod(d, 0o700)
        except OSError as exc:
            raise GeminiCLIError(
                "state_dir_unavailable", f"Could not prepare state directory {self.state_dir}: {exc}"
            ) from exc

    def ax(self) -> Any:
        if self._ax_driver is not None:
            return self._ax_driver
        if sys.platform != "darwin":
            raise GeminiCLIError("unsupported_platform", "Gemini.app automation requires macOS.")
        drv = gemini_ax.MacOSAXBridge.get_instance()
        if drv is None:
            raise GeminiCLIError("ax_bridge_unavailable", "Could not initialize the macOS Accessibility bridge.")
        return drv

    def probes(self) -> dict[str, Any]:
        if self._ax_driver is not None and hasattr(self._ax_driver, "probes"):
            return dict(self._ax_driver.probes())
        pid = gemini_ax.find_gemini_pid()
        return {
            "platform": sys.platform,
            "axTrusted": gemini_ax.is_ax_trusted(),
            "screenLocked": gemini_ax.is_screen_locked(),
            "geminiRunning": pid is not None,
            "geminiPid": pid,
        }

    def require_ready_gui(self) -> tuple[Any, int]:
        p = self.probes()
        if not p.get("axTrusted"):
            raise GeminiCLIError(
                "ax_not_trusted",
                "macOS Accessibility permission is not granted to this process. "
                "Enable your terminal app (or resolved TCC Python) in System Settings -> Privacy & Security -> Accessibility.",
            )
        if p.get("screenLocked"):
            raise GeminiCLIError("screen_locked", "macOS screen is locked; GUI automation is paused.")
        pid = p.get("geminiPid")
        if not p.get("geminiRunning") or not pid:
            raise GeminiCLIError("gemini_not_running", "Gemini.app is not running. Launch /Applications/Gemini.app first.")
        return self.ax(), int(pid)

    def ui_lock(self) -> Any:
        return file_lock(self.state_dir / ".gemini_ui.lock")

    @staticmethod
    def _refuse_hidden_without_window(drv: Any, pid: int) -> None:
        try:
            hidden = bool(drv.is_hidden(pid))
            usable = bool(drv.has_usable_main_window(pid))
        except (AttributeError, TypeError):
            return
        if hidden and not usable:
            raise GeminiCLIError(
                "app_hidden",
                "Gemini 窗口当前隐藏且已关闭，后台模式不会把它唤到前台；"
                "请先在菜单栏点一下 Gemini，让窗口出现后重试。",
            )

    @contextmanager
    def ui_guard(self, drv: Any, pid: int) -> Iterator[None]:
        """Serialize Gemini UI access and guarantee the app never ends up in the foreground."""
        with self.ui_lock():
            with focus_guard(drv, pid):
                yield

    # --- Config & aliases ---

    def config(self, *, strict: bool = False) -> dict[str, Any]:
        default_cfg = {"schemaVersion": 1, "defaultModel": None, "defaultWorkspace": None}
        path = self.state_dir / "config.json"
        if not path.exists():
            return default_cfg
        try:
            data = decode_strict_json(read_regular_bytes(path, 65536))
        except (GeminiCLIError, OSError):
            if strict:
                raise
            return default_cfg
        if not isinstance(data, dict):
            return default_cfg
        for k, v in default_cfg.items():
            data.setdefault(k, v)
        return data

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with file_lock(self.state_dir / ".config.lock"):
            cfg = self.config(strict=True)
            cfg.update(updates)
            atomic_write_json(self.state_dir / "config.json", cfg)
            return cfg

    def aliases(self, *, strict: bool = False) -> dict[str, list[str]]:
        path = self.state_dir / "aliases.json"
        if not path.exists():
            return {}
        try:
            data = decode_strict_json(read_regular_bytes(path, 262144))
        except (GeminiCLIError, OSError):
            if strict:
                raise
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, list[str]] = {}
        for k, v in data.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, str) and v:
                out[k] = [v]
            elif isinstance(v, list):
                picks = [x for x in v if isinstance(x, str) and x]
                if picks:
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
            cur = data.get(requested, [])
            if actual in cur:
                return
            cur.append(actual)
            data[requested] = cur[-6:]
            atomic_write_json(self.state_dir / "aliases.json", data)

    def resolve_chat_titles(self, title: str) -> list[str]:
        mapped = self.aliases().get(title, [])
        ordered = [*reversed(mapped), title]
        seen: set[str] = set()
        return [t for t in ordered if t and not (t in seen or seen.add(t))]

    def resolve_chat_title(self, title: str) -> str:
        titles = self.resolve_chat_titles(title)
        return titles[0] if titles else title

    # --- Unified sidebar-with-menubar-fallback listing ---

    @staticmethod
    def _list_conversations_with_fallback(
        drv: Any,
        pid: int,
        *,
        max_sidebar: int | None = None,
        include_menubar: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Read conversations from sidebar, falling back to Chats menu when sidebar is empty."""
        try:
            info = drv.list_conversations(pid, include_menubar=include_menubar, max_sidebar=max_sidebar)
        except TypeError:
            return drv.list_conversations(pid), False
        sidebar_rows = [
            c for c in info.get("conversations", []) if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")
        ]
        if not include_menubar and not sidebar_rows:
            try:
                mb = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
            except TypeError:
                return info, False
            fallback = [
                c for c in mb.get("conversations", []) if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")
            ]
            if fallback:
                return {**info, "conversations": fallback, "menubarFallback": True}, True
        return info, False

    def _conversation_titles_for_dedupe(self, drv: Any, pid: int) -> set[str]:
        info, _ = self._list_conversations_with_fallback(drv, pid, max_sidebar=80)
        titles = {
            c["title"]
            for c in info.get("conversations", [])
            if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")
        }
        current = str(info.get("currentTitle") or "")
        if current:
            titles.add(current)
        return titles

    # --- Model & workspace ---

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
            script = (
                f'tell application "System Events" to tell process "Gemini" to '
                f'click menu item "{item}" of menu 1 of menu bar item "{menubar}" of menu bar 1'
            )
            try:
                proc = subprocess.run(
                    ["/usr/bin/osascript", "-e", script],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                last_err = str(exc)
                continue
            if proc.returncode == 0:
                return
            last_err = (proc.stderr or proc.stdout or "").strip()
            if "not authorized" in last_err.lower() or "not allowed" in last_err.lower():
                raise GeminiCLIError(
                    "automation_permission_denied",
                    "System Events automation is not authorized. Grant Automation/Accessibility access to your "
                    "terminal app in System Settings -> Privacy & Security -> Automation.",
                )
        raise GeminiCLIError("model_menu_unavailable", f"Could not press the model menu item: {last_err}")

    def _cycle_model_to(self, target: str, *, direction: str = "next", max_steps: int = 8) -> tuple[str, int]:
        target_l = target.strip().lower()
        pairs = (
            (("编辑", "上一个模型"), ("Edit", "Previous Model"))
            if direction == "prev"
            else (("编辑", "下一个模型"), ("Edit", "Next Model"))
        )
        drv, pid = self.require_ready_gui()
        seen: list[str] = []
        with self.ui_guard(drv, pid):
            name_now = drv.get_selected_model(pid) or ""
            if name_now.lower() == target_l:
                return name_now, 0
            for step in range(max_steps):
                self._press_model_menu_unlocked(pairs)
                time.sleep(0.35)
                name = drv.get_selected_model(pid) or ""
                if name.lower() == target_l:
                    return name, step + 1
                if not seen or name != seen[-1]:
                    seen.append(name)
        raise GeminiCLIError(
            "model_not_found",
            f"Model '{target}' not reachable after {max_steps} steps; saw: {', '.join(seen) or '(none)'}.",
        )

    def set_model(self, target: str, *, direction: str = "next") -> dict[str, Any]:
        current = self.current_model()
        if current.lower() == target.strip().lower():
            return {"ok": True, "changed": False, "model": current}
        try:
            name, steps = self._cycle_model_to(target, direction=direction)
        except GeminiCLIError as exc:
            if exc.code == "model_not_found":
                try:
                    self._cycle_model_to(current, direction="next")
                except GeminiCLIError:
                    pass
            raise
        return {"ok": True, "changed": True, "from": current, "model": name, "steps": steps}

    def resolve_workspace(self, explicit: str | None, no_workspace: bool = False) -> tuple[str | None, bool]:
        if explicit:
            return explicit, True
        if no_workspace:
            return None, False
        default = self.config().get("defaultWorkspace")
        if isinstance(default, str) and default.strip():
            default_path = Path(default).expanduser()
            if not default_path.is_dir():
                print(
                    f"gemini-desktop: warning: defaultWorkspace '{default_path}' is missing; continuing without a workspace",
                    file=sys.stderr,
                )
                return None, False
            return str(default_path), False
        return None, False

    def apply_default_model(self) -> dict[str, Any] | None:
        default_model = self.config().get("defaultModel")
        if not isinstance(default_model, str) or not default_model.strip():
            return None
        try:
            current = self.current_model()
        except GeminiCLIError as exc:
            if exc.code == "model_unavailable":
                return None
            raise
        if current.lower() == default_model.strip().lower():
            return None
        return self.set_model(default_model)

    def _align_default_model(self, requested_title: str | None = None) -> dict[str, Any] | None:
        default_model = self.config().get("defaultModel")
        if not isinstance(default_model, str) or not default_model.strip():
            return None
        drv, pid = self.require_ready_gui()
        if drv.is_hidden(pid):
            current = gemini_ax._ax_best_effort(lambda: drv.get_window_title(pid) or "", None)
            if current is None:
                return None
            wanted = set(self.resolve_chat_titles(requested_title)) if requested_title else set()
            if requested_title:
                wanted.add(requested_title)
            if not current or not any(titles_match(w, current, mode="exact") for w in wanted):
                return None
        if not drv.has_usable_main_window(pid):
            with self.ui_guard(drv, pid):
                ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                return None
        return self.apply_default_model()

    # --- Task record persistence ---

    def task_file(self, task_id: str) -> Path:
        if not TASK_ID_RE.fullmatch(task_id):
            raise GeminiCLIError("invalid_task_id", f"Invalid task ID: {task_id}")
        return self.state_dir / "tasks" / f"{task_id}.json"

    def outbox_file(self, task_id: str) -> Path:
        if not TASK_ID_RE.fullmatch(task_id):
            raise GeminiCLIError("invalid_task_id", f"Invalid task ID: {task_id}")
        return self.state_dir / "outbox" / f"{task_id}.json"

    def _task_lock(self, task_id: str) -> Any:
        self.task_file(task_id)
        return file_lock(self.state_dir / "tasks" / f".{task_id}.lock")

    def update_task(
        self,
        task_id: str,
        updates: dict[str, Any],
        *,
        base_record: dict[str, Any] | None = None,
        preserve_completed: bool = True,
        guard: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        path = self.task_file(task_id)
        with self._task_lock(task_id):
            current: dict[str, Any] = {}
            if path.exists():
                try:
                    loaded = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
                    if isinstance(loaded, dict) and loaded.get("taskId") == task_id:
                        current = loaded
                except (GeminiCLIError, OSError):
                    current = {}
            if not current and base_record is not None:
                current = dict(base_record)
            if guard is not None and not guard(current):
                return current
            if (
                preserve_completed
                and current.get("status") == "completed"
                and current.get("reply") is not None
            ):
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

        def _mtime_ns(path: Path) -> int:
            try:
                return path.stat().st_mtime_ns
            except OSError:
                return 0

        for path in sorted((self.state_dir / "tasks").glob("*.json"), key=_mtime_ns, reverse=True):
            if len(items) >= limit:
                break
            if path.name.startswith(".") or path.is_symlink():
                continue
            try:
                rec = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
            except (GeminiCLIError, OSError):
                continue
            if isinstance(rec, dict) and (status is None or rec.get("status") == status):
                items.append({
                    k: rec.get(k)
                    for k in ("taskId", "chat", "status", "channel", "createdAt", "updatedAt", "completedAt")
                })
        return items

    def _abandon_stale_task(
        self, tid: str, rec: dict[str, Any], reason: str, older_than_s: float
    ) -> bool:
        def _still_stale(cur: dict[str, Any]) -> bool:
            if cur.get("status") != "in_flight" or (self.state_dir / "outbox" / f"{tid}.json").exists():
                return False
            age2 = iso_age_seconds(cur.get("updatedAt") or cur.get("createdAt"))
            return True if age2 is None else age2 >= older_than_s

        updated = self.update_task(
            tid,
            {
                "status": "abandoned",
                "previousStatus": "in_flight",
                "abandonedAt": now_iso(),
                "abandonedReason": reason,
                "updatedAt": now_iso(),
            },
            base_record=rec,
            guard=_still_stale,
        )
        return updated.get("status") == "abandoned"

    def _reconcile_entry(
        self, path: Path, now: datetime, older_than_s: float, apply: bool
    ) -> dict[str, Any] | None:
        if path.name.startswith(".") or path.is_symlink():
            return None
        try:
            rec = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
        except (GeminiCLIError, OSError):
            return None
        if not isinstance(rec, dict) or rec.get("status") != "in_flight":
            return None
        tid = str(rec.get("taskId") or "")
        if not tid or not TASK_ID_RE.fullmatch(tid):
            return None
        stamp = rec.get("updatedAt") or rec.get("createdAt")
        age_s = iso_age_seconds(stamp)
        if age_s is None:
            age_s = (now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)).total_seconds()
        if age_s < older_than_s:
            return None
        entry: dict[str, Any] = {
            "taskId": tid,
            "chat": rec.get("chat"),
            "updatedAt": stamp,
            "ageSeconds": int(age_s),
            "action": "abandon",
            "reason": "chat_deleted" if rec.get("lastLookupError") == "conversation_not_found" else "stale_inactive",
        }
        outbox = self.state_dir / "outbox" / f"{tid}.json"
        if outbox.exists() and not outbox.is_symlink():
            entry["action"], entry["reason"] = "skip", "outbox_pending"
        elif apply and not self._abandon_stale_task(tid, rec, entry["reason"], older_than_s):
            entry["action"], entry["reason"] = "skip", "changed_during_reconcile"
        return entry

    def reconcile_tasks(self, older_than_s: float, apply: bool = False) -> list[dict[str, Any]]:
        """Mark stale in-flight records abandoned; never deletes and never touches other states."""
        self.setup()
        now = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for path in sorted((self.state_dir / "tasks").glob("*.json")):
            entry = self._reconcile_entry(path, now, older_than_s, apply)
            if entry is not None:
                out.append(entry)
        return out

    # --- Chat listing, creation, opening, reading ---

    def list_chats(self, include_menubar: bool = False, max_sidebar: int | None = None) -> dict[str, Any]:
        self.setup()
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            info, _ = self._list_conversations_with_fallback(
                drv, pid, max_sidebar=max_sidebar, include_menubar=include_menubar
            )
            return info

    def list_folders(self) -> list[dict[str, Any]]:
        self.setup()
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        if drv.is_hidden(pid):
            raise GeminiCLIError(
                "app_hidden",
                "Gemini 当前处于隐藏状态，文件夹菜单无法可靠读取；请先让窗口出现再重试。",
            )
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            raw = drv.list_bookmarked_folders(pid)
            return [f if isinstance(f, dict) else {"name": str(f), "path": None} for f in raw]

    def create_chat(
        self,
        title: str,
        *,
        workspace: str | None = None,
        workspace_required: bool = True,
        init_prompt: str | None = None,
        wait_sec: float = 35.0,
        rename: bool = False,
        wait_for_reply: bool = True,
    ) -> dict[str, Any]:
        self.setup()
        clean_title = title.strip()
        if not clean_title:
            raise GeminiCLIError("invalid_title", "Chat title cannot be empty.")
        ws_path: str | None = None
        if workspace:
            p = Path(workspace).expanduser().resolve()
            if not p.is_dir():
                raise GeminiCLIError("workspace_not_found", f"Workspace directory does not exist: {p}")
            ws_path = str(p)

        drv, pid = self.require_ready_gui()
        with self.ui_guard(drv, pid):
            ok, final_title, detail = drv.create_task_conversation(
                pid,
                target_title=clean_title,
                init_prompt=init_prompt or clean_title,
                workspace_path=ws_path,
                workspace_required=workspace_required,
                wait_s=wait_sec,
                rename=rename,
                wait_for_reply=wait_for_reply,
                title_settle=TITLE_REWRITE_SETTLE_SEC,
            )
        if not ok:
            if final_title == "init_requires_confirmation":
                raise GeminiCLIError(
                    "needs_attention",
                    "New chat is waiting on a manual confirmation card in Gemini.app.",
                    exit_code=EXIT_NEEDS_ATTENTION,
                )
            raise GeminiCLIError(final_title or "create_chat_failed", f"Failed to create chat: {final_title} ({detail})")
        if detail == "auto_title_pending":
            final_title = clean_title
        elif final_title and final_title != clean_title:
            self.save_alias_safe(clean_title, final_title)
        return {
            "ok": True,
            "requestedTitle": clean_title,
            "chat": final_title,
            "renameStatus": detail,
            "workspace": ws_path,
        }

    @staticmethod
    def _title_has_exact_task_marker(title: str, tid: str) -> bool:
        """True only for a complete start sentinel or a boundary-safe taskId= marker."""
        if not title or not tid:
            return False
        if f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}" in title:
            return True
        boundary = r"A-Za-z0-9_.\-…⋯"
        return re.search(
            rf"(?:^|[^{boundary}])taskId={re.escape(tid)}(?![{boundary}])", title
        ) is not None

    @classmethod
    def _titles_containing_task_id(cls, titles: list[str], tid: str) -> list[str]:
        if not tid:
            return []
        hits = [t for t in titles if isinstance(t, str) and cls._title_has_exact_task_marker(t, tid)]
        if hits:
            return list(dict.fromkeys(hits))
        # The default task id is a long timestamp+token and safe to search as a bare
        # substring. A short custom --task-id can be an ordinary word ("audit", "test"),
        # so only trust it when the complete dispatch marker above is present. Bare
        # matches never promote a title to own_titles; callers still verify the body.
        if re.fullmatch(r"\d{8}-\d{6}-[0-9A-Za-z]+", tid):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_.-]){re.escape(tid)}(?![A-Za-z0-9_.-])"
            )
            return list(
                dict.fromkeys(
                    t for t in titles if isinstance(t, str) and pattern.search(t)
                )
            )
        return []

    @staticmethod
    def _poll_starts_with_seed(poll: dict[str, Any], seed: str) -> bool:
        want = seed.strip()
        if not want:
            return False
        chunks = poll.get("chunks")
        if isinstance(chunks, list):
            first = next((str(c).strip() for c in chunks if c is not None and str(c).strip()), "")
            if first:
                return first == want or first.startswith(want + "\n")
        body = str(poll.get("text") or "").strip()
        return bool(body) and (body == want or body.startswith(want + "\n"))

    def _open_any_title(self, drv: Any, pid: int, titles: list[str]) -> tuple[bool, str, str]:
        ok, actual, reason, _ = self._open_task_chat(drv, pid, titles, (), [])
        return ok, actual, reason

    def _open_task_chat(
        self,
        drv: Any,
        pid: int,
        titles: list[str],
        marker: tuple[str, ...],
        own_titles: list[str],
    ) -> tuple[bool, str, str, dict[str, Any] | None]:
        """Open a task's chat and verify the dispatch marker in its body."""
        last_reason = "conversation_not_found"
        last_idx = len(titles) - 1
        own_exact = set(own_titles)
        for idx, cand in enumerate(titles):
            use_deep = idx == last_idx
            try:
                with focus_guard(drv, pid):
                    ok, reason = drv.open_conversation(pid, cand, deep=use_deep)
            except TypeError:
                with focus_guard(drv, pid):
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
            body = " ".join(str(probe.get("text") or "").split())
            if any(m and m in body for m in marker):
                return True, actual or cand, reason, probe
            last_reason = f"title_mismatch:{actual or '(empty)'}"
        return False, "", last_reason, None

    @staticmethod
    def _is_fresh_task(record: dict[str, Any], window_sec: float = 900.0) -> bool:
        created = record.get("createdAt")
        if not isinstance(created, str):
            return False
        age_s = iso_age_seconds(created)
        return age_s is not None and age_s <= window_sec

    def _recent_chat_titles(self, drv: Any, pid: int, limit: int = 5) -> list[str]:
        def _collect(info: dict[str, Any], *, skip_pinned: bool) -> list[str]:
            out: list[str] = []
            for c in info.get("conversations", []):
                if not isinstance(c, dict) or not c.get("title"):
                    continue
                if skip_pinned and c.get("pinned"):
                    continue
                title = str(c["title"])
                if title not in out:
                    out.append(title)
                if len(out) >= limit:
                    break
            return out

        info, used_fallback = self._list_conversations_with_fallback(
            drv, pid, max_sidebar=max(limit * 4, 40)
        )
        out = _collect(info, skip_pinned=not used_fallback)
        if out or used_fallback:
            return out
        # Every recent sidebar row is pinned (or otherwise unusable). The Chats menu is the
        # only listing that still exposes unpinned chats, so fall back to it instead of
        # returning an empty probe set.
        info, _ = self._list_conversations_with_fallback(
            drv, pid, max_sidebar=0, include_menubar=True
        )
        return _collect(info, skip_pinned=False)

    def open_chat(self, chat_title: str) -> dict[str, Any]:
        self.setup()
        titles = self.resolve_chat_titles(chat_title)
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            ok, actual, reason = self._open_any_title(drv, pid, titles)
        if not ok:
            raise GeminiCLIError(reason, f"Failed to open chat '{chat_title}': {reason}")
        return {"ok": True, "chat": actual, "method": reason}

    def read_chat(self, chat_title: str | None = None) -> dict[str, Any]:
        self.setup()
        titles = self.resolve_chat_titles(chat_title) if chat_title else []
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            if titles:
                ok, _, reason = self._open_any_title(drv, pid, titles)
                if not ok:
                    raise GeminiCLIError(reason, f"Failed to open chat '{chat_title}': {reason}")
            poll = drv.poll_conversation(pid)
        actual = str(poll.get("window_title") or "")
        if titles and not any(titles_match(t, actual) for t in titles):
            raise GeminiCLIError("title_verification_failed", f"Expected window title '{chat_title}', got '{actual}'.")
        return {"ok": True, **poll}

    # --- Outbox & completion hooks ---

    def _try_consume_outbox(self, task_id: str, max_bytes: int) -> str | None:
        path = self.outbox_file(task_id)
        if not path.exists():
            return None
        try:
            data = decode_strict_json(read_regular_bytes(path, max_bytes))
        except (GeminiCLIError, OSError):
            return None
        if not isinstance(data, dict) or data.get("taskId") != task_id:
            return None
        msg = data.get("message")
        if not isinstance(msg, str) or not msg.strip() or "\x00" in msg:
            return None
        return msg.strip()

    def _archive_outbox(self, task_id: str) -> None:
        try:
            os.replace(self.outbox_file(task_id), self.state_dir / "done" / f"{task_id}.outbox.json")
        except OSError:
            pass

    def _attach_completed_outputs(
        self, result: dict[str, Any], *, out_path: str | None, on_done_cmd: str | None
    ) -> None:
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
        env = os.environ.copy()
        env["GEMINI_TASK_ID"] = str(result.get("taskId") or "")
        env["GEMINI_CHAT"] = str(result.get("chat") or "")
        env["GEMINI_STATUS"] = str(result.get("status") or "")
        env["GEMINI_CHANNEL"] = str(result.get("channel") or "")
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                input=str(result.get("reply") or ""),
                text=True, encoding="utf-8", capture_output=True, timeout=60, env=env,
            )
        except subprocess.TimeoutExpired:
            return {"command": cmd, "exitCode": 124, "stdout": "", "stderr": "on-done command timed out after 60s"}
        except OSError as exc:
            return {"command": cmd, "exitCode": 125, "stdout": "", "stderr": str(exc)}
        return {"command": cmd, "exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    # --- Dispatch state machine ---

    def _attach_workspace_for_existing(
        self, drv: Any, pid: int, ws_path: str, *, workspace_required: bool
    ) -> None:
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
            print(
                f"gemini-desktop: warning: workspace '{ws_path}' attach could not be verified from the UI; continuing",
                file=sys.stderr,
            )

    def _validate_dispatch_inputs(
        self,
        chat_title: str,
        message: str,
        *,
        task_id: str | None,
        reply_mode: str,
        workspace: str | None,
        max_message_bytes: int,
        max_message_lines: int,
    ) -> tuple[str, str, str, str | None]:
        if not chat_title or not chat_title.strip():
            raise GeminiCLIError("invalid_chat", "Chat title cannot be empty.")
        requested_title = chat_title.strip()
        resolved_title = self.resolve_chat_title(requested_title)
        if not resolved_title:
            raise GeminiCLIError("invalid_chat", "Chat title cannot be empty.")
        if not message or not message.strip() or "\x00" in message:
            raise GeminiCLIError("invalid_message", "Message must be non-empty UTF-8 text without NUL bytes.")
        if len(message.encode("utf-8")) > max_message_bytes or len(message.splitlines()) > max_message_lines:
            raise GeminiCLIError(
                "message_limit_exceeded",
                f"Message exceeds limit ({max_message_bytes} bytes / {max_message_lines} lines).",
            )
        if reply_mode not in ("auto", "outbox", "ax"):
            raise GeminiCLIError("invalid_reply_mode", f"Unsupported reply mode: {reply_mode}")
        tid = task_id or make_task_id()
        if not TASK_ID_RE.fullmatch(tid):
            raise GeminiCLIError("invalid_task_id", f"Invalid task ID: {tid}")
        if self.task_file(tid).exists():
            raise GeminiCLIError("duplicate_task_id", f"Task ID already exists: {tid}")
        ws_path_eff: str | None = None
        if workspace:
            p = Path(workspace).expanduser().resolve()
            if not p.is_dir():
                raise GeminiCLIError("workspace_not_found", f"Workspace directory does not exist: {p}")
            ws_path_eff = str(p)
        return requested_title, resolved_title, tid, ws_path_eff

    def _dedupe_existing_chat(
        self, drv: Any, pid: int, requested_title: str, chat_title: str, *, force_create: bool
    ) -> tuple[bool, bool]:
        if force_create:
            return False, False
        existing = self._conversation_titles_for_dedupe(drv, pid)
        wanted = set(self.resolve_chat_titles(requested_title)) | {chat_title}
        exact_found = any(titles_match(w, e, mode="exact") for w in wanted for e in existing)
        found = exact_found or any(titles_match(w, e) for w in wanted for e in existing)
        return found, (found and not exact_found)

    @staticmethod
    def _prepare_fresh_chat_unlocked(
        drv: Any, pid: int, ws_path_eff: str | None, *, workspace_required: bool
    ) -> None:
        ok_prep, prep_reason = drv.prepare_new_task_conversation(
            pid, workspace_path=ws_path_eff, workspace_required=workspace_required
        )
        if not ok_prep:
            if prep_reason in ("app_hidden", "app_not_full_view"):
                raise GeminiCLIError(
                    prep_reason,
                    "Gemini 窗口当前隐藏或不是全尺寸，后台模式不会把它唤到前台；"
                    "请先在菜单栏点一下 Gemini，让窗口出现后重试。",
                )
            raise GeminiCLIError(prep_reason, f"Could not create a new chat: {prep_reason}.")

    def _verify_dispatch_window_unlocked(
        self, drv: Any, pid: int, poll: dict[str, Any], st: _DispatchState
    ) -> dict[str, Any]:
        """Guard a freshly created chat against hijacking and verify the active window title."""
        active_title = str(poll.get("window_title") or "")
        seed_matches = st.is_seeded and self._poll_starts_with_seed(poll, st.requested_title)
        needs_reopen = bool(
            st.is_fresh
            and not seed_matches
            and (
                (
                    st.is_seeded
                    and st.title_confirmed
                    and (not active_title or active_title in NEW_CHAT_TITLES)
                )
                or (
                    active_title
                    and active_title not in NEW_CHAT_TITLES
                    and not titles_match(st.chat_title, active_title)
                )
            )
        )
        if needs_reopen:
            re_cands = list(dict.fromkeys([st.chat_title, *self.resolve_chat_titles(st.requested_title)]))
            ok_reopen, _, _ = self._open_any_title(drv, pid, re_cands)
            if not ok_reopen:
                raise GeminiCLIError("fresh_chat_lost", "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。")
            poll = drv.poll_conversation(pid)
            active_title = str(poll.get("window_title") or "")
            if st.is_seeded and st.title_confirmed and (
                not active_title or active_title in NEW_CHAT_TITLES
            ):
                raise GeminiCLIError("fresh_chat_lost", "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。")
            if active_title and active_title not in NEW_CHAT_TITLES and not titles_match(st.chat_title, active_title):
                raise GeminiCLIError("fresh_chat_lost", "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。")

        if st.is_fresh:
            if active_title and active_title not in NEW_CHAT_TITLES:
                if active_title != st.chat_title:
                    self.save_alias_safe(st.requested_title, active_title)
                st.chat_title = active_title
                st.title_confirmed = True
        elif not titles_match(st.chat_title, active_title):
            raise GeminiCLIError(
                "title_verification_failed",
                f"Expected '{st.chat_title}', active window is '{active_title}'.",
            )
        elif active_title and active_title != st.chat_title:
            self.save_alias_safe(st.requested_title, active_title)
            st.chat_title = active_title
        return poll

    def _submit_dispatch_prompt_unlocked(
        self,
        drv: Any,
        pid: int,
        st: _DispatchState,
        *,
        message: str,
        raw_mode: bool,
        reply_mode: str,
        workspace_required: bool,
    ) -> str:
        if st.ws_path and not st.is_fresh:
            self._attach_workspace_for_existing(drv, pid, st.ws_path, workspace_required=workspace_required)
        prompt_to_send = (
            message
            if raw_mode
            else build_framed_prompt(
                st.tid, message, self.outbox_file(st.tid), reply_mode=reply_mode,
                title_hint=st.chat_title if st.is_fresh else "",
            )
        )
        ok_sub, sub_reason = drv.write_prompt_and_submit(pid, prompt_to_send)
        if not ok_sub:
            raise GeminiCLIError(
                sub_reason,
                f"Failed to submit prompt to '{st.chat_title}': {sub_reason}",
                exit_code=EXIT_BUSY if sub_reason == "chat_busy" else EXIT_ERROR,
            )
        if st.is_fresh:
            named = drv.wait_for_chat_title(pid, timeout_s=3.0)
            st.title_confirmed = bool(named) or st.title_confirmed
            if named:
                self.save_alias_safe(st.requested_title, named)
                st.chat_title = named
        return sub_reason

    def _advance_dispatch_unlocked(
        self,
        drv: Any,
        pid: int,
        st: _DispatchState,
        *,
        create_if_missing: bool,
        rename_on_create: bool,
        workspace_required: bool,
        busy_wait_timeout: float,
    ) -> bool:
        """Advance DEDUPE/OPEN phases inside ui_guard; returns True when loop should restart immediately."""
        if st.phase == _DispatchPhase.DEDUPE:
            found, st.prefix_only_match = self._dedupe_existing_chat(
                drv, pid, st.requested_title, st.chat_title, force_create=st.force_create
            )
            if found:
                st.phase = _DispatchPhase.OPEN
            elif rename_on_create:
                st.phase = _DispatchPhase.RENAME_CREATE
                return False
            else:
                self._prepare_fresh_chat_unlocked(drv, pid, st.ws_path, workspace_required=workspace_required)
                st.origin = "fresh"
                st.just_created = True
                st.title_confirmed = False
                st.chat_title = st.requested_title
                st.phase = _DispatchPhase.READY
                st.deadline = time.monotonic() + max(1.0, float(busy_wait_timeout))

        if st.phase == _DispatchPhase.OPEN:
            cand_titles = list(dict.fromkeys([st.chat_title, *self.resolve_chat_titles(st.requested_title)]))
            ok_open, opened_title, open_reason = self._open_any_title(drv, pid, cand_titles)
            if not ok_open:
                if (
                    create_if_missing
                    and st.prefix_only_match
                    and open_reason in ("title_verification_failed", "conversation_not_found")
                ):
                    st.force_create = True
                    st.phase = _DispatchPhase.DEDUPE
                    return True
                raise GeminiCLIError(open_reason, f"Could not open chat '{st.chat_title}': {open_reason}")
            if opened_title and opened_title != st.chat_title:
                self.save_alias_safe(st.requested_title, opened_title)
                st.chat_title = opened_title
            st.phase = _DispatchPhase.READY
        return False

    def dispatch_task(
        self,
        chat_title: str,
        message: str,
        *,
        task_id: str | None = None,
        reply_mode: str = "ax",
        raw_mode: bool = False,
        create_if_missing: bool = False,
        workspace: str | None = None,
        workspace_required: bool = False,
        rename_on_create: bool = False,
        wait_for_reply_on_create: bool = True,
        fail_if_busy: bool = False,
        busy_wait_timeout: float = 60.0,
        poll_interval: float = 1.5,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_message_lines: int = DEFAULT_MAX_MESSAGE_LINES,
    ) -> dict[str, Any]:
        self.setup()
        req, resolved, tid, ws_path = self._validate_dispatch_inputs(
            chat_title, message, task_id=task_id, reply_mode=reply_mode, workspace=workspace,
            max_message_bytes=max_message_bytes, max_message_lines=max_message_lines,
        )
        self._align_default_model(req)
        with self._task_lock(tid):
            if self.task_file(tid).exists():
                raise GeminiCLIError("duplicate_task_id", f"Task ID already exists: {tid}")

            st = _DispatchState(
                requested_title=req,
                chat_title=resolved,
                tid=tid,
                ws_path=ws_path,
                phase=_DispatchPhase.DEDUPE if create_if_missing else _DispatchPhase.OPEN,
                deadline=time.monotonic() + max(1.0, float(busy_wait_timeout)),
            )
            poll: dict[str, Any] = {}
            sub_reason = ""
            while True:
                drv, pid = self.require_ready_gui()
                self._refuse_hidden_without_window(drv, pid)
                with self.ui_guard(drv, pid):
                    ok_win, _ = drv.ensure_main_window_silent(pid)
                    if not ok_win:
                        raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
                    if self._advance_dispatch_unlocked(
                        drv, pid, st,
                        create_if_missing=create_if_missing,
                        rename_on_create=rename_on_create,
                        workspace_required=workspace_required,
                        busy_wait_timeout=busy_wait_timeout,
                    ):
                        continue
                    if st.phase == _DispatchPhase.READY:
                        poll = self._verify_dispatch_window_unlocked(drv, pid, drv.poll_conversation(pid), st)
                        if poll.get("confirmation_card"):
                            raise GeminiCLIError(
                                "needs_attention",
                                f"Chat '{st.chat_title}' is waiting on a manual confirmation card ({poll.get('confirmation_card')}).",
                                exit_code=EXIT_NEEDS_ATTENTION,
                            )
                        if poll.get("busy"):
                            if (fail_if_busy and not st.just_created) or time.monotonic() >= st.deadline:
                                raise GeminiCLIError(
                                    "chat_busy",
                                    f"Chat '{st.chat_title}' is currently busy generating a response.",
                                    exit_code=EXIT_BUSY,
                                )
                            if not st.is_fresh:
                                st.phase = _DispatchPhase.OPEN
                        else:
                            st.just_created = False
                            sub_reason = self._submit_dispatch_prompt_unlocked(
                                drv, pid, st, message=message, raw_mode=raw_mode,
                                reply_mode=reply_mode, workspace_required=workspace_required,
                            )
                            break

                if st.phase == _DispatchPhase.RENAME_CREATE:
                    created = self.create_chat(
                        st.requested_title, workspace=st.ws_path, workspace_required=workspace_required,
                        rename=True, wait_for_reply=wait_for_reply_on_create,
                    )
                    st.chat_title = created["chat"]
                    st.title_confirmed = created.get("renameStatus") != "auto_title_pending"
                    st.origin = "seeded"
                    st.just_created = True
                    st.phase = _DispatchPhase.READY
                    st.deadline = time.monotonic() + max(1.0, float(busy_wait_timeout))
                    continue
                time.sleep(min(poll_interval, 2.0))

            now_ts = now_iso()
            record: dict[str, Any] = {
                "schemaVersion": 1,
                "taskId": tid,
                "chat": st.chat_title,
                "requestedChat": st.requested_title,
                "titleConfirmed": st.title_confirmed,
                "status": "in_flight",
                "replyMode": reply_mode,
                "rawMode": raw_mode,
                "sentMessage": message if raw_mode else "",
                "outboxPath": str(self.outbox_file(tid)),
                "submitDetail": sub_reason,
                "baselineTextLen": len(str(poll.get("text") or "")),
                "baselineChunks": clip_baseline_chunks(poll.get("chunks")),
                "createdAt": now_ts,
                "updatedAt": now_ts,
                "completedAt": None,
                "channel": None,
                "reply": None,
            }
            atomic_write_json(self.task_file(tid), record)
            return record

    # --- Polling & reply evaluation ---

    def _scan_recent_sidebar(
        self, drv: Any, pid: int
    ) -> tuple[list[tuple[str, Any]], list[str], set[str], bool, str]:
        observed_rows: list[tuple[str, Any]] = []
        seen_titles: list[str] = []
        sidebar_titles: set[str] = set()
        sidebar_ok = False
        current_win_title = ""
        try:
            with self.ui_guard(drv, pid):
                conv_info, _ = self._list_conversations_with_fallback(drv, pid, max_sidebar=40)
            sidebar_ok = True
            current_win_title = str(conv_info.get("currentTitle") or "")
            for c in conv_info.get("conversations", []):
                if not isinstance(c, dict):
                    continue
                t = c.get("title")
                if isinstance(t, str) and t:
                    sidebar_titles.add(t)
                    if len(seen_titles) < 10 and t not in seen_titles:
                        seen_titles.append(t)
                    observed_rows.append((t, c.get("badge")))
        except Exception:
            # This read only supplies optional badge/title hints. Any AX/ctypes failure
            # (including ctypes.ArgumentError) must degrade to the normal poll path.
            observed_rows.clear()
        return observed_rows, seen_titles, sidebar_titles, sidebar_ok, current_win_title

    def _wait_idle_grace(
        self,
        record: dict[str, Any],
        effective_grace: float,
        persist: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> bool:
        if effective_grace <= 0 or record.get("status") == "needs_attention":
            return False
        idle_wall = record.get("idleSince")
        if not idle_wall:
            persist({"idleSince": now_iso(), "updatedAt": now_iso()})
            return True
        elapsed = iso_age_seconds(idle_wall)
        if elapsed is None or elapsed < 0:
            persist({"idleSince": now_iso(), "updatedAt": now_iso()})
            return True
        return elapsed < effective_grace

    @staticmethod
    def _resolve_task_badge(observed_rows: list[tuple[str, Any]], own_titles: list[str]) -> str | None:
        rows = [(t, b) for t, b in observed_rows if t and any(titles_match(c, t) for c in own_titles)]
        if len(rows) != 1:
            return None
        row_title, row_badge = rows[0]
        exact_attr = any(titles_match(c, row_title, mode="exact") for c in own_titles)
        truncated_target = any(
            c.endswith(("…", "...")) and titles_match(c, row_title, mode="ellipsis") for c in own_titles
        )
        return row_badge if (exact_attr or truncated_target) else None

    def _task_match_context(
        self, record: dict[str, Any]
    ) -> tuple[list[str], list[str], tuple[str, ...]]:
        tid = record["taskId"]
        chat_title = record["chat"]
        requested_chat = str(record.get("requestedChat") or chat_title)
        resolved = self.resolve_chat_titles(requested_chat)
        candidates = list(dict.fromkeys([chat_title, *resolved])) if chat_title != requested_chat else resolved
        confirmed = [chat_title] if record.get("titleConfirmed", True) else []
        own_titles = list(
            dict.fromkeys([*confirmed, *(t for t in (record.get("observedTitles") or []) if isinstance(t, str) and t)])
        )
        raw_mode = bool(record.get("rawMode", False))
        sent_collapsed = " ".join(str(record.get("sentMessage") or "").split())
        if not raw_mode:
            task_markers = (
                f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}",
                f"{SENTINEL_DONE_PREFIX}{tid}{SENTINEL_SUFFIX}",
            )
        elif len(sent_collapsed) >= 24:
            task_markers = (sent_collapsed[:120],)
        else:
            task_markers = ()
        return candidates, own_titles, task_markers

    def _persist_task(self, record: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        merged = self.update_task(record["taskId"], updates, base_record=record)
        record.update(merged)
        return record

    def _complete_task(self, record: dict[str, Any], channel: str, reply: str) -> dict[str, Any]:
        now_ts = now_iso()
        return self._persist_task(
            record,
            {
                "status": "completed",
                "channel": channel,
                "reply": reply,
                "completedAt": now_ts,
                "updatedAt": now_ts,
                "lastLookupError": None,
            },
        )

    def _reset_task_clocks(
        self,
        record: dict[str, Any],
        *,
        status: str = "in_flight",
        clear_lookup_error: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {
            "status": status,
            "idleSince": None,
            "stableSince": None,
            "stableCount": 0,
            "lastReplyHash": None,
            "updatedAt": now_iso(),
        }
        if clear_lookup_error:
            updates["lastLookupError"] = None
        if extra:
            updates.update(extra)
        return self._persist_task(record, updates)

    def _complete_from_outbox(
        self, record: dict[str, Any], *, max_bytes: int, max_lines: int
    ) -> dict[str, Any] | None:
        if bool(record.get("rawMode", False)):
            return None
        tid = record["taskId"]
        outbox_msg = self._try_consume_outbox(tid, max(max_bytes * 2, DEFAULT_MAX_RECEIPT_BYTES))
        if outbox_msg is None:
            return None
        clipped = clip_to_limits(outbox_msg, max_bytes=max_bytes, max_lines=max_lines)
        result = self._complete_task(record, "outbox_json", clipped)
        self._archive_outbox(tid)
        return result

    def _apply_sidebar_badge(self, record: dict[str, Any], badge: str | None) -> dict[str, Any] | None:
        if badge == "needs_attention":
            return self._reset_task_clocks(record, status="needs_attention")
        if badge == "in_progress":
            if (
                record.get("status") != "in_flight"
                or record.get("idleSince")
                or record.get("stableSince")
                or record.get("lastReplyHash")
            ):
                self._reset_task_clocks(record)
            return record
        return None

    def _record_lookup_failure(self, record: dict[str, Any], reason: str, seen_titles: list[str]) -> dict[str, Any]:
        now_ts = now_iso()
        return self._persist_task(
            record,
            {
                "lastLookupError": reason,
                "lastSeenTitles": seen_titles,
                "lastLookupAt": now_ts,
                "lookupFailures": int(record.get("lookupFailures") or 0) + 1,
                "updatedAt": now_ts,
            },
        )

    def _probe_recent_task_chat(
        self,
        drv: Any,
        pid: int,
        record: dict[str, Any],
        *,
        candidates: list[str],
        task_marker: tuple[str, ...],
    ) -> tuple[bool, str, dict[str, Any] | None, list[str]]:
        if not task_marker:
            return False, "conversation_not_found", None, candidates
        for recent in self._recent_chat_titles(drv, pid, limit=5):
            if recent and any(titles_match(c, recent) for c in candidates):
                continue
            ok_try, opened_title, reason_try = self._open_any_title(drv, pid, [recent])
            if not ok_try:
                continue
            cand_probe = drv.poll_conversation(pid)
            body = " ".join(str(cand_probe.get("text") or "").split())
            if any(marker and marker in body for marker in task_marker):
                resolved = opened_title or recent
                self.save_alias_safe(str(record.get("requestedChat") or record["chat"]), resolved)
                return True, reason_try, cand_probe, [resolved, *candidates]
        return False, "conversation_not_found", None, candidates

    def _open_and_poll_task_unlocked(
        self,
        drv: Any,
        pid: int,
        record: dict[str, Any],
        *,
        candidates: list[str],
        own_titles: list[str],
        task_marker: tuple[str, ...],
        sidebar_ok: bool,
        sidebar_titles: set[str],
        current_win_title: str,
    ) -> tuple[bool, str, bool, str, dict[str, Any], list[str]]:
        try:
            self._refuse_hidden_without_window(drv, pid)
            ok_win, _ = drv.ensure_main_window_silent(pid)
        except GeminiCLIError as exc:
            return False, exc.code, False, "conversation_not_found", {}, candidates
        if not ok_win:
            return False, "no_main_window", False, "conversation_not_found", {}, candidates

        def _is_own(title: str) -> bool:
            return bool(title) and any(titles_match(c, title) for c in own_titles)

        ok_open, open_reason = False, "conversation_not_found"
        probe: dict[str, Any] | None = None
        tried_recent = False
        if (
            sidebar_ok
            and self._is_fresh_task(record)
            and not any(_is_own(t) for t in sidebar_titles)
            and not _is_own(current_win_title)
        ):
            tried_recent = True
            ok_open, open_reason, probe, candidates = self._probe_recent_task_chat(
                drv, pid, record, candidates=candidates, task_marker=task_marker
            )
        if not ok_open:
            ok_open, _, open_reason, verified_probe = self._open_task_chat(
                drv, pid, candidates, task_marker, own_titles
            )
            if ok_open and verified_probe is not None:
                probe = verified_probe
        if (
            not ok_open
            and not tried_recent
            and self._is_fresh_task(record)
            and open_reason not in ("ambiguous_title", "app_hidden", "app_not_full_view")
        ):
            probed_ok, probed_reason, probed_poll, probed_candidates = self._probe_recent_task_chat(
                drv, pid, record, candidates=candidates, task_marker=task_marker
            )
            if probed_ok:
                ok_open, open_reason, probe, candidates = (
                    True,
                    probed_reason,
                    probed_poll,
                    probed_candidates,
                )
        poll = (probe if probe is not None else drv.poll_conversation(pid)) if ok_open else {}
        return True, "", ok_open, open_reason, poll, candidates

    def _sync_observed_chat_title(self, record: dict[str, Any], active_now: str) -> None:
        chat_title = record["chat"]
        updates: dict[str, Any] = {}
        if active_now and active_now != chat_title and active_now not in NEW_CHAT_TITLES:
            self.save_alias_safe(str(record.get("requestedChat") or chat_title), active_now)
            updates["chat"] = active_now
        observed = list(
            dict.fromkeys(t for t in [active_now, *record.get("observedTitles", [])] if t and t not in NEW_CHAT_TITLES)
        )[:6]
        if observed != list(record.get("observedTitles") or []):
            updates["observedTitles"] = observed
        if updates or record.get("lastLookupError"):
            updates["lastLookupError"] = None
            updates["updatedAt"] = now_iso()
            self._persist_task(record, updates)

    @staticmethod
    def _is_shrunken_without_echo(
        record: dict[str, Any], poll: dict[str, Any], reply_text: str, has_sentinel: bool
    ) -> bool:
        if has_sentinel:
            return False
        tid = record["taskId"]
        poll_text = str(poll.get("text") or "")
        if f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}" in poll_text:
            return False
        if len(poll_text) > int(record.get("baselineTextLen") or 0) + 4:
            return False
        if not bool(record.get("rawMode", False)):
            return True
        baseline_texts = {str(c).strip() for c in (record.get("baselineChunks") or [])}
        return not reply_text.strip() or reply_text.strip() in baseline_texts

    def _update_stability_window(
        self, record: dict[str, Any], poll: dict[str, Any], reply_text: str
    ) -> dict[str, Any]:
        """Track reply hash stability across polls and complete on 12/25s (raw 4/10s) thresholds."""
        raw_mode = bool(record.get("rawMode", False))
        has_copy = bool(poll.get("has_copy_button"))
        reply_hash = hashlib.sha256(reply_text.encode("utf-8")).hexdigest()
        stable_since_iso = str(record.get("stableSince") or "")
        same_text = bool(record.get("lastReplyHash")) and record.get("lastReplyHash") == reply_hash
        if not (same_text and stable_since_iso):
            return self._persist_task(
                record,
                {"stableSince": now_iso(), "stableCount": 1, "lastReplyHash": reply_hash, "updatedAt": now_iso()},
            )
        stable_count = int(record.get("stableCount") or 0) + 1
        elapsed = iso_age_seconds(stable_since_iso)
        if elapsed is None or elapsed < 0:
            stable_count, elapsed = 1, 0.0
            self._persist_task(record, {"stableSince": now_iso(), "updatedAt": now_iso()})
        if raw_mode:
            min_count, min_sec = (2, RAW_STABLE_SEC_WITH_COPY) if has_copy else (3, RAW_STABLE_SEC_NO_COPY)
        else:
            min_count, min_sec = (3, NO_SENTINEL_STABLE_SEC_WITH_COPY) if has_copy else (4, NO_SENTINEL_STABLE_SEC_NO_COPY)
        if stable_count >= min_count and elapsed >= min_sec:
            return self._complete_task(record, "ax_stable", reply_text)
        return self._persist_task(record, {"stableCount": stable_count, "updatedAt": now_iso()})

    def _evaluate_ax_reply(
        self, record: dict[str, Any], poll: dict[str, Any], *, max_bytes: int, max_lines: int
    ) -> dict[str, Any]:
        has_sentinel, reply_text = extract_gemini_reply(
            poll_text=str(poll.get("text") or ""),
            task_id=record["taskId"],
            baseline_chunks=record.get("baselineChunks"),
            current_chunks=poll.get("chunks"),
            raw_mode=bool(record.get("rawMode", False)),
            sent_message=str(record.get("sentMessage") or ""),
            max_bytes=max_bytes,
            max_lines=max_lines,
        )
        if poll.get("truncated") and not has_sentinel:
            return self._persist_task(
                record,
                {
                    "lastLookupError": "ax_tree_truncated",
                    "stableSince": None,
                    "stableCount": 0,
                    "lastReplyHash": None,
                    "updatedAt": now_iso(),
                },
            )
        if not reply_text or self._is_shrunken_without_echo(record, poll, reply_text, has_sentinel):
            return record
        if has_sentinel:
            return self._complete_task(record, "ax_sentinel", reply_text)
        return self._update_stability_window(record, poll, reply_text)

    def _evaluate_polled_task(
        self,
        record: dict[str, Any],
        poll: dict[str, Any],
        *,
        candidates: list[str],
        task_marker: tuple[str, ...],
        seen_titles: list[str],
        max_bytes: int,
        max_lines: int,
    ) -> dict[str, Any]:
        active_now = str(poll.get("window_title") or "")
        matched = any(titles_match(t, active_now) for t in candidates)
        body_text = " ".join(str(poll.get("text") or "").split())
        if not matched and not any(m and m in body_text for m in task_marker):
            return self._record_lookup_failure(record, f"title_mismatch:{active_now or '(empty)'}", seen_titles)
        self._sync_observed_chat_title(record, active_now)
        if poll.get("confirmation_card"):
            return self._reset_task_clocks(
                record, status="needs_attention", clear_lookup_error=True,
                extra={"confirmationCard": poll.get("confirmation_card")},
            )
        if record.get("status") == "needs_attention":
            self._persist_task(record, {"status": "in_flight", "confirmationCard": None, "updatedAt": now_iso()})
        if poll.get("busy"):
            if (
                record.get("status") != "in_flight"
                or record.get("lastLookupError")
                or record.get("idleSince")
                or record.get("stableSince")
                or record.get("lastReplyHash")
            ):
                self._reset_task_clocks(record, clear_lookup_error=True)
            return record
        return self._evaluate_ax_reply(record, poll, max_bytes=max_bytes, max_lines=max_lines)

    def check_task_once(
        self,
        record: dict[str, Any],
        *,
        grace_seconds: float = 4.0,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_lines: int = DEFAULT_MAX_MESSAGE_LINES,
    ) -> dict[str, Any]:
        if record.get("status") == "completed" and record.get("reply") is not None:
            return record
        candidates, own_titles, task_marker = self._task_match_context(record)
        reply_mode = record.get("replyMode", "auto")

        outbox_result = self._complete_from_outbox(record, max_bytes=max_bytes, max_lines=max_lines)
        if outbox_result is not None:
            return outbox_result

        drv, pid = self.require_ready_gui()
        observed_rows, seen_titles, sidebar_titles, sidebar_ok, current_win_title = self._scan_recent_sidebar(drv, pid)

        if not record.get("rawMode", False):
            tid = record["taskId"]
            tid_titles = self._titles_containing_task_id(sorted(sidebar_titles), tid)
            if tid_titles:
                candidates = list(dict.fromkeys([*tid_titles, *candidates]))
                marked = [t for t in tid_titles if self._title_has_exact_task_marker(t, tid)]
                if marked:
                    own_titles = list(dict.fromkeys([*marked, *own_titles]))

        badge = self._resolve_task_badge(observed_rows, own_titles)
        early_badge = self._apply_sidebar_badge(record, badge)
        if early_badge is not None:
            return early_badge

        effective_grace = 0.0 if (reply_mode == "ax" and badge == "ready") else grace_seconds
        if self._wait_idle_grace(record, effective_grace, lambda u: self._persist_task(record, u)):
            return record

        outbox_result = self._complete_from_outbox(record, max_bytes=max_bytes, max_lines=max_lines)
        if outbox_result is not None:
            return outbox_result

        with self.ui_guard(drv, pid):
            ok_win, win_failure, ok_open, open_reason, poll, candidates = self._open_and_poll_task_unlocked(
                drv, pid, record, candidates=candidates, own_titles=own_titles, task_marker=task_marker,
                sidebar_ok=sidebar_ok, sidebar_titles=sidebar_titles, current_win_title=current_win_title,
            )
        if not ok_win:
            return self._record_lookup_failure(record, win_failure, seen_titles)
        if not ok_open:
            return self._record_lookup_failure(record, open_reason or "conversation_not_found", seen_titles)
        return self._evaluate_polled_task(
            record, poll, candidates=candidates, task_marker=task_marker,
            seen_titles=seen_titles, max_bytes=max_bytes, max_lines=max_lines,
        )

    @staticmethod
    def _build_timeout_result(record: dict[str, Any], task_id: str, timeout: float) -> tuple[int, dict[str, Any]]:
        err_suffix = f" (lastLookupError={record['lastLookupError']})" if record.get("lastLookupError") else ""
        res: dict[str, Any] = {
            "ok": False,
            "taskId": task_id,
            "chat": record["chat"],
            "status": "timeout",
            "message": f"Timed out after {timeout}s waiting for task {task_id}{err_suffix}. "
            f"Resume checking with: gemini-desktop poll {task_id} --wait",
        }
        if record.get("lastLookupError"):
            res["lastLookupError"] = record.get("lastLookupError")
            res["lastSeenTitles"] = record.get("lastSeenTitles") or []
        return EXIT_TIMEOUT, res

    def wait_for_task(
        self,
        task_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.5,
        grace_seconds: float = 4.0,
        wait_attention: bool = False,
        out_path: str | None = None,
        on_done_cmd: str | None = None,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_lines: int = DEFAULT_MAX_MESSAGE_LINES,
    ) -> tuple[int, dict[str, Any]]:
        record = self.load_task(task_id)
        started = time.monotonic()
        deadline = started + max(1.0, float(timeout))
        attention_warned = False

        def _completed(rec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            result: dict[str, Any] = {
                "ok": True,
                "taskId": task_id,
                "chat": rec["chat"],
                "status": "completed",
                "channel": rec.get("channel"),
                "durationMs": round((time.monotonic() - started) * 1000.0, 1),
                "reply": rec.get("reply") or "",
            }
            self._attach_completed_outputs(result, out_path=out_path, on_done_cmd=on_done_cmd)
            return EXIT_OK, result

        while True:
            try:
                record = self.load_task(task_id)
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _completed(record)
            except GeminiCLIError:
                pass
            record = self.check_task_once(
                record, grace_seconds=grace_seconds, max_bytes=max_bytes, max_lines=max_lines
            )
            status = record.get("status")
            if status == "completed":
                return _completed(record)
            if status == "needs_attention":
                if not wait_attention:
                    return EXIT_NEEDS_ATTENTION, {
                        "ok": False,
                        "taskId": task_id,
                        "chat": record["chat"],
                        "status": "needs_attention",
                        "confirmationCard": record.get("confirmationCard"),
                        "message": f"Chat '{record['chat']}' requires manual confirmation in Gemini.app. "
                        f"After confirming, run: gemini-desktop poll {task_id} --wait",
                    }
                if not attention_warned:
                    attention_warned = True
                    print(
                        f"[gemini-desktop] Waiting for manual confirmation in Gemini.app chat '{record['chat']}'...",
                        file=sys.stderr, flush=True,
                    )
            if time.monotonic() >= deadline:
                merged = self.update_task(task_id, {"status": "timeout", "updatedAt": now_iso()}, base_record=record)
                record.update(merged)
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _completed(record)
                return self._build_timeout_result(record, task_id, timeout)
            time.sleep(max(0.2, float(poll_interval)))


# --- Focus guard & CLI commands ---

def _frontmost_app_pid() -> int | None:
    return gemini_ax.front_pid()


def _activate_app(pid: int) -> None:
    gemini_ax._ax_best_effort(lambda: gemini_ax.activate_pid(pid))


@contextmanager
def focus_guard(drv: Any, pid: int) -> Iterator[None]:
    """Best-effort backstop against leaving Gemini.app in the foreground."""
    was_hidden = gemini_ax._ax_best_effort(lambda: bool(drv.is_hidden(pid)), False)
    front_before = _frontmost_app_pid()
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
        info_plist = app_path / "Contents/Info.plist"
        if info_plist.exists():
            version = None
            try:
                plist = plistlib.loads(info_plist.read_bytes())
            except (OSError, plistlib.InvalidFileException, ValueError, KeyError):
                plist = None
            if isinstance(plist, dict):
                version = plist.get("CFBundleShortVersionString")
            return {"installed": True, "path": str(app_path), "version": version}
    return {"installed": False, "path": None, "version": None}


def cmd_doctor(client: GeminiDesktopClient, as_json: bool) -> int:
    client.setup()
    probes = client.probes()
    app_info = read_gemini_app_info()
    tcc_py = resolve_tcc_python()
    win_title = None
    if probes.get("axTrusted") and probes.get("geminiPid"):
        win_title = gemini_ax._ax_best_effort(
            lambda: client.ax().get_window_title(int(probes["geminiPid"])), None
        )
    ready = bool(
        app_info["installed"] and probes.get("geminiRunning")
        and probes.get("axTrusted") and not probes.get("screenLocked")
    )
    report = {
        "ok": ready,
        "python": sys.version.split()[0],
        "pythonExecutable": os.path.realpath(sys.executable),
        "tccPython": tcc_py,
        "stateDir": str(client.state_dir),
        "geminiApp": app_info,
        "probes": probes,
        "geminiWindowTitle": win_title,
    }
    if as_json:
        _print_json(report)
    else:
        print(f"Ready        : {ready}")
        print(f"State Dir    : {client.state_dir}")
        print(f"Python       : {report['python']} ({report['pythonExecutable']})")
        print(f"TCC Python   : {tcc_py}")
        print(f"Gemini.app   : installed={app_info['installed']} version={app_info['version']} running={probes['geminiRunning']} pid={probes['geminiPid']}")
        print(f"AX Trusted   : {probes['axTrusted']} | Screen Locked: {probes['screenLocked']}")
        print(f"Active Title : {win_title!r}")
        if not probes.get("axTrusted"):
            print("Hint         : Grant Accessibility permission to your terminal app (or TCC Python above) in System Settings -> Privacy & Security -> Accessibility.")
    return EXIT_OK if ready else EXIT_ERROR


def cmd_chats(client: GeminiDesktopClient, as_json: bool, include_all: bool = False, limit: int = 100) -> int:
    info = client.list_chats(include_menubar=include_all, max_sidebar=None if include_all else max(1, limit))
    if as_json:
        _print_json({"ok": True, **info})
    else:
        print(f"Active window: {info.get('currentTitle') or info.get('window_title')!r}")
        for idx, c in enumerate(info.get("conversations", []), 1):
            flags = [f for f in ("pinned" if c.get("pinned") else "", str(c["badge"]) if c.get("badge") else "") if f]
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            print(f"{idx:2d}. {c.get('title')}{suffix}")
    return EXIT_OK


def cmd_folders(client: GeminiDesktopClient, as_json: bool) -> int:
    folders = client.list_folders()
    if as_json:
        _print_json({"ok": True, "folders": folders})
    else:
        if not folders:
            print("(no bookmarked folders found in Gemini.app)")
        for f in folders:
            print(f"- {f.get('name')}  ({f.get('path') or 'path unknown'})")
    return EXIT_OK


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
        if args.set_default:
            client.update_config({"defaultModel": res["model"]})
            res["defaultModel"] = res["model"]
        else:
            res["defaultModel"] = client.config().get("defaultModel")
        if args.json:
            _print_json(res)
        else:
            print(f"{res['from']} -> {res['model']}" if res.get("changed") else res["model"])
        return EXIT_OK

    res = {"ok": True, "model": client.current_model(), "defaultModel": client.config().get("defaultModel")}
    if args.json:
        _print_json(res)
    else:
        print(f"Current model : {res['model']}")
        print(f"Default model : {res['defaultModel'] or '(none)'}")
    return EXIT_OK


def cmd_new(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    workspace, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
    res = client.create_chat(
        args.title, workspace=workspace, workspace_required=ws_explicit,
        init_prompt=args.init_prompt, wait_sec=args.wait_sec, rename=args.rename,
    )
    _print_json(res) if args.json else print(res["chat"])
    return EXIT_OK


def cmd_open(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    res = client.open_chat(args.chat)
    _print_json(res) if args.json else print(f"Opened: {res['chat']} ({res['method']})")
    return EXIT_OK


def cmd_read(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    res = client.read_chat(args.chat)
    _print_json(res) if args.json else print(res.get("text") or "")
    return EXIT_OK


def _read_message_arg(args: argparse.Namespace) -> str:
    msg_arg, use_stdin = args.message, bool(args.stdin)
    if msg_arg == "-":
        msg_arg, use_stdin = None, True
    if sum(bool(x) for x in (msg_arg is not None, args.file is not None, use_stdin)) != 1:
        raise GeminiCLIError("invalid_message_source", "Specify exactly one of --message, --file, or --stdin.")
    if msg_arg is not None:
        return msg_arg
    limit = max(1, int(getattr(args, "max_bytes", DEFAULT_MAX_MESSAGE_BYTES))) + 1
    if args.file is not None:
        try:
            raw = read_regular_bytes(Path(args.file).expanduser(), limit)
        except OSError as exc:
            raise GeminiCLIError("invalid_file", f"Could not read --file: {exc}") from exc
        src = "--file"
    else:
        raw = sys.stdin.buffer.read(limit)
        if len(raw) > limit - 1:
            raise GeminiCLIError("message_limit_exceeded", f"stdin exceeds the {limit - 1}B limit.")
        src = "stdin"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GeminiCLIError("invalid_message", f"{src} is not valid UTF-8: {exc}") from exc


def _emit_wait_result(code: int, res: dict[str, Any], as_json: bool) -> int:
    if as_json:
        _print_json(res)
    elif code == EXIT_OK:
        print(res.get("reply") or "")
    else:
        print(res.get("message") or res.get("status"), file=sys.stderr)
    return code


def cmd_ask(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    message = _read_message_arg(args)
    workspace, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
    record = client.dispatch_task(
        args.chat, message, task_id=args.task_id, reply_mode=args.reply_mode, raw_mode=args.raw,
        create_if_missing=args.create, workspace=workspace, workspace_required=ws_explicit,
        rename_on_create=args.rename, wait_for_reply_on_create=bool(args.wait),
        fail_if_busy=args.fail_if_busy, busy_wait_timeout=min(float(args.timeout), 60.0),
        poll_interval=args.poll_interval, max_message_bytes=args.max_bytes, max_message_lines=args.max_lines,
    )
    if not args.wait:
        out = {
            "ok": True, "taskId": record["taskId"], "chat": record["chat"],
            "status": "in_flight", "outboxPath": record["outboxPath"],
        }
        _print_json(out) if args.json else print(record["taskId"])
        return EXIT_OK

    code, res = client.wait_for_task(
        record["taskId"], timeout=args.timeout, poll_interval=args.poll_interval,
        grace_seconds=args.grace, wait_attention=args.wait_attention, out_path=args.out,
        on_done_cmd=args.on_done, max_bytes=args.max_bytes, max_lines=args.max_lines,
    )
    return _emit_wait_result(code, res, args.json)


def cmd_poll(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    client.setup()
    if args.wait:
        code, res = client.wait_for_task(
            args.task_id, timeout=args.timeout, poll_interval=args.poll_interval,
            grace_seconds=args.grace, wait_attention=args.wait_attention, out_path=args.out,
            on_done_cmd=args.on_done, max_bytes=args.max_bytes, max_lines=args.max_lines,
        )
        return _emit_wait_result(code, res, args.json)

    rec = client.check_task_once(
        client.load_task(args.task_id), grace_seconds=0.0,
        max_bytes=args.max_bytes, max_lines=args.max_lines,
    )
    status = rec.get("status")
    res: dict[str, Any] = {
        "ok": status == "completed",
        "taskId": rec["taskId"],
        "chat": rec["chat"],
        "status": status,
        "channel": rec.get("channel"),
        "reply": rec.get("reply"),
    }
    if status == "needs_attention":
        res["confirmationCard"] = rec.get("confirmationCard")
    if status != "completed" and rec.get("lastLookupError"):
        res["lastLookupError"] = rec.get("lastLookupError")
        res["lastSeenTitles"] = rec.get("lastSeenTitles") or []
    if status == "completed":
        client._attach_completed_outputs(res, out_path=args.out, on_done_cmd=args.on_done)
    if args.json:
        _print_json(res)
    elif status == "completed":
        print(rec.get("reply") or "")
    else:
        print(f"{rec['taskId']}: {status}", file=sys.stderr)
    return EXIT_OK if status == "completed" else (EXIT_NEEDS_ATTENTION if status == "needs_attention" else EXIT_TIMEOUT)


def _parse_duration(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])\s*", text or "")
    if not m:
        raise GeminiCLIError("invalid_duration", f"Invalid duration: {text!r} (use e.g. 30m, 2h, 1d)")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_tasks(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    if args.reconcile:
        entries = client.reconcile_tasks(_parse_duration(args.older_than), apply=bool(args.apply))
        res = {
            "ok": True,
            "dryRun": not args.apply,
            "olderThan": args.older_than,
            "wouldAbandon": sum(1 for e in entries if e["action"] == "abandon"),
            "skipped": sum(1 for e in entries if e["action"] == "skip"),
            "tasks": entries,
        }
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
    else:
        if not items:
            print("(no tasks recorded)")
        for it in items:
            print(f"{it.get('taskId')}  [{it.get('status')}]  chat={it.get('chat')!r}  channel={it.get('channel')}")
    return EXIT_OK


def _add_wait_args(p: argparse.ArgumentParser, *, grace_help: str) -> None:
    p.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds (default: 600)")
    p.add_argument("--poll-interval", type=float, default=1.5, help="Polling interval in seconds (default: 1.5)")
    p.add_argument("--grace", type=float, default=2.0, help=grace_help)
    p.add_argument("--wait-attention", action="store_true", help="Keep waiting if Gemini shows a manual confirmation card")
    p.add_argument("--out", help="Write final reply text atomically to this file")
    p.add_argument("--on-done", help="Optional shell command to run upon completion (reply fed via stdin)")
    p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES, help="Max UTF-8 bytes for message/reply")
    p.add_argument("--max-lines", type=int, default=DEFAULT_MAX_MESSAGE_LINES, help="Max lines for message/reply")
    p.add_argument("--json", action="store_true", help="Output structured JSON")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gemini-desktop",
        description="Standalone macOS CLI to automate Google Gemini Desktop (Gemini.app) Task conversations via native Accessibility.",
    )
    p.add_argument(
        "--state-dir",
        default=os.environ.get("GEMINI_DESKTOP_STATE_DIR") or str(DEFAULT_STATE_DIR),
        help="Runtime state/outbox/lock directory (default: ~/.local/share/gemini-desktop)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check Accessibility permission, lock state, and Gemini.app readiness").add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_chats = sub.add_parser("chats", help="List conversations in Gemini.app sidebar")
    p_chats.add_argument("--all", action="store_true", help="Scan full history (default listing stops at 100 recent chats; --all also reads menu bar history and is slower on large accounts)")
    p_chats.add_argument("--limit", type=int, default=100, help="Maximum recent chats to read when --all is not set (default: 100)")
    p_chats.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    sub.add_parser("folders", help="List bookmarked folders visible in Gemini.app").add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_model = sub.add_parser("model", help="Show or switch the Gemini model (Edit -> Next/Previous Model)")
    p_model.add_argument("name", nargs="?", help="Target model name, e.g. Neon")
    p_model.add_argument("--set-default", action="store_true", help="Also persist as the default model for future ask calls")
    p_model.add_argument("--clear-default", action="store_true", help="Clear the persisted default model")
    p_model.add_argument("--direction", choices=("next", "prev"), default="next", help="Cycle direction while searching for the model")
    p_model.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_new = sub.add_parser("new", help="Create a new Task-mode conversation and optionally attach a workspace folder")
    p_new.add_argument("--title", required=True, help="Target conversation title")
    p_new.add_argument("--workspace", help="Absolute path of a folder previously bookmarked in Gemini.app (default: config defaultWorkspace)")
    p_new.add_argument("--no-workspace", action="store_true", help="Do not attach any workspace folder")
    p_new.add_argument("--init-prompt", help="Custom initialization prompt")
    p_new.add_argument("--wait-sec", type=float, default=35.0, help="Seconds to wait for the auto title to settle")
    p_new.add_argument("--rename", action="store_true", help="After creation, ask Gemini to rename the chat to --title (opens its inline editor and briefly activates the app; Gemini may rewrite the title again)")
    p_new.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_open = sub.add_parser("open", help="Silently switch Gemini.app to a conversation by exact title")
    p_open.add_argument("--chat", required=True, help="Exact conversation title")
    p_open.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_read = sub.add_parser("read", help="Read current text and status of a Gemini.app conversation")
    p_read.add_argument("--chat", help="Optional exact conversation title to open before reading")
    p_read.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_ask = sub.add_parser("ask", help="Send a prompt to a Gemini.app conversation and wait for (or queue) its reply")
    p_ask.add_argument("--chat", required=True, help="Exact Gemini.app conversation title")
    p_ask.add_argument("-m", "--message", help="Prompt text (use '-' to read from stdin)")
    p_ask.add_argument("-f", "--file", help="Read prompt text from file")
    p_ask.add_argument("--stdin", action="store_true", help="Read prompt text from stdin")
    p_ask.add_argument("--create", action="store_true", help="Create the Task conversation first if it does not exist")
    p_ask.add_argument("--workspace", help="Workspace folder to attach (default: config defaultWorkspace)")
    p_ask.add_argument("--no-workspace", action="store_true", help="Do not attach any workspace folder")
    p_ask.add_argument("--rename", action="store_true", help="With --create, ask Gemini to rename the new chat to --chat (opens its inline editor and briefly activates the app; Gemini may rewrite the title again)")
    p_ask.add_argument("--raw", action="store_true", help="Send raw message without sentinel/outbox framing")
    p_ask.add_argument("--reply-mode", choices=("ax", "auto", "outbox"), default="ax", help="Reply collection channel (default: ax; 'auto'/'outbox' require outbox dir connected in Gemini.app)")
    p_ask.add_argument("--wait", dest="wait", action="store_true", default=True, help="Wait synchronously for the reply (default)")
    p_ask.add_argument("--no-wait", "--async", dest="wait", action="store_false", help="Submit and return taskId immediately")
    p_ask.add_argument("--fail-if-busy", action="store_true", help="Fail immediately with exit code 4 if target chat is busy")
    p_ask.add_argument("--task-id", help="Optional custom task ID")
    _add_wait_args(p_ask, grace_help="Grace window in seconds after idle before AX capture (default: 2.0)")

    p_poll = sub.add_parser("poll", help="Check or wait for an async task submitted via 'ask --no-wait'")
    p_poll.add_argument("task_id", help="Task ID returned by 'ask --no-wait'")
    p_poll.add_argument("--wait", action="store_true", help="Block until task completes or times out")
    _add_wait_args(p_poll, grace_help="Grace window after idle; only applies with --wait (default: 2.0)")

    p_tasks = sub.add_parser("tasks", help="List recent tasks recorded in state-dir")
    p_tasks.add_argument("--limit", type=int, default=30, help="Maximum number of tasks to show")
    p_tasks.add_argument("--status", help="Only show tasks in this status (e.g. in_flight, completed, abandoned)")
    p_tasks.add_argument("--reconcile", action="store_true", help="Find in-flight records idle longer than --older-than and mark them abandoned (dry-run unless --apply)")
    p_tasks.add_argument("--older-than", default="2h", help="Idle threshold for --reconcile (default: 2h)")
    p_tasks.add_argument("--apply", action="store_true", help="With --reconcile: actually write the abandoned status")
    p_tasks.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    return p


def main(argv: list[str] | None = None, *, ax_driver: Any = None) -> int:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = build_parser().parse_args(argv)
    client = GeminiDesktopClient(state_dir=args.state_dir, ax_driver=ax_driver)
    as_json = bool(getattr(args, "json", False))
    handlers: dict[str, Callable[[], int]] = {
        "doctor": lambda: cmd_doctor(client, as_json),
        "chats": lambda: cmd_chats(client, as_json, include_all=bool(args.all), limit=args.limit),
        "folders": lambda: cmd_folders(client, as_json),
        "model": lambda: cmd_model(client, args),
        "new": lambda: cmd_new(client, args),
        "open": lambda: cmd_open(client, args),
        "read": lambda: cmd_read(client, args),
        "ask": lambda: cmd_ask(client, args),
        "poll": lambda: cmd_poll(client, args),
        "tasks": lambda: cmd_tasks(client, args),
    }
    try:
        handler = handlers.get(args.cmd)
        if handler is None:
            raise GeminiCLIError("unknown_command", f"Unknown command: {args.cmd}")
        return handler()
    except GeminiCLIError as exc:
        _print_json({"ok": False, "error": exc.code, "message": exc.message}) if as_json else print(f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        _print_json({"ok": False, "error": "os_error", "message": str(exc)}) if as_json else print(f"Error [os_error]: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error": "interrupted", "message": "Interrupted by user"}, ensure_ascii=False)) if as_json else print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
