#!/usr/bin/env python3
"""Standalone macOS CLI driver for Google Gemini Desktop (Gemini.app).

Zero external dependencies (Python 3.9+ standard library only).
Derived from xsj0413abc-ui/t3-gemini-bridge (MIT License), decoupled from T3 Code
so any shell script or coding agent can drive Gemini.app Task conversations directly.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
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


DEFAULT_STATE_DIR = Path.home() / ".local/share/gemini-desktop"

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

SENTINEL_START_PREFIX = "[[GEMINI_CLI_START:"
SENTINEL_DONE_PREFIX = "[[GEMINI_CLI_DONE:"
SENTINEL_SUFFIX = "]]"

# Measured delays before Gemini rewrites an auto-generated chat title were 3.8s and 5.0s
# after the first title appeared; settling any sooner can record a title that is about to
# change and poison the alias map used for later addressing.
TITLE_REWRITE_SETTLE_SEC = 6.0

# Non-sentinel stability thresholds to avoid false completions during multi-step pauses.
NO_SENTINEL_STABLE_SEC_WITH_COPY = 12.0
NO_SENTINEL_STABLE_SEC_NO_COPY = 25.0
RAW_STABLE_SEC_WITH_COPY = 4.0
RAW_STABLE_SEC_NO_COPY = 10.0

DEFAULT_MAX_MESSAGE_BYTES = 131072
DEFAULT_MAX_MESSAGE_LINES = 2000
DEFAULT_MAX_RECEIPT_BYTES = 262144
# Task records embed baseline chunks, the sent message and the clipped reply, so they are
# legitimately larger than an outbox receipt. Reading them with the receipt limit made a
# successfully dispatched task unreadable as soon as the transcript was long (R5-1).
TASK_RECORD_MAX_BYTES = 33_554_432

EXIT_OK = 0
EXIT_TIMEOUT = 1
EXIT_ERROR = 2
EXIT_NEEDS_ATTENTION = 3
EXIT_BUSY = 4

_UI_NOISE_EXACT = frozenset({
    "Gemini said",
    "Gemini 说",
    "Show thinking",
    "显示思路",
    "Hide thinking",
    "隐藏思路",
    "Thinking",
    "正在思考",
    "Sources",
    "来源",
    "Sources and related content",
    "来源和相关内容",
    "Good response",
    "Bad response",
    "Share & export",
    "More",
    "Modify response",
    "Drafts",
    "Regenerate draft",
    "Listen",
    "朗读",
    "好回答",
    "不好",
    "分享和导出",
    "修改回答",
    "重新生成草稿",
})


class GeminiCLIError(Exception):
    def __init__(self, code: str, message: str | None = None, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.exit_code = exit_code


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def make_task_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


_MACOS_SYSTEM_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})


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
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw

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
    except Exception as exc:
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
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise GeminiCLIError("write_failed", f"Could not write {path}: {exc}") from exc
    try:
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except OSError as exc:
        # A failed replace leaves the temp file behind; never leak it into the out dir.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise GeminiCLIError("write_failed", f"Could not replace {path}: {exc}") from exc


def atomic_write_json(path: Path, value: Any) -> None:
    payload = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload, mode=0o600)


@contextmanager
def file_lock(path: Path, nonblocking: bool = False) -> Iterator[None]:
    no_symlink(path.parent)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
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
    parts: list[int] = []
    for tok in re.split(r"[^0-9]+", version_str):
        if tok:
            parts.append(int(tok))
    return tuple(parts)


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
    candidates: list[Path] = [
        Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python",
    ]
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


def build_framed_prompt(
    task_id: str,
    message: str,
    outbox_path: Path,
    reply_mode: str = "ax",
    title_hint: str = "",
) -> str:
    """Wrap prompt with split-literal sentinels so prompt echoes never trigger completion.

    title_hint becomes the first line, which is what Gemini derives an auto-generated chat
    title from; without it a freshly created chat gets named after the sentinel line.
    """
    start_tag = f"{SENTINEL_START_PREFIX}{task_id}{SENTINEL_SUFFIX}"
    done_concat_hint = (
        f"end with a standalone line formed by concatenating "
        f"\"{SENTINEL_DONE_PREFIX}\" and \"{task_id}{SENTINEL_SUFFIX}\" "
        f"with no spaces or quotes between them."
    )
    outbox_hint = (
        f"atomically write `{outbox_path}` with JSON containing only "
        f"`{{\"taskId\": \"{task_id}\", \"message\": \"<full summary and absolute paths>\"}}`"
    )

    if reply_mode == "ax":
        instruction = (
            f"When finished, reply directly in this chat and {done_concat_hint}\n"
        )
    elif reply_mode == "outbox":
        instruction = (
            f"When finished, report results by writing a structured receipt: {outbox_hint} "
            f"(if `{outbox_path.parent}` is not yet a Connected Folder in this chat, reply in chat and {done_concat_hint}).\n"
        )
    else:
        instruction = (
            f"When finished, report results (no manual confirmation needed):\n"
            f"- If `{outbox_path.parent}` is a Connected Folder in this chat, {outbox_hint};\n"
            f"- Otherwise reply directly in this chat and {done_concat_hint}\n"
        )

    return (
        f"{title_hint.strip()}\n\n" if title_hint.strip() else ""
    ) + (
        f"{start_tag}\n"
        f"[CLI Auto-Dispatch] taskId={task_id}\n"
        f"{instruction}"
        f"--- TASK ---\n"
        f"{message.rstrip()}\n"
    )


def clip_baseline_chunks(chunks: Any, max_bytes: int = 524288) -> list[str]:
    """Keep the recent baseline tail that extract_gemini_reply actually anchors on.

    The full transcript is not needed: the extractor only looks at base[-1] and base[-8:].
    Storing the whole poll text made task records exceed the read limit on long chats.
    """
    kept = [c for c in (chunks or []) if isinstance(c, str) and c.strip()][-8:]
    total = 0
    out: list[str] = []
    for chunk in reversed(kept):
        size = len(chunk.encode("utf-8"))
        if out and total + size > max_bytes:
            break
        out.append(chunk)
        total += size
    return list(reversed(out))


def clip_to_limits(text: str, max_bytes: int, max_lines: int) -> str:
    lines = text.splitlines()
    notice = "\n\n[Note: Reply truncated to fit CLI size limits; inspect Gemini.app for the full response.]"
    notice_bytes = len(notice.encode("utf-8"))
    clipped = False

    if len(lines) > max_lines:
        lines = lines[: max(1, max_lines - 3)]
        clipped = True
    out = "\n".join(lines).strip()
    target_bytes = max_bytes - (notice_bytes if clipped else 0)
    encoded = out.encode("utf-8")
    if len(encoded) > target_bytes:
        clipped = True
        budget = max(256, max_bytes - notice_bytes)
        out = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    if clipped:
        out = out + notice
    return out


def extract_gemini_reply(
    poll_text: str,
    task_id: str,
    *,
    baseline_text: str = "",
    baseline_chunks: list[str] | None = None,
    current_chunks: list[str] | None = None,
    raw_mode: bool = False,
    sent_message: str = "",
    max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    max_lines: int = DEFAULT_MAX_MESSAGE_LINES,
) -> tuple[bool, str]:
    """Extract only Gemini's new reply for task_id, ignoring prior turns, prompt echoes, and UI chrome."""
    start_marker = f"{SENTINEL_START_PREFIX}{task_id}{SENTINEL_SUFFIX}"
    done_marker = f"{SENTINEL_DONE_PREFIX}{task_id}{SENTINEL_SUFFIX}"
    # Only a marker carrying a real task id (YYYYMMDD-HHMMSS-*) marks a turn boundary.
    # Replies often quote the sentinel syntax with placeholders such as "[[..._DONE:{tid}]]"
    # while explaining or testing it; treating those as later turns truncates the whole reply.
    any_done_re = re.compile(r"\[\[(?:GEMINI_CLI|T3_BRIDGE)_DONE:(\d{8}-\d{6}-[^\]]+)\]\]")

    if current_chunks is not None:
        chunks = [c for c in current_chunks if c and c.strip()]
        base = [c for c in (baseline_chunks or []) if c and c.strip()]

        last_start_idx = -1
        if not raw_mode:
            start_idxs = [idx for idx, ch in enumerate(chunks) if start_marker in ch]
            echo_idxs = [idx for idx in start_idxs if "--- TASK ---" in chunks[idx]]
            # The dispatched prompt echo always carries the "--- TASK ---" header. A reply
            # that quotes the marker (audits do exactly that) does not, so it must not be
            # mistaken for the turn boundary.
            if echo_idxs:
                last_start_idx = echo_idxs[0]
            elif start_idxs:
                last_start_idx = start_idxs[0]
        cut_idx = (last_start_idx + 1) if last_start_idx != -1 else 0

        if not raw_mode:
            for idx, ch in enumerate(chunks):
                for m in any_done_re.finditer(ch):
                    if m.group(0) == done_marker:
                        continue
                    # Another task's real sentinel only marks a turn boundary when it precedes
                    # this task's start marker. After it, the text is our own reply quoting an
                    # id (audits do exactly that), and cutting there would truncate the reply.
                    if last_start_idx == -1 or idx < last_start_idx:
                        cut_idx = max(cut_idx, idx + 1)

        baseline_already_passed = (
            bool(base)
            and last_start_idx != -1
            and base[-1] in chunks[:last_start_idx]
        )
        if base and not baseline_already_passed:
            if last_start_idx == -1:
                # The stored baseline may be a clipped tail (C4..C11) while the transcript
                # still starts at C0. Locate the whole stored block first; comparing only
                # chunks[:k] against base[-k:] misses that layout and then falls into the
                # anchor search, which used to find the *new* reply's repeated phrase.
                block_end = 0
                if base and len(chunks) >= len(base):
                    base_len = len(base)
                    for i in range(len(chunks) - base_len + 1):
                        if chunks[i : i + base_len] == base:
                            block_end = i + base_len
                            break
                if block_end:
                    cut_idx = max(cut_idx, block_end)
                else:
                    max_k = min(len(base), len(chunks))
                    matched_prefix = 0
                    for k in range(max_k, 0, -1):
                        if chunks[:k] == base[-k:]:
                            matched_prefix = k
                            break
                    if matched_prefix > 0:
                        cut_idx = max(cut_idx, matched_prefix)
                    else:
                        for anchor in reversed(base[-8:]):
                            if len(anchor) < 6:
                                continue
                            for idx in range(len(chunks) - 1, -1, -1):
                                if chunks[idx] == anchor:
                                    cut_idx = max(cut_idx, idx + 1)
                                    break
                            if cut_idx > 0:
                                break
            # When the echo was found, everything after it is this task's reply. Searching
            # baseline anchors there used to cut the reply at any repeated heading (for
            # example "## Summary") whose baseline copy had scrolled out of the AX tree.

        # Raw mode has no start marker. Search for the sent bubble only after the
        # baseline: an identical prompt from an earlier turn must not become this turn's
        # boundary, and a prompt that has not been answered yet is still cut off.
        if raw_mode and sent_message:
            sent_norm = sent_message.strip()
            sent_lines = [ln.strip() for ln in sent_norm.splitlines() if ln.strip()]
            if sent_norm:
                found = False
                for idx in range(cut_idx, len(chunks)):
                    if chunks[idx].strip() == sent_norm:
                        cut_idx = idx + 1
                        found = True
                        break
                if not found and len(sent_lines) >= 2:
                    span = len(sent_lines)
                    for idx in range(cut_idx, len(chunks) - span + 1):
                        if [c.strip() for c in chunks[idx : idx + span]] == sent_lines:
                            cut_idx = idx + span
                            break

        tail_chunks = chunks[cut_idx:]

        # In raw mode (no start sentinel), strip leading echoed user prompt bubble if present
        if raw_mode and sent_message and tail_chunks:
            sent_norm = sent_message.strip()
            if tail_chunks[0].strip() == sent_norm:
                tail_chunks = tail_chunks[1:]
            else:
                sent_lines = [ln.strip() for ln in sent_norm.splitlines() if ln.strip()]
                if sent_lines and len(tail_chunks) >= len(sent_lines):
                    if [c.strip() for c in tail_chunks[: len(sent_lines)]] == sent_lines:
                        tail_chunks = tail_chunks[len(sent_lines) :]

        raw_reply = "\n".join(tail_chunks)
    else:
        raw_reply = poll_text or ""
        if not raw_mode and start_marker in raw_reply:
            positions: list[int] = []
            pos = raw_reply.find(start_marker)
            while pos != -1:
                positions.append(pos)
                pos = raw_reply.find(start_marker, pos + 1)
            cut = next((p for p in positions if "--- TASK ---" in raw_reply[p:]), positions[0])
            after = raw_reply[cut + len(start_marker):]
            if "--- TASK ---" in after:
                # The body after the header is the user's prompt. With no chunk list there
                # is no boundary between it and the reply, so do not return either.
                return False, ""
            raw_reply = after
        elif baseline_text and raw_reply.startswith(baseline_text):
            raw_reply = raw_reply[len(baseline_text) :]
        if raw_mode and sent_message:
            sent_norm = sent_message.strip()
            if raw_reply.strip().startswith(sent_norm):
                raw_reply = raw_reply.strip()[len(sent_norm) :].lstrip()

    has_sentinel = (not raw_mode) and (done_marker in raw_reply)

    cleaned_lines: list[str] = []
    skip_prompt_echo = False
    raw_lines = raw_reply.splitlines()
    for line_no, line in enumerate(raw_lines):
        s = line.strip()
        if not raw_mode and s == start_marker:
            # Only a marker line followed by the dispatch header is a prompt echo. A reply
            # that quotes the marker (on its own line or inline) must not swallow the rest
            # of the answer, including its sentinel.
            lookahead = "\n".join(raw_lines[line_no + 1 : line_no + 6])
            if "[CLI Auto-Dispatch]" in lookahead or "--- TASK ---" in lookahead:
                skip_prompt_echo = True
                continue
        if skip_prompt_echo:
            if "--- TASK ---" in s:
                skip_prompt_echo = False
            continue
        stop_after_line = False
        if not raw_mode:
            if s == done_marker:
                break
            if done_marker in s:
                s = s.replace(done_marker, "").strip()
                if not s:
                    break
                line = s
                # The sentinel ends this task's reply. AX tree order can place a stray tail
                # node from the previous turn after it (observed live as "OK\ninfo"); that
                # text belongs to an older reply and must not leak into this one.
                stop_after_line = True
        if s in _UI_NOISE_EXACT or s in gemini_ax.CHROME_TEXTS:
            if stop_after_line:
                # The sentinel line itself is UI noise (e.g. prefixed by "Copy"); the reply
                # still ends here, so a stray tail after it must not leak in.
                break
            continue
        cleaned_lines.append(line)
        if stop_after_line:
            break

    cleaned = "\n".join(cleaned_lines).strip()
    if not cleaned:
        return has_sentinel, ""
    return has_sentinel, clip_to_limits(cleaned, max_bytes=max_bytes, max_lines=max_lines)


class GeminiDesktopClient:
    """High-level standalone client around gemini_ax.MacOSAXBridge."""

    def __init__(
        self,
        state_dir: Path | str = DEFAULT_STATE_DIR,
        ax_driver: Any = None,
    ) -> None:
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
            raise GeminiCLIError(
                "ax_bridge_unavailable", "Could not initialize the macOS Accessibility bridge."
            )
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
        """Refuse commands that would restore a hidden app's closed window only to fail.

        The restore flashes Gemini on screen; open_conversation would then return app_hidden.
        Callers check this before ensure_main_window_silent.
        """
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
        """Serialize Gemini UI access and guarantee the app never ends up in the foreground.

        The lock is taken first: recording the front app and hidden state before waiting for
        a lock other processes may hold for seconds restores a stale snapshot afterwards.
        """
        with self.ui_lock():
            with focus_guard(drv, pid):
                yield

    def config(self, *, strict: bool = False) -> dict[str, Any]:
        path = self.state_dir / "config.json"
        if not path.exists():
            return {"schemaVersion": 1, "defaultModel": None, "defaultWorkspace": None}
        try:
            data = decode_strict_json(read_regular_bytes(path, 65536))
        except (GeminiCLIError, OSError):
            if strict:
                # Callers that are about to rewrite the file must not treat an unreadable
                # file as empty: that would silently drop every existing setting.
                raise
            return {"schemaVersion": 1, "defaultModel": None, "defaultWorkspace": None}
        if not isinstance(data, dict):
            return {"schemaVersion": 1, "defaultModel": None, "defaultWorkspace": None}
        data.setdefault("schemaVersion", 1)
        data.setdefault("defaultModel", None)
        data.setdefault("defaultWorkspace", None)
        return data

    def save_config(self, cfg: dict[str, Any]) -> None:
        with file_lock(self.state_dir / ".config.lock"):
            atomic_write_json(self.state_dir / "config.json", cfg)

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Atomically read-modify-write config.json under a cross-process file lock."""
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
                # save_alias() read-modify-writes this file; swallowing a read error here
                # would replace the whole alias table with a single entry.
                raise
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, list[str]] = {}
        for k, v in data.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, str):
                out[k] = [v]
            elif isinstance(v, list):
                picks = [x for x in v if isinstance(x, str) and x]
                if picks:
                    out[k] = picks
        return out

    def save_alias_safe(self, requested: str, actual: str) -> None:
        """Best-effort alias write used on paths where a prompt has already been sent."""
        try:
            self.save_alias(requested, actual)
        except (GeminiCLIError, OSError) as exc:
            print(f"gemini-desktop: warning: alias not saved: {exc}", file=sys.stderr)

    def save_alias(self, requested: str, actual: str) -> None:
        """Remember a title Gemini assigned to a chat.

        Gemini rewrites an auto title more than once (a sentinel-derived first title, then a
        clean summary after the reply), so a single mapping goes stale; every observed title
        is kept and tried in turn when addressing the chat.
        """
        if not requested or not actual or requested == actual:
            return
        if actual in gemini_ax.NEW_CHAT_TITLES:
            # "New chat" is a placeholder shared by every empty conversation; recording it
            # would make later addressing match whatever empty window happens to be open.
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
        """All titles worth trying for one chat: most recently observed actual titles first, requested title last."""
        mapped = self.aliases().get(title, [])
        ordered = [*reversed(mapped), title]
        seen: set[str] = set()
        return [t for t in ordered if t and not (t in seen or seen.add(t))]

    def resolve_chat_title(self, title: str) -> str:
        titles = self.resolve_chat_titles(title)
        return titles[0] if titles else title

    def _conversation_titles_for_dedupe(self, drv: Any, pid: int) -> set[str]:
        """Titles that prove a chat already exists: sidebar, live window title, Chats menu fallback.

        Only the recent sidebar window is scanned by default: a full 700+ row walk costs ~15s.
        Task mode hides the sidebar entirely, so an empty result falls back to the Chats menu
        instead of concluding that no chat exists.
        """
        info = drv.list_conversations(pid, include_menubar=False, max_sidebar=80)
        sidebar_titles = {
            c.get("title")
            for c in info.get("conversations", [])
            if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")
        }
        titles = set(sidebar_titles)
        # The fallback keys on the *sidebar* being empty, not on the merged set: a live
        # window title used to make `titles` non-empty in Task mode and skip the Chats menu,
        # so an existing chat was recreated anyway.
        if not sidebar_titles:
            mb = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
            titles |= {
                c.get("title")
                for c in mb.get("conversations", [])
                if isinstance(c, dict) and isinstance(c.get("title"), str) and c.get("title")
            }
        current = str(info.get("currentTitle") or "")
        if current:
            titles.add(current)
        return titles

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
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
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
        # Hold the shared UI lock across the whole cycle: pressing one step, releasing, and
        # re-reading lets another process insert its own step and makes both miss the target.
        with self.ui_lock():
            with focus_guard(drv, pid):
                # set_model's preliminary read happened outside the lock; re-check now that
                # the cycle owns the UI so a concurrent switch cannot make both miss.
                name_now = drv.get_selected_model(pid) or ""
                if name_now.lower() == target_l:
                    return name_now, 0
                for step in range(max_steps):
                    self._press_model_menu_unlocked(pairs)
                    time.sleep(0.35)
                    name = drv.get_selected_model(pid) or ""
                    if name.lower() == target_l:
                        return name, step + 1
                    if seen and name == seen[-1]:
                        continue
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
        """Return (path, explicit). Without --workspace, fall back to config's defaultWorkspace.

        The default is what lets every dispatch reach the work tree; --no-workspace opts out
        for pure Q&A where attaching a folder only adds a UI step.
        """
        if explicit:
            return explicit, True
        if no_workspace:
            return None, False
        default = self.config().get("defaultWorkspace")
        if isinstance(default, str) and default.strip():
            default_path = Path(default).expanduser()
            if not default_path.is_dir():
                print(
                    f"gemini-desktop: warning: defaultWorkspace '{default_path}' is missing; "
                    "continuing without a workspace",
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
            # The selector is hidden while a clarifying/confirmation card is showing;
            # that is reported separately, so don't fail dispatch on the model check.
            if exc.code == "model_unavailable":
                return None
            raise
        if current.lower() == default_model.strip().lower():
            return None
        return self.set_model(default_model)

    def _align_default_model(self, requested_title: str | None = None) -> dict[str, Any] | None:
        """Apply defaultModel even when Gemini's main window is currently closed.

        The model selector only exists while a window exists, so the old order (align, then
        restore) silently violated the persisted model constraint. A hidden window is only
        usable when the requested chat is already open (switching would be refused); in that
        case the model is still aligned so the message does not go out under the old model.
        """
        default_model = self.config().get("defaultModel")
        if not isinstance(default_model, str) or not default_model.strip():
            return None
        drv, pid = self.require_ready_gui()
        if drv.is_hidden(pid):
            try:
                current = drv.get_window_title(pid) or ""
            except Exception:
                return None
            wanted = set(self.resolve_chat_titles(requested_title)) if requested_title else set()
            if requested_title:
                wanted.add(requested_title)
            if not current or not any(gemini_ax.titles_equal(w, current) for w in wanted):
                # Dispatch will refuse to show a hidden window; don't touch the global model.
                return None
        if not drv.has_usable_main_window(pid):
            with self.ui_lock():
                with focus_guard(drv, pid):
                    ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                return None
        return self.apply_default_model()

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
        """Atomically read-modify-write a task record under a per-task cross-process lock."""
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
                and updates.get("status") != "completed"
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
            # read_regular_bytes refuses symlinks with ELOOP; an uncaught OSError would
            # print a traceback and break the --json contract.
            raise GeminiCLIError(
                "task_record_unreadable", f"Could not read task record {path}: {exc}"
            ) from exc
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
                # A dangling symlink must not abort listing; sort it last and skip it below.
                return 0

        paths = sorted(
            (self.state_dir / "tasks").glob("*.json"),
            key=_mtime_ns,
            reverse=True,
        )
        for path in paths:
            if len(items) >= limit:
                break
            if path.name.startswith(".") or path.is_symlink():
                continue
            try:
                rec = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
                if isinstance(rec, dict) and (status is None or rec.get("status") == status):
                    items.append(
                        {
                            "taskId": rec.get("taskId"),
                            "chat": rec.get("chat"),
                            "status": rec.get("status"),
                            "channel": rec.get("channel"),
                            "createdAt": rec.get("createdAt"),
                            "updatedAt": rec.get("updatedAt"),
                            "completedAt": rec.get("completedAt"),
                        }
                    )
            except Exception:
                continue
        return items

    def reconcile_tasks(self, older_than_s: float, apply: bool = False) -> list[dict[str, Any]]:
        """Mark stale in-flight records abandoned; never deletes and never touches other states.

        'abandoned' is bookkeeping only: an explicit `poll <taskId>` still checks the chat and
        can complete the task, because check_task_once only short-circuits on completed records.
        A pending outbox receipt is never abandoned; the next poll consumes it instead.
        """
        self.setup()
        now = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for path in sorted((self.state_dir / "tasks").glob("*.json")):
            if path.name.startswith(".") or path.is_symlink():
                continue
            try:
                rec = decode_strict_json(read_regular_bytes(path, TASK_RECORD_MAX_BYTES))
            except Exception:
                continue
            if not isinstance(rec, dict) or rec.get("status") != "in_flight":
                continue
            tid = str(rec.get("taskId") or "")
            if not tid or not TASK_ID_RE.fullmatch(tid):
                continue
            stamp = rec.get("updatedAt") or rec.get("createdAt")
            try:
                when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                age_s = (now - when).total_seconds()
            except (TypeError, ValueError):
                # Covers a naive ISO value too: subtraction raises TypeError, not ValueError.
                age_s = (
                    now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                ).total_seconds()
            if age_s < older_than_s:
                continue
            entry = {
                "taskId": tid,
                "chat": rec.get("chat"),
                "updatedAt": stamp,
                "ageSeconds": int(age_s),
                "action": "abandon",
                "reason": (
                    "chat_deleted"
                    if rec.get("lastLookupError") == "conversation_not_found"
                    else "stale_inactive"
                ),
            }
            outbox = self.state_dir / "outbox" / f"{tid}.json"
            if outbox.exists() and not outbox.is_symlink():
                entry["action"] = "skip"
                entry["reason"] = "outbox_pending"
            elif apply and entry["action"] == "abandon":
                def _still_stale(current: dict[str, Any], _cutoff: float = older_than_s) -> bool:
                    # Re-check under the record lock: a concurrent poll may have refreshed
                    # updatedAt or raised the task to needs_attention since our first read.
                    if current.get("status") != "in_flight":
                        return False
                    if (self.state_dir / "outbox" / f"{tid}.json").exists():
                        return False
                    stamp2 = current.get("updatedAt") or current.get("createdAt")
                    try:
                        when2 = datetime.fromisoformat(str(stamp2).replace("Z", "+00:00"))
                        return (datetime.now(timezone.utc) - when2).total_seconds() >= _cutoff
                    except (TypeError, ValueError):
                        return True

                updated = self.update_task(
                    tid,
                    {
                        "status": "abandoned",
                        "previousStatus": "in_flight",
                        "abandonedAt": now_iso(),
                        "abandonedReason": entry["reason"],
                        "updatedAt": now_iso(),
                    },
                    base_record=rec,
                    guard=_still_stale,
                )
                if updated.get("status") != "abandoned":
                    entry["action"] = "skip"
                    entry["reason"] = "changed_during_reconcile"
            out.append(entry)
        return out

    def list_chats(self, include_menubar: bool = False, max_sidebar: int | None = None) -> dict[str, Any]:
        self.setup()
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            try:
                info = drv.list_conversations(
                    pid, include_menubar=include_menubar, max_sidebar=max_sidebar
                )
            except TypeError:
                return drv.list_conversations(pid)
            if not include_menubar and not info.get("conversations"):
                # Task mode hides the sidebar outright; the Chats menu is the only listing.
                try:
                    mb = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
                except TypeError:
                    return info
                fallback = [
                    c for c in mb.get("conversations", []) if isinstance(c, dict)
                ]
                if fallback:
                    info = {**info, "conversations": fallback, "menubarFallback": True}
            return info

    def list_folders(self) -> list[dict[str, Any]]:
        self.setup()
        drv, pid = self.require_ready_gui()
        self._refuse_hidden_without_window(drv, pid)
        if drv.is_hidden(pid):
            # Verified live: a hidden app enumerates the folder menu as empty even when
            # folders are bookmarked, so an empty list would be a lie.
            raise GeminiCLIError(
                "app_hidden",
                "Gemini 当前处于隐藏状态，文件夹菜单无法可靠读取；请先让窗口出现再重试。",
            )
        with self.ui_guard(drv, pid):
            ok_win, _ = drv.ensure_main_window_silent(pid)
            if not ok_win:
                raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
            raw = drv.list_bookmarked_folders(pid)
            # The AX layer reports folder labels as plain strings; callers expect objects.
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

        # The init prompt doubles as the auto-title seed so an un-renamed chat is still
        # identifiable; renaming opens an inline editor and activates Gemini.
        prompt = init_prompt or clean_title
        drv, pid = self.require_ready_gui()
        with self.ui_guard(drv, pid):
            # A rename opens an inline editor and activates Gemini; always try to put the
            # previous front app back (and re-hide a hidden window) on every exit path.
            with focus_guard(drv, pid):
                ok, final_title, detail = drv.create_task_conversation(
                    pid,
                    target_title=clean_title,
                    init_prompt=prompt,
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
            # Async dispatch returned before Gemini named the chat; keep addressing it by the
            # requested title and let the next poll record the real one.
            final_title = clean_title
        elif final_title and final_title != clean_title:
            # Covers a normal auto title and a requested rename that degraded back to the
            # auto title; either way the requested name must stay addressable.
            self.save_alias_safe(clean_title, final_title)
        return {
            "ok": True,
            "requestedTitle": clean_title,
            "chat": final_title,
            "renameStatus": detail,
            "workspace": ws_path,
        }

    @staticmethod
    def _normalize_title(title: str) -> str:
        """Collapse whitespace/newlines and strip the quotes Gemini wraps around auto titles."""
        collapsed = re.sub(r"\s+", " ", title).strip()
        return collapsed.strip("\"'`“”‘’「」『』").strip()

    @staticmethod
    def _titles_containing_task_id(titles: list[str], tid: str) -> list[str]:
        """Titles that embed this task's id: the most reliable address Gemini cannot rewrite away."""
        if not tid:
            return []
        out: list[str] = []
        for t in titles:
            if isinstance(t, str) and tid in t and t not in out:
                out.append(t)
        return out

    @classmethod
    def _title_matches(cls, expected: str, actual: str, method: str = "") -> bool:
        """Accept an exact window title, a normalized variant, or the truncated sidebar prefix/ellipsis.

        Gemini rewrites auto titles several times and wraps multi-line ones in curly quotes,
        so every entry point must use this same rule.
        """
        if not actual:
            return False
        if actual == expected:
            return True
        norm_expected = cls._normalize_title(expected)
        norm_actual = cls._normalize_title(actual)
        if norm_actual and norm_actual == norm_expected:
            return True
        if "\n" in actual or "\r" in actual or "\n" in expected or "\r" in expected:
            # Gemini wraps multi-line auto titles; whitespace at the line breaks is not part
            # of the name, so compare again with all whitespace removed.
            if re.sub(r"\s+", "", norm_actual) == re.sub(r"\s+", "", norm_expected) and norm_actual:
                return True
        if method == "sidebar_prefix" and norm_actual and norm_expected.startswith(norm_actual):
            return True
        # Either side may be the truncated one, and any open route (sidebar, Chats menu,
        # search) can report the match. Require an actual ellipsis so that an unrelated
        # shorter title is not accepted as a prefix collision.
        return gemini_ax.titles_ellipsis_match(actual, expected)

    @staticmethod
    def _poll_starts_with_seed(poll: dict[str, Any], seed: str) -> bool:
        """True when the transcript's first bubble is exactly the seed prompt we sent."""
        want = seed.strip()
        if not want:
            return False
        chunks = poll.get("chunks")
        if isinstance(chunks, list):
            first = next(
                (str(c).strip() for c in chunks if c is not None and str(c).strip()), ""
            )
            if first:
                return first == want or first.startswith(want + "\n")
        body = str(poll.get("text") or "").strip()
        return bool(body) and (body == want or body.startswith(want + "\n"))

    def _open_any_title(self, drv: Any, pid: int, titles: list[str]) -> tuple[bool, str, str]:
        """Open the first candidate title that actually resolves to the active window."""
        last_reason = "conversation_not_found"
        last_idx = len(titles) - 1
        for idx, cand in enumerate(titles):
            use_deep = idx == last_idx
            try:
                # Restore immediately after the switch press: if the press raised Gemini,
                # the outer guard would otherwise only fix it after the rest of the scan.
                with focus_guard(drv, pid):
                    ok, reason = drv.open_conversation(pid, cand, deep=use_deep)
            except TypeError:
                with focus_guard(drv, pid):
                    ok, reason = drv.open_conversation(pid, cand)
            if not ok:
                last_reason = reason
                if reason == "ambiguous_title":
                    # Another alias may name a different chat; continuing would hide the
                    # ambiguity and could silently open the wrong conversation.
                    return False, "", reason
                continue
            actual = drv.get_window_title(pid) or ""
            if self._title_matches(cand, actual, reason):
                return True, actual or cand, reason
        return False, "", last_reason

    def _open_task_chat(
        self,
        drv: Any,
        pid: int,
        titles: list[str],
        marker: str,
        own_titles: list[str],
    ) -> tuple[bool, str, str, dict[str, Any] | None]:
        """Open a task's chat and verify the dispatch marker in its body.

        The alias table is keyed by the user's logical name, so reusing a name can list
        another chat's titles as candidates. Title verification alone would accept that
        chat (its title is in the list); the task marker in the body is chat-specific.
        A candidate matching one of this task's own recorded titles is accepted without the
        marker (the dispatch may still be settling, and the title itself is task-specific).
        Without a marker (raw + short prompt) the first title match is accepted as before.
        """
        last_reason = "conversation_not_found"
        last_idx = len(titles) - 1
        own_exact = {t for t in own_titles}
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
            if not self._title_matches(cand, actual, reason):
                last_reason = "title_verification_failed"
                continue
            if not marker or any(gemini_ax.titles_equal(t, cand) for t in own_exact):
                return True, actual or cand, reason, None
            probe = drv.poll_conversation(pid)
            body = " ".join(str(probe.get("text") or "").split())
            if marker in body:
                return True, actual or cand, reason, probe
            last_reason = f"title_mismatch:{actual or '(empty)'}"
        return False, "", last_reason, None

    @staticmethod
    def _is_fresh_task(record: dict[str, Any], window_sec: float = 900.0) -> bool:
        created = record.get("createdAt")
        if not isinstance(created, str):
            return False
        try:
            ts = datetime.fromisoformat(created.replace("Z", "+00:00"))
            return (datetime.now(timezone.utc) - ts).total_seconds() <= window_sec
        except (TypeError, ValueError):
            return False

    def _recent_chat_titles(self, drv: Any, pid: int, limit: int = 5) -> list[str]:
        """Recent unpinned chat titles, falling back to the Chats menu in Task mode.

        Pinned chats stay at the top of the sidebar forever, so the newest chat is the first
        row after the pinned block. Several titles are returned because concurrent
        --no-wait dispatches put a renamed chat at row 2 or 3, not always row 1.
        """
        # Pinned chats stay at the top forever; leaving room for only one screen of rows
        # meant a handful of pinned chats hid every recent one from the probe.
        info = drv.list_conversations(pid, include_menubar=False, max_sidebar=max(limit * 4, 40))
        titles = [
            str(c["title"])
            for c in info.get("conversations", [])
            if isinstance(c, dict) and c.get("title") and not c.get("pinned")
        ]
        if not titles:
            mb = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
            titles = [
                str(c["title"])
                for c in mb.get("conversations", [])
                if isinstance(c, dict) and c.get("title")
            ]
        out: list[str] = []
        for title in titles:
            if title not in out:
                out.append(title)
            if len(out) >= limit:
                break
        return out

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
        reason = ""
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
        if titles and not any(self._title_matches(t, actual, reason) for t in titles):
            raise GeminiCLIError(
                "title_verification_failed",
                f"Expected window title '{chat_title}', got '{actual}'.",
            )
        return {"ok": True, **poll}

    def _try_consume_outbox(self, task_id: str, max_bytes: int) -> str | None:
        path = self.outbox_file(task_id)
        if not path.exists():
            return None
        try:
            raw = read_regular_bytes(path, max_bytes)
            data = decode_strict_json(raw)
        except (GeminiCLIError, OSError):
            # File might still be mid-write if Gemini didn't write atomically; skip this tick
            return None
        if not isinstance(data, dict):
            return None
        if data.get("taskId") != task_id:
            return None
        msg = data.get("message")
        if not isinstance(msg, str) or not msg.strip() or "\x00" in msg:
            return None
        # The caller archives the file only after the completed record is on disk; moving it
        # here would lose the receipt if that write fails or the process dies in between.
        return msg.strip()

    def _archive_outbox(self, task_id: str) -> None:
        dest = self.state_dir / "done" / f"{task_id}.outbox.json"
        try:
            os.replace(self.outbox_file(task_id), dest)
        except OSError:
            pass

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
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=60,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {
                "command": cmd,
                "exitCode": 124,
                "stdout": "",
                "stderr": "on-done command timed out after 60s",
            }
        except OSError as exc:
            return {"command": cmd, "exitCode": 125, "stdout": "", "stderr": str(exc)}
        return {
            "command": cmd,
            "exitCode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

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
        if not chat_title or not chat_title.strip():
            raise GeminiCLIError("invalid_chat", "Chat title cannot be empty.")
        requested_title = chat_title.strip()
        chat_title = self.resolve_chat_title(requested_title)
        if not chat_title:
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
        self._align_default_model(requested_title)
        # Hold the per-task lock across submit and the record write. Checking existence
        # and writing the record in separate lock blocks let two racers with the same
        # --task-id both reach Gemini before the duplicate was detected.
        with self._task_lock(tid):
            if self.task_file(tid).exists():
                raise GeminiCLIError("duplicate_task_id", f"Task ID already exists: {tid}")

            # Creation, dedupe and the first submit share one ui_guard: a gap between
            # "fresh chat prepared" and "prompt sent" lets another process switch or create
            # a chat, and this prompt would land there instead.
            fresh_chat = False
            fresh_seeded = False
            title_confirmed = True
            just_created = False
            create_pending = bool(create_if_missing)
            rename_create_pending = False
            # Set when dedupe matched only via a truncated sidebar row and opening that row
            # failed to verify the longer requested title. The row was another chat sharing
            # the prefix, so --create must proceed instead of failing the dispatch.
            force_create = False
            prefix_only_match = False
            deadline = time.monotonic() + max(1.0, float(busy_wait_timeout))
            while True:
                drv, pid = self.require_ready_gui()
                self._refuse_hidden_without_window(drv, pid)
                with self.ui_guard(drv, pid):
                    ok_win, _ = drv.ensure_main_window_silent(pid)
                    if not ok_win:
                        raise GeminiCLIError("no_main_window", "Could not locate Gemini.app main window.")
                    if create_pending:
                        create_pending = False
                        # Every title we know for this chat and the live window title count
                        # here; an empty sidebar (Task mode hides it) falls back to the Chats
                        # menu. Checking only the top-80 sidebar titles duplicated the chat.
                        existing = self._conversation_titles_for_dedupe(drv, pid)
                        wanted = set(self.resolve_chat_titles(requested_title)) | {chat_title}
                        # Sidebar rows truncate long titles with an ellipsis, so a prefix can
                        # prove the chat exists. Remember whether that proof was exact: a
                        # prefix-only hit may be a different chat and must not block creation
                        # once opening it fails to verify the requested title.
                        if force_create:
                            found = False
                            prefix_only_match = False
                        else:
                            exact_found = any(
                                gemini_ax.titles_equal(w, e)
                                for w in wanted
                                for e in existing
                            )
                            found = exact_found or any(
                                self._title_matches(w, e)
                                or self._title_matches(w, e, "sidebar_ellipsis")
                                for w in wanted
                                for e in existing
                            )
                            prefix_only_match = found and not exact_found
                        if not found:
                            if rename_on_create:
                                # create_chat() takes its own UI lock; leave this one first.
                                rename_create_pending = True
                            else:
                                # Submit the real message as the first turn instead of seeding
                                # the chat with its requested title: the seed made Gemini answer
                                # a throwaway prompt and cost ~35s per create.
                                ok_prep, prep_reason = drv.prepare_new_task_conversation(
                                    pid,
                                    workspace_path=ws_path_eff,
                                    workspace_required=workspace_required,
                                )
                                if not ok_prep:
                                    if prep_reason in ("app_hidden", "app_not_full_view"):
                                        raise GeminiCLIError(
                                            prep_reason,
                                            "Gemini 窗口当前隐藏或不是全尺寸，后台模式不会把它唤到前台；"
                                            "请先在菜单栏点一下 Gemini，让窗口出现后重试。",
                                        )
                                    raise GeminiCLIError(
                                        prep_reason, f"Could not create a new chat: {prep_reason}."
                                    )
                                fresh_chat = True
                                just_created = True
                                # No title has been observed for this chat yet; claiming
                                # otherwise would let its requested name skip the task-marker
                                # check in later polls.
                                title_confirmed = False
                                # The requested title is what the user asked for; the alias
                                # may point at a deleted conversation and must not seed the
                                # new chat's title hint or rename target.
                                chat_title = requested_title
                                # Creating can take tens of seconds; the busy budget starts
                                # when the chat exists, not when the command started.
                                deadline = time.monotonic() + max(1.0, float(busy_wait_timeout))
                    if not rename_create_pending:
                        if fresh_chat:
                            # We just created this chat, so it is already the active window; locating it
                            # again by its requested title would miss (Gemini renamed it) and cost a
                            # full sidebar walk plus a search fallback.
                            open_reason = "freshly_created"
                        else:
                            cand_titles = list(dict.fromkeys([chat_title, *self.resolve_chat_titles(requested_title)]))
                            ok_open, opened_title, open_reason = self._open_any_title(
                                drv, pid, cand_titles
                            )
                            if not ok_open:
                                if (
                                    create_if_missing
                                    and prefix_only_match
                                    and open_reason in (
                                        "title_verification_failed",
                                        "conversation_not_found",
                                    )
                                ):
                                    # The dedupe hit was a truncated row of another chat:
                                    # retry this loop as an explicit create.
                                    force_create = True
                                    create_pending = True
                                    continue
                                raise GeminiCLIError(open_reason, f"Could not open chat '{chat_title}': {open_reason}")
                            if opened_title and opened_title != chat_title:
                                self.save_alias_safe(requested_title, opened_title)
                                chat_title = opened_title
                        poll = drv.poll_conversation(pid)
                        active_title = str(poll.get("window_title") or "")
                        # A seeded create (rename flow) sends the requested title as the first
                        # message; Gemini then rewrites the auto title. That rewrite is not a
                        # hijack, and the first bubble still proves the window is ours.
                        seed_matches = fresh_seeded and self._poll_starts_with_seed(
                            poll, requested_title
                        )
                        if (
                            fresh_chat
                            and active_title
                            and active_title not in gemini_ax.NEW_CHAT_TITLES
                            and not self._title_matches(chat_title, active_title, open_reason)
                            and not seed_matches
                        ):
                            # The chat created moments ago is no longer the active window: another
                            # process switched the UI between creation and submit. Re-open ours by
                            # its recorded titles; never send the prompt into a stranger.
                            re_cands = list(
                                dict.fromkeys([chat_title, *self.resolve_chat_titles(requested_title)])
                            )
                            ok_reopen, reopened, reason_reopen = self._open_any_title(drv, pid, re_cands)
                            if not ok_reopen:
                                raise GeminiCLIError(
                                    "fresh_chat_lost",
                                    "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。",
                                )
                            poll = drv.poll_conversation(pid)
                            active_title = str(poll.get("window_title") or "")
                            if (
                                active_title
                                and active_title not in gemini_ax.NEW_CHAT_TITLES
                                and not self._title_matches(chat_title, active_title, reason_reopen)
                            ):
                                raise GeminiCLIError(
                                    "fresh_chat_lost",
                                    "新建的对话在发送前被其它进程切走，已中止发送以避免串聊。",
                                )
                        if fresh_chat:
                            if active_title and active_title not in gemini_ax.NEW_CHAT_TITLES:
                                if active_title != chat_title:
                                    self.save_alias_safe(requested_title, active_title)
                                chat_title = active_title
                                # Seen live on our own window; no need to wait again after
                                # the send to confirm a title exists.
                                title_confirmed = True
                        elif not self._title_matches(chat_title, active_title, open_reason):
                            raise GeminiCLIError(
                                "title_verification_failed",
                                f"Expected '{chat_title}', active window is '{active_title}'.",
                            )
                        elif active_title and active_title != chat_title:
                            # Sidebar hit a truncated prefix; keep using the live title for polling.
                            self.save_alias_safe(requested_title, active_title)
                            chat_title = active_title
                        if poll.get("confirmation_card"):
                            raise GeminiCLIError(
                                "needs_attention",
                                f"Chat '{chat_title}' is waiting on a manual confirmation card ({poll.get('confirmation_card')}).",
                                exit_code=EXIT_NEEDS_ATTENTION,
                            )
                        if poll.get("busy"):
                            # Keep bypassing --fail-if-busy while our own just-created seed
                            # reply is still generating; the deadline still bounds the wait.
                            if (fail_if_busy and not just_created) or time.monotonic() >= deadline:
                                raise GeminiCLIError(
                                    "chat_busy",
                                    f"Chat '{chat_title}' is currently busy generating a response.",
                                    exit_code=EXIT_BUSY,
                                )
                        else:
                            just_created = False
                            if ws_path_eff and not fresh_chat and drv.is_hidden(pid):
                                msg = (
                                    "Gemini 处于隐藏状态，无法附加工作区；"
                                    "请先让 Gemini 窗口出现再重试"
                                )
                                if workspace_required:
                                    raise GeminiCLIError("workspace_attach_failed", msg)
                                print(f"gemini-desktop: warning: {msg}; continuing without it", file=sys.stderr)
                            elif ws_path_eff and not fresh_chat:
                                ok_ws, ws_reason = drv.attach_workspace_folder(
                                    pid, ws_path_eff, allow_default_removal=fresh_chat
                                )
                                if not ok_ws:
                                    msg = f"Workspace '{ws_path_eff}' not attached: {ws_reason}"
                                    if workspace_required:
                                        raise GeminiCLIError("workspace_attach_failed", msg)
                                    print(f"gemini-desktop: warning: {msg}; continuing without it", file=sys.stderr)
                                elif ws_reason == "attached_unverified":
                                    print(
                                        f"gemini-desktop: warning: workspace '{ws_path_eff}' attach "
                                        "could not be verified from the UI; continuing",
                                        file=sys.stderr,
                                    )
                            outbox_path = self.outbox_file(tid)
                            prompt_to_send = (
                                message
                                if raw_mode
                                else build_framed_prompt(
                                    tid,
                                    message,
                                    outbox_path,
                                    reply_mode=reply_mode,
                                    title_hint=chat_title if fresh_chat else "",
                                )
                            )
                            ok_sub, sub_reason = drv.write_prompt_and_submit(pid, prompt_to_send)
                            if not ok_sub:
                                raise GeminiCLIError(sub_reason, f"Failed to submit prompt to '{chat_title}': {sub_reason}")
                            if fresh_chat:
                                # Record the auto-generated title now so later polls can find the chat.
                                named = drv.wait_for_chat_title(pid, timeout_s=3.0)
                                title_confirmed = bool(named) or title_confirmed
                                if named:
                                    self.save_alias_safe(requested_title, named)
                                    chat_title = named
                            break
                if rename_create_pending:
                    rename_create_pending = False
                    created = self.create_chat(
                        requested_title,
                        workspace=ws_path_eff,
                        workspace_required=workspace_required,
                        rename=True,
                        wait_for_reply=wait_for_reply_on_create,
                    )
                    chat_title = created["chat"]
                    title_confirmed = created.get("renameStatus") != "auto_title_pending"
                    # create_chat already sent the seed prompt, so the active window is ours
                    # even if Gemini rewrote the title again before the next poll. Trusting
                    # the live title avoids reopening by a stale name (fresh_chat_lost).
                    fresh_chat = True
                    fresh_seeded = True
                    just_created = True
                    deadline = time.monotonic() + max(1.0, float(busy_wait_timeout))
                    continue
                time.sleep(min(poll_interval, 2.0))

            now_ts = now_iso()
            record: dict[str, Any] = {
                "schemaVersion": 1,
                "taskId": tid,
                "chat": chat_title,
                "requestedChat": requested_title,
                "titleConfirmed": title_confirmed,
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
            # Still inside the task lock taken before submit: another process using the
            # same --task-id cannot have slipped a record in between.
            atomic_write_json(self.task_file(tid), record)
            return record

    def check_task_once(
        self,
        record: dict[str, Any],
        *,
        grace_seconds: float = 4.0,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_lines: int = DEFAULT_MAX_MESSAGE_LINES,
        runtime_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform a single non-blocking poll check for an in-flight task."""
        tid = record["taskId"]
        chat_title = record["chat"]
        requested_chat = str(record.get("requestedChat") or chat_title)
        resolved = self.resolve_chat_titles(requested_chat)
        candidates = list(dict.fromkeys([chat_title, *resolved])) if chat_title != requested_chat else resolved
        reply_mode = record.get("replyMode", "auto")
        raw_mode = bool(record.get("rawMode", False))
        state = runtime_state if runtime_state is not None else {}
        confirmed_titles = (
            [chat_title] if record.get("titleConfirmed", True) else []
        )
        own_titles = list(
            dict.fromkeys(
                [
                    *confirmed_titles,
                    *[
                        t
                        for t in (record.get("observedTitles") or [])
                        if isinstance(t, str) and t
                    ],
                ]
            )
        )
        sent_collapsed = " ".join(str(record.get("sentMessage") or "").split())
        if not raw_mode:
            task_marker = tid
        elif len(sent_collapsed) >= 24:
            task_marker = sent_collapsed[:120]
        else:
            # raw + very short prompt: no marker exists; title matching is the only check.
            task_marker = ""
        now_mono = time.monotonic()

        if record.get("status") == "completed" and record.get("reply") is not None:
            return record

        def _persist(updates: dict[str, Any]) -> dict[str, Any]:
            merged = self.update_task(tid, updates, base_record=record)
            record.update(merged)
            return record

        def _clear_stale_attention() -> None:
            # After the user confirms a card, the record still says needs_attention until a
            # check actually observes the chat again. Clearing it here lets `poll --wait`
            # keep waiting; if the card is still on screen the UI check re-raises it.
            if record.get("status") == "needs_attention":
                _persist(
                    {
                        "status": "in_flight",
                        "confirmationCard": None,
                        "updatedAt": now_iso(),
                    }
                )

        # 1. Primary channel: structured outbox JSON (honored whenever written)
        if not raw_mode:
            outbox_msg = self._try_consume_outbox(tid, max(max_bytes * 2, DEFAULT_MAX_RECEIPT_BYTES))
            if outbox_msg is not None:
                clipped = clip_to_limits(outbox_msg, max_bytes=max_bytes, max_lines=max_lines)
                now_ts = now_iso()
                result = _persist(
                    {
                        "status": "completed",
                        "channel": "outbox_json",
                        "reply": clipped,
                        "completedAt": now_ts,
                        "updatedAt": now_ts,
                        "lastLookupError": None,
                    }
                )
                self._archive_outbox(tid)
                return result

        drv, pid = self.require_ready_gui()

        # 2. Lightweight sidebar check first (only the recent window: a full 700+ row scan
        #    costs 15s, and an in-flight task is always near the top of the sidebar).
        badge: str | None = None
        observed_rows: list[tuple[str, Any]] = []
        seen_titles: list[str] = []
        sidebar_titles: set[str] = set()
        sidebar_ok = False
        current_win_title = ""

        def _title_is_candidate(title: str) -> bool:
            return bool(title) and any(
                self._title_matches(c, title, "sidebar_ellipsis") for c in candidates
            )

        try:
            with self.ui_guard(drv, pid):
                conv_info = drv.list_conversations(pid, include_menubar=False, max_sidebar=40)
            sidebar_ok = True
            current_win_title = str(conv_info.get("currentTitle") or "")
            for c in conv_info.get("conversations", []):
                if not isinstance(c, dict):
                    continue
                t = c.get("title")
                if isinstance(t, str) and t:
                    sidebar_titles.add(t)
                    if len(seen_titles) < 10:
                        seen_titles.append(t)
                    observed_rows.append((t, c.get("badge")))

            # Task mode hides the sidebar entirely, so the only visible listing is the Chats
            # menu (recent titles). Without this fallback every lookup degrades to comparing
            # Gemini's rewritten title against the stale one recorded at dispatch.
            if not sidebar_titles:
                with self.ui_guard(drv, pid):
                    mb_info = drv.list_conversations(pid, include_menubar=True, max_sidebar=0)
                for c in mb_info.get("conversations", []):
                    if not isinstance(c, dict):
                        continue
                    t = c.get("title")
                    if isinstance(t, str) and t and t not in sidebar_titles:
                        sidebar_titles.add(t)
                        if len(seen_titles) < 10 and t not in seen_titles:
                            seen_titles.append(t)
                        observed_rows.append((t, c.get("badge")))
        except Exception:
            badge = None
            observed_rows.clear()

        # A title carrying the taskId survives Gemini's rewrites; try it before any alias.
        tid_titles = self._titles_containing_task_id(sorted(sidebar_titles), tid)
        if tid_titles:
            candidates = list(dict.fromkeys([*tid_titles, *candidates]))
            own_titles = list(dict.fromkeys([*tid_titles, *own_titles]))

        def _title_is_own(title: str) -> bool:
            return bool(title) and any(
                self._title_matches(c, title, "sidebar_ellipsis") for c in own_titles
            )

        # Only badges from rows that are this task's own titles (current title, titles it
        # was observed under, titles carrying its taskId) may drive the task state. Rows
        # matched through an alias of a reused logical name belong to another chat.
        badge_rows = [(t, b) for t, b in observed_rows if _title_is_own(t)]
        if len(badge_rows) == 1:
            row_title, row_badge = badge_rows[0]
            exact_attr = any(
                gemini_ax.titles_equal(c, row_title) for c in own_titles
            )
            truncated_target = any(
                c.endswith(("…", "...")) and gemini_ax.titles_ellipsis_match(c, row_title)
                for c in own_titles
            )
            if exact_attr or truncated_target:
                badge = row_badge
            # Otherwise the only matching own title is a truncated prefix of a longer title;
            # it may still be a different chat, so its badge must not drive this task.

        def _record_lookup_failure(reason: str) -> dict[str, Any]:
            now_ts = now_iso()
            return _persist(
                {
                    "lastLookupError": reason,
                    "lastSeenTitles": seen_titles,
                    "lastLookupAt": now_ts,
                    "lookupFailures": int(record.get("lookupFailures") or 0) + 1,
                    "updatedAt": now_ts,
                }
            )

        def _apply_badge(value: str | None) -> dict[str, Any] | None:
            if value == "needs_attention":
                # Clear the completion clocks as well: after the user answers the card, a stale
                # stability window from before the pause could complete the task immediately.
                return _persist(
                    {
                        "status": "needs_attention",
                        "idleSince": None,
                        "stableSince": None,
                        "stableCount": 0,
                        "lastReplyHash": None,
                        "updatedAt": now_iso(),
                    }
                )
            if value == "in_progress":
                state["idle_since"] = None
                state["stable_since"] = None
                state["stable_count"] = 0
                state["last_poll_len"] = None
                state["last_poll_text"] = None
                state["saw_activity"] = True
                # Clear the persisted clocks as well: a one-shot poll runs in a fresh process,
                # so a stale idleSince/stableSince left on disk would let the next check skip a
                # grace window it never actually waited for.
                if (
                    record.get("status") != "in_flight"
                    or record.get("idleSince")
                    or record.get("stableSince")
                    or record.get("lastReplyHash")
                ):
                    _persist(
                        {
                            "status": "in_flight",
                            "idleSince": None,
                            "stableSince": None,
                            "stableCount": 0,
                            "lastReplyHash": None,
                            "updatedAt": now_iso(),
                        }
                    )
                return record
            return None

        early_badge = _apply_badge(badge)
        if early_badge is not None:
            return early_badge

        # Wait grace period after becoming idle (allows outbox write or streaming settle).
        # Skip the extra grace delay in AX-only mode when the sidebar already reports "ready".
        effective_grace = 0.0 if (reply_mode == "ax" and badge == "ready") else grace_seconds
        # The grace clock must survive across one-shot `poll` invocations: each call is a new
        # process, so an in-memory timer restarts at every check and a plain `poll` never
        # settles. Persist the idle start on the record instead.
        idle_wall = record.get("idleSince")
        needs_attention_now = record.get("status") == "needs_attention"
        if effective_grace > 0 and not idle_wall and not needs_attention_now:
            _persist({"idleSince": now_iso(), "updatedAt": now_iso()})
            return record
        if idle_wall and effective_grace > 0 and not needs_attention_now:
            try:
                since = datetime.fromisoformat(str(idle_wall).replace("Z", "+00:00"))
                elapsed = (datetime.now(timezone.utc) - since).total_seconds()
            except (TypeError, ValueError):
                # A corrupt timestamp parses as elapsed 0 on every poll; rewrite it so the
                # grace window can actually elapse instead of holding the task forever.
                _persist({"idleSince": now_iso(), "updatedAt": now_iso()})
                return record
            if elapsed < 0:
                # A wall-clock jump backwards makes elapsed negative forever; restart the
                # grace window instead of waiting for a timestamp in the future.
                _persist({"idleSince": now_iso(), "updatedAt": now_iso()})
                return record
            if elapsed < effective_grace:
                return record

        # Re-check outbox right before touching UI
        if not raw_mode:
            outbox_msg = self._try_consume_outbox(tid, max(max_bytes * 2, DEFAULT_MAX_RECEIPT_BYTES))
            if outbox_msg is not None:
                clipped = clip_to_limits(outbox_msg, max_bytes=max_bytes, max_lines=max_lines)
                now_ts = now_iso()
                result = _persist(
                    {
                        "status": "completed",
                        "channel": "outbox_json",
                        "reply": clipped,
                        "completedAt": now_ts,
                        "updatedAt": now_ts,
                        "lastLookupError": None,
                    }
                )
                self._archive_outbox(tid)
                return result

        # 3. Fallback / AX capture channel
        ok_win = False
        ok_open = False
        open_reason = "conversation_not_found"
        probe: dict[str, Any] | None = None
        poll: dict[str, Any] = {}
        win_failure = "no_main_window"
        with self.ui_guard(drv, pid):
            try:
                self._refuse_hidden_without_window(drv, pid)
                ok_win, _ = drv.ensure_main_window_silent(pid)
            except GeminiCLIError as exc:
                win_failure = exc.code
                ok_win = False
            if ok_win:
                # For freshly dispatched tasks whose recorded auto-title has already vanished
                # from the top of the sidebar (Gemini rewrote it), probe the newest unpinned
                # row first so we don't burn 15s+ per stale title on full sidebar/search scans.
                tried_recent = False

                probe_markers = [tid]
                sent_collapsed = " ".join(str(record.get("sentMessage") or "").split())
                if len(sent_collapsed) >= 24:
                    probe_markers.append(sent_collapsed[:120])

                def _probe_recent_titles() -> None:
                    nonlocal tried_recent, ok_open, open_reason, probe, candidates
                    tried_recent = True
                    for recent in self._recent_chat_titles(drv, pid, limit=5):
                        if _title_is_candidate(recent):
                            continue
                        ok_try, opened_title, reason_try = self._open_any_title(
                            drv, pid, [recent]
                        )
                        if not ok_try:
                            continue
                        cand_probe = drv.poll_conversation(pid)
                        # Adopt a chat only if its body really carries this task's dispatch
                        # marker (raw mode has no taskId in the bubble, hence the sent text);
                        # otherwise the fallback could silently address a stranger.
                        body = " ".join(str(cand_probe.get("text") or "").split())
                        if any(m in body for m in probe_markers):
                            ok_open = True
                            open_reason = reason_try
                            probe = cand_probe
                            resolved = opened_title or recent
                            self.save_alias_safe(
                                str(record.get("requestedChat") or chat_title), resolved
                            )
                            candidates = [resolved, *candidates]
                            return

                if (
                    sidebar_ok
                    and self._is_fresh_task(record)
                    and not any(_title_is_own(t) for t in sidebar_titles)
                    and not _title_is_own(current_win_title)
                ):
                    # The recorded title vanished (Gemini rewrote it). Concurrent dispatches
                    # can push our chat to row 2+, so probe several recent titles.
                    _probe_recent_titles()
                if not ok_open:
                    ok_open, _, open_reason, verified_probe = self._open_task_chat(
                        drv, pid, candidates, task_marker, own_titles
                    )
                    if ok_open and verified_probe is not None:
                        probe = verified_probe
                if not ok_open and not tried_recent and self._is_fresh_task(record):
                    _probe_recent_titles()
                if ok_open:
                    poll = probe if probe is not None else drv.poll_conversation(pid)

        if not ok_win:
            return _record_lookup_failure(win_failure)
        if not ok_open:
            return _record_lookup_failure(open_reason or "conversation_not_found")

        active_now = str(poll.get("window_title") or "")
        matched = any(self._title_matches(t, active_now, open_reason) for t in candidates)
        body_text = " ".join(str(poll.get("text") or "").split())
        if not matched and not (task_marker and task_marker in body_text):
            # Gemini can rewrite the title again after we opened it; the taskId embedded in
            # the conversation body is the ground truth that this is the right chat.
            return _record_lookup_failure(f"title_mismatch:{active_now or '(empty)'}")
        updates: dict[str, Any] = {}
        if (
            active_now
            and active_now != chat_title
            and active_now not in gemini_ax.NEW_CHAT_TITLES
        ):
            # Gemini renamed the chat after the reply; keep both titles addressable.
            self.save_alias_safe(str(record.get("requestedChat") or chat_title), active_now)
            chat_title = active_now
            updates["chat"] = chat_title
        observed = list(
            dict.fromkeys(
                [
                    t
                    for t in [active_now, *record.get("observedTitles", [])]
                    if t and t not in gemini_ax.NEW_CHAT_TITLES
                ]
            )
        )[:6]
        if observed != list(record.get("observedTitles") or []):
            updates["observedTitles"] = observed
        if updates or record.get("lastLookupError"):
            updates["lastLookupError"] = None
            updates["updatedAt"] = now_iso()
            _persist(updates)

        if poll.get("confirmation_card"):
            return _persist(
                {
                    "status": "needs_attention",
                    "confirmationCard": poll.get("confirmation_card"),
                    "idleSince": None,
                    "stableSince": None,
                    "stableCount": 0,
                    "lastReplyHash": None,
                    "lastLookupError": None,
                    "updatedAt": now_iso(),
                }
            )

        # No card is visible on this check, so any needs_attention left on the record is stale.
        _clear_stale_attention()

        if poll.get("busy"):
            state["idle_since"] = None
            state["stable_since"] = None
            state["stable_count"] = 0
            state["last_poll_len"] = None
            state["last_poll_text"] = None
            state["saw_activity"] = True
            if (
                record.get("status") != "in_flight"
                or record.get("lastLookupError")
                or record.get("idleSince")
                or record.get("stableSince")
                or record.get("lastReplyHash")
            ):
                _persist(
                    {
                        "status": "in_flight",
                        "idleSince": None,
                        "stableSince": None,
                        "stableCount": 0,
                        "lastReplyHash": None,
                        "lastLookupError": None,
                        "updatedAt": now_iso(),
                    }
                )
            return record

        has_sentinel, reply_text = extract_gemini_reply(
            poll_text=str(poll.get("text") or ""),
            task_id=tid,
            baseline_chunks=record.get("baselineChunks"),
            current_chunks=poll.get("chunks"),
            raw_mode=raw_mode,
            sent_message=str(record.get("sentMessage") or ""),
            max_bytes=max_bytes,
            max_lines=max_lines,
        )
        if poll.get("truncated") and not has_sentinel:
            # The AX walk still ran out of node budget even after the larger retry, so the
            # tail of the conversation (the newest reply and its sentinel) may be missing.
            # This must run *before* the empty-reply early return below: in a long chat the
            # truncation itself is what makes reply_text empty, and the old placement meant
            # ax_tree_truncated was never recorded in exactly that case.
            return _persist(
                {
                    "lastLookupError": "ax_tree_truncated",
                    "stableSince": None,
                    "stableCount": 0,
                    "lastReplyHash": None,
                    "updatedAt": now_iso(),
                }
            )

        if not reply_text:
            return record

        base_len = int(record.get("baselineTextLen") or 0)
        cur_total_len = len(str(poll.get("text") or ""))
        start_marker = f"{SENTINEL_START_PREFIX}{tid}{SENTINEL_SUFFIX}"
        has_start_marker = start_marker in str(poll.get("text") or "")
        if not has_sentinel and not has_start_marker and cur_total_len <= base_len + 4:
            # Without our dispatch echo on screen, a shrunken transcript may just be the old
            # conversation. With it, virtualization removed old rows and the new reply is real;
            # the stability window below decides completion.
            if not raw_mode:
                return record
            baseline_texts = {
                str(c).strip() for c in (record.get("baselineChunks") or [])
            }
            if not reply_text.strip() or reply_text.strip() in baseline_texts:
                return record

        # Explicit DONE sentinel with not-busy state is authoritative on both one-shot and --wait.
        if has_sentinel:
            now_ts = now_iso()
            return _persist(
                {
                    "status": "completed",
                    "channel": "ax_sentinel",
                    "reply": reply_text,
                    "completedAt": now_ts,
                    "updatedAt": now_ts,
                    "lastLookupError": None,
                }
            )

        # Non-sentinel fallback. The stability window is persisted on the record (a hash of
        # the reply text plus a wall-clock start) so a sequence of one-shot `poll` processes
        # converges the same way a single `--wait` process does; per-process monotonic time
        # and in-memory text comparisons reset on every call and never completed a task.
        reply_hash = hashlib.sha256(reply_text.encode("utf-8")).hexdigest()
        has_copy = bool(poll.get("has_copy_button"))
        stable_since_iso = str(record.get("stableSince") or "")
        stable_count = int(record.get("stableCount") or 0)
        same_text = bool(record.get("lastReplyHash")) and record.get("lastReplyHash") == reply_hash
        if same_text and stable_since_iso:
            stable_count += 1
            try:
                since = datetime.fromisoformat(stable_since_iso.replace("Z", "+00:00"))
                elapsed_stable = (datetime.now(timezone.utc) - since).total_seconds()
            except (TypeError, ValueError):
                stable_count = 1
                elapsed_stable = 0.0
                # Same repair as idleSince: without rewriting the corrupt value the task
                # would restart the window at 0 forever and never complete.
                _persist({"stableSince": now_iso(), "updatedAt": now_iso()})
            if elapsed_stable < 0:
                stable_count = 1
                elapsed_stable = 0.0
                _persist({"stableSince": now_iso(), "updatedAt": now_iso()})
            if raw_mode:
                min_count = 2 if has_copy else 3
                min_sec = RAW_STABLE_SEC_WITH_COPY if has_copy else RAW_STABLE_SEC_NO_COPY
            else:
                min_count = 3 if has_copy else 4
                min_sec = NO_SENTINEL_STABLE_SEC_WITH_COPY if has_copy else NO_SENTINEL_STABLE_SEC_NO_COPY
            if stable_count >= min_count and elapsed_stable >= min_sec:
                now_ts = now_iso()
                return _persist(
                    {
                        "status": "completed",
                        "channel": "ax_stable",
                        "reply": reply_text,
                        "completedAt": now_ts,
                        "updatedAt": now_ts,
                        "lastLookupError": None,
                    }
                )
            _persist({"stableCount": stable_count, "updatedAt": now_iso()})
        else:
            _persist(
                {
                    "stableSince": now_iso(),
                    "stableCount": 1,
                    "lastReplyHash": reply_hash,
                    "updatedAt": now_iso(),
                }
            )

        return record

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
        runtime_state: dict[str, Any] = {}
        attention_warned = False

        def _build_completed_result(rec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            duration_ms = round((time.monotonic() - started) * 1000.0, 1)
            result: dict[str, Any] = {
                "ok": True,
                "taskId": task_id,
                "chat": rec["chat"],
                "status": "completed",
                "channel": rec.get("channel"),
                "durationMs": duration_ms,
                "reply": rec.get("reply") or "",
            }
            if out_path:
                raw_out = Path(out_path).expanduser()
                # Check the parent before resolve(): resolving first turns a symlinked
                # directory into its target, which silently defeats the no-symlink policy.
                no_symlink(raw_out.parent)
                out_p = raw_out.parent.resolve() / raw_out.name
                atomic_write_bytes(out_p, (result["reply"] + "\n").encode("utf-8"), mode=0o644)
                result["outFile"] = str(out_p)
            if on_done_cmd:
                result["onDone"] = self._run_on_done(on_done_cmd, result)
                if result["onDone"]["exitCode"] != 0:
                    print(
                        f"gemini-desktop: warning: --on-done exited {result['onDone']['exitCode']}",
                        file=sys.stderr,
                    )
            return EXIT_OK, result

        while True:
            # Another process may have consumed the outbox and completed the task since our
            # last iteration; stale in-memory state would keep waiting until the deadline.
            try:
                fresh_record = self.load_task(task_id)
            except GeminiCLIError:
                fresh_record = None
            if fresh_record is not None:
                record = fresh_record
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _build_completed_result(record)
            record = self.check_task_once(
                record,
                grace_seconds=grace_seconds,
                max_bytes=max_bytes,
                max_lines=max_lines,
                runtime_state=runtime_state,
            )
            status = record.get("status")
            if status == "completed":
                return _build_completed_result(record)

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
                        file=sys.stderr,
                        flush=True,
                    )

            if time.monotonic() >= deadline:
                merged = self.update_task(
                    task_id,
                    {"status": "timeout", "updatedAt": now_iso()},
                    base_record=record,
                )
                record.update(merged)
                if record.get("status") == "completed" and record.get("reply") is not None:
                    return _build_completed_result(record)
                err_suffix = (
                    f" (lastLookupError={record['lastLookupError']})"
                    if record.get("lastLookupError")
                    else ""
                )
                timeout_res: dict[str, Any] = {
                    "ok": False,
                    "taskId": task_id,
                    "chat": record["chat"],
                    "status": "timeout",
                    "message": f"Timed out after {timeout}s waiting for task {task_id}{err_suffix}. "
                    f"Resume checking with: gemini-desktop poll {task_id} --wait",
                }
                if record.get("lastLookupError"):
                    timeout_res["lastLookupError"] = record.get("lastLookupError")
                    timeout_res["lastSeenTitles"] = record.get("lastSeenTitles") or []
                return EXIT_TIMEOUT, timeout_res

            time.sleep(max(0.2, float(poll_interval)))


_NS_OBJC: dict[str, Any] = {}


def _ns_frontmost_pid() -> int | None:
    """Frontmost PID via NSWorkspace in-process.

    lsappinfo subprocesses were measured lying under load (296 of 866 samples reported a
    wrong app), which made focus_guard both miss real steals and fight false ones.
    """
    if sys.platform != "darwin":
        return None
    try:
        if not _NS_OBJC:
            ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
            objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "libobjc.dylib")
            objc.objc_getClass.restype = ctypes.c_void_p
            objc.objc_getClass.argtypes = [ctypes.c_char_p]
            objc.sel_registerName.restype = ctypes.c_void_p
            objc.sel_registerName.argtypes = [ctypes.c_char_p]
            _NS_OBJC["send_ptr"] = ctypes.CFUNCTYPE(
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
            )(("objc_msgSend", objc))
            _NS_OBJC["send_int"] = ctypes.CFUNCTYPE(
                ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
            )(("objc_msgSend", objc))
            _NS_OBJC["ws"] = _NS_OBJC["send_ptr"](
                objc.objc_getClass(b"NSWorkspace"), objc.sel_registerName(b"sharedWorkspace")
            )
            _NS_OBJC["sel_front"] = objc.sel_registerName(b"frontmostApplication")
            _NS_OBJC["sel_pid"] = objc.sel_registerName(b"processIdentifier")
        app = _NS_OBJC["send_ptr"](_NS_OBJC["ws"], _NS_OBJC["sel_front"])
        if not app:
            return None
        return int(_NS_OBJC["send_int"](app, _NS_OBJC["sel_pid"]))
    except Exception:
        return None


def _frontmost_app_pid() -> int | None:
    """Return the PID of the frontmost application (None when unavailable)."""
    if sys.platform != "darwin":
        return None
    pid = _ns_frontmost_pid()
    if pid is not None:
        return pid
    try:
        asn = subprocess.run(
            ["/usr/bin/lsappinfo", "front"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if not asn:
            return None
        info = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "pid", asn],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        m = re.search(r'"pid"\s*=\s*(\d+)', info)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _activate_app(pid: int) -> None:
    """Restore the previous front app through the same retrying activation as window restore."""
    try:
        gemini_ax.activate_pid(pid)
    except Exception:
        pass


@contextmanager
def focus_guard(drv: Any, pid: int) -> Iterator[None]:
    """Best-effort backstop against leaving Gemini.app in the foreground.

    Normal UI work goes through Accessibility and does not activate the app. The few
    operations that can raise Gemini (restoring a closed window, explicit --rename) are
    followed by a re-activation of the previous front app and a re-hide if Gemini was
    hidden. macOS 14+ cooperative activation may delay or ignore that programmatic switch,
    so immediate focus return is best-effort, not a hard guarantee.
    """
    try:
        was_hidden = bool(drv.is_hidden(pid))
    except Exception:
        was_hidden = False
    front_before = _frontmost_app_pid()
    try:
        yield
    finally:
        try:
            if was_hidden:
                drv.set_hidden(pid, True)
            if front_before and front_before != pid and _frontmost_app_pid() == pid:
                _activate_app(front_before)
        except Exception:
            pass


def read_gemini_app_info() -> dict[str, Any]:
    for app_path in (Path("/Applications/Gemini.app"), Path.home() / "Applications/Gemini.app"):
        info_plist = app_path / "Contents/Info.plist"
        if info_plist.exists():
            version = None
            try:
                version = plistlib.loads(info_plist.read_bytes()).get("CFBundleShortVersionString")
            except Exception:
                pass
            return {"installed": True, "path": str(app_path), "version": version}
    return {"installed": False, "path": None, "version": None}


def cmd_doctor(client: GeminiDesktopClient, as_json: bool) -> int:
    client.setup()
    probes = client.probes()
    app_info = read_gemini_app_info()
    tcc_py = resolve_tcc_python()
    win_title = None
    if probes.get("axTrusted") and probes.get("geminiPid"):
        try:
            win_title = client.ax().get_window_title(int(probes["geminiPid"]))
        except Exception:
            win_title = None

    ready = bool(
        app_info["installed"]
        and probes.get("geminiRunning")
        and probes.get("axTrusted")
        and not probes.get("screenLocked")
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
        print(json.dumps(report, ensure_ascii=False, indent=2))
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


def cmd_chats(
    client: GeminiDesktopClient,
    as_json: bool,
    include_all: bool = False,
    limit: int = 100,
) -> int:
    # A 700-row sidebar takes ~15s to walk; the default listing stops at 100 recent chats.
    info = client.list_chats(include_menubar=include_all, max_sidebar=None if include_all else max(1, limit))
    if as_json:
        print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    else:
        active = info.get("currentTitle") or info.get("window_title")
        print(f"Active window: {active!r}")
        for idx, c in enumerate(info.get("conversations", []), 1):
            flags: list[str] = []
            if c.get("pinned"):
                flags.append("pinned")
            if c.get("badge"):
                flags.append(str(c["badge"]))
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            print(f"{idx:2d}. {c.get('title')}{suffix}")
    return EXIT_OK


def cmd_folders(client: GeminiDesktopClient, as_json: bool) -> int:
    folders = client.list_folders()
    if as_json:
        print(json.dumps({"ok": True, "folders": folders}, ensure_ascii=False, indent=2))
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
            # Clearing the persisted default is a config operation. A locked screen or a
            # missing window must not turn a successful write into exit 2.
            res["modelError"] = exc.code
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print("Default model cleared.")
        return EXIT_OK

    if args.name:
        res = client.set_model(args.name, direction=args.direction)
        if args.set_default:
            client.update_config({"defaultModel": res["model"]})
            res["defaultModel"] = res["model"]
        else:
            res["defaultModel"] = client.config().get("defaultModel")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if res.get("changed"):
                print(f"{res['from']} -> {res['model']}")
            else:
                print(res["model"])
        return EXIT_OK

    res = {"ok": True, "model": client.current_model(), "defaultModel": client.config().get("defaultModel")}
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"Current model : {res['model']}")
        print(f"Default model : {res['defaultModel'] or '(none)'}")
    return EXIT_OK


def cmd_new(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    workspace, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
    res = client.create_chat(
        args.title,
        workspace=workspace,
        workspace_required=ws_explicit,
        init_prompt=args.init_prompt,
        wait_sec=args.wait_sec,
        rename=args.rename,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["chat"])
    return EXIT_OK


def cmd_open(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    res = client.open_chat(args.chat)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"Opened: {res['chat']} ({res['method']})")
    return EXIT_OK


def cmd_read(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    res = client.read_chat(args.chat)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("text") or "")
    return EXIT_OK


def _read_message_arg(args: argparse.Namespace) -> str:
    msg_arg = args.message
    use_stdin = bool(args.stdin)
    if msg_arg == "-":
        msg_arg = None
        use_stdin = True
    sources = sum(bool(x) for x in (msg_arg is not None, args.file is not None, use_stdin))
    if sources != 1:
        raise GeminiCLIError("invalid_message_source", "Specify exactly one of --message, --file, or --stdin.")
    if msg_arg is not None:
        return msg_arg
    limit = max(1, int(getattr(args, "max_bytes", DEFAULT_MAX_MESSAGE_BYTES))) + 1
    if args.file is not None:
        # Bound the read: dispatch_task's limit check would otherwise run only after a
        # multi-gigabyte file (or a FIFO) had already been pulled into memory. The bound
        # follows --max-bytes instead of a fixed default.
        try:
            raw = read_regular_bytes(Path(args.file).expanduser(), limit)
        except OSError as exc:
            raise GeminiCLIError("invalid_file", f"Could not read --file: {exc}") from exc
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GeminiCLIError("invalid_message", f"--file is not valid UTF-8: {exc}") from exc
    raw = sys.stdin.buffer.read(limit)
    if len(raw) > limit - 1:
        raise GeminiCLIError("message_limit_exceeded", f"stdin exceeds the {limit - 1}B limit.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GeminiCLIError("invalid_message", f"stdin is not valid UTF-8: {exc}") from exc


def cmd_ask(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    message = _read_message_arg(args)
    workspace, ws_explicit = client.resolve_workspace(args.workspace, args.no_workspace)
    record = client.dispatch_task(
        args.chat,
        message,
        task_id=args.task_id,
        reply_mode=args.reply_mode,
        raw_mode=args.raw,
        create_if_missing=args.create,
        workspace=workspace,
        workspace_required=ws_explicit,
        rename_on_create=args.rename,
        wait_for_reply_on_create=bool(args.wait),
        fail_if_busy=args.fail_if_busy,
        busy_wait_timeout=min(float(args.timeout), 60.0),
        poll_interval=args.poll_interval,
        max_message_bytes=args.max_bytes,
        max_message_lines=args.max_lines,
    )
    if not args.wait:
        out = {
            "ok": True,
            "taskId": record["taskId"],
            "chat": record["chat"],
            "status": "in_flight",
            "outboxPath": record["outboxPath"],
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(record["taskId"])
        return EXIT_OK

    code, res = client.wait_for_task(
        record["taskId"],
        timeout=args.timeout,
        poll_interval=args.poll_interval,
        grace_seconds=args.grace,
        wait_attention=args.wait_attention,
        out_path=args.out,
        on_done_cmd=args.on_done,
        max_bytes=args.max_bytes,
        max_lines=args.max_lines,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif code == EXIT_OK:
        print(res.get("reply") or "")
    else:
        print(res.get("message") or res.get("status"), file=sys.stderr)
    return code


def cmd_poll(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    client.setup()
    if args.wait:
        code, res = client.wait_for_task(
            args.task_id,
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            grace_seconds=args.grace,
            wait_attention=args.wait_attention,
            out_path=args.out,
            on_done_cmd=args.on_done,
            max_bytes=args.max_bytes,
            max_lines=args.max_lines,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif code == EXIT_OK:
            print(res.get("reply") or "")
        else:
            print(res.get("message") or res.get("status"), file=sys.stderr)
        return code

    rec = client.load_task(args.task_id)
    rec = client.check_task_once(
        rec,
        grace_seconds=0.0,
        max_bytes=args.max_bytes,
        max_lines=args.max_lines,
    )
    status = rec.get("status")
    res = {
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
    if status == "completed" and args.out:
        raw_out = Path(args.out).expanduser()
        # Same rule as the --wait path: check the parent before resolve(), or a symlinked
        # directory is resolved away and the no-symlink policy never sees it.
        no_symlink(raw_out.parent)
        out_p = raw_out.parent.resolve() / raw_out.name
        atomic_write_bytes(out_p, ((rec.get("reply") or "") + "\n").encode("utf-8"), mode=0o644)
        res["outFile"] = str(out_p)
    if status == "completed" and args.on_done:
        res["onDone"] = client._run_on_done(args.on_done, res)
        if res["onDone"]["exitCode"] != 0:
            print(
                f"gemini-desktop: warning: --on-done exited {res['onDone']['exitCode']}",
                file=sys.stderr,
            )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif status == "completed":
        print(rec.get("reply") or "")
    else:
        print(f"{rec['taskId']}: {status}", file=sys.stderr)
    if status == "completed":
        return EXIT_OK
    if status == "needs_attention":
        return EXIT_NEEDS_ATTENTION
    return EXIT_TIMEOUT


def _parse_duration(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])\s*", text or "")
    if not m:
        raise GeminiCLIError("invalid_duration", f"Invalid duration: {text!r} (use e.g. 30m, 2h, 1d)")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_tasks(client: GeminiDesktopClient, args: argparse.Namespace) -> int:
    if args.reconcile:
        older_than_s = _parse_duration(args.older_than)
        entries = client.reconcile_tasks(older_than_s, apply=bool(args.apply))
        res = {
            "ok": True,
            "dryRun": not args.apply,
            "olderThan": args.older_than,
            "wouldAbandon": sum(1 for e in entries if e["action"] == "abandon"),
            "skipped": sum(1 for e in entries if e["action"] == "skip"),
            "tasks": entries,
        }
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for e in entries:
                flag = "ABANDONED" if args.apply and e["action"] == "abandon" else e["action"].upper()
                print(
                    f"{e['taskId']}  [{flag}:{e['reason']}]  age={e['ageSeconds']}s  chat={e.get('chat')!r}"
                )
            if not entries:
                print("(nothing to reconcile)")
            elif not args.apply:
                print("dry-run: re-run with --apply to mark these records abandoned")
        return EXIT_OK
    items = client.list_tasks(limit=args.limit, status=args.status)
    if args.json:
        print(json.dumps({"ok": True, "tasks": items}, ensure_ascii=False, indent=2))
    else:
        if not items:
            print("(no tasks recorded)")
        for it in items:
            print(f"{it.get('taskId')}  [{it.get('status')}]  chat={it.get('chat')!r}  channel={it.get('channel')}")
    return EXIT_OK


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

    p_doc = sub.add_parser("doctor", help="Check Accessibility permission, lock state, and Gemini.app readiness")
    p_doc.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_chats = sub.add_parser("chats", help="List conversations in Gemini.app sidebar")
    p_chats.add_argument("--all", action="store_true", help="Scan full history (default listing stops at 100 recent chats; --all also reads menu bar history and is slower on large accounts)")
    p_chats.add_argument("--limit", type=int, default=100, help="Maximum recent chats to read when --all is not set (default: 100)")
    p_chats.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_folders = sub.add_parser("folders", help="List bookmarked folders visible in Gemini.app")
    p_folders.add_argument("--json", action="store_true", help="Output machine-readable JSON")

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
    p_new.add_argument(
        "--rename",
        action="store_true",
        help="After creation, ask Gemini to rename the chat to --title (opens its inline editor and briefly activates the app; Gemini may rewrite the title again)",
    )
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
    p_ask.add_argument(
        "--rename",
        action="store_true",
        help="With --create, ask Gemini to rename the new chat to --chat (opens its inline editor and briefly activates the app; Gemini may rewrite the title again)",
    )
    p_ask.add_argument("--raw", action="store_true", help="Send raw message without sentinel/outbox framing")
    p_ask.add_argument("--reply-mode", choices=("ax", "auto", "outbox"), default="ax", help="Reply collection channel (default: ax; 'auto'/'outbox' require outbox dir connected in Gemini.app)")
    p_ask.add_argument("--wait", dest="wait", action="store_true", default=True, help="Wait synchronously for the reply (default)")
    p_ask.add_argument("--no-wait", "--async", dest="wait", action="store_false", help="Submit and return taskId immediately")
    p_ask.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds (default: 600)")
    p_ask.add_argument("--poll-interval", type=float, default=1.5, help="Polling interval in seconds (default: 1.5)")
    p_ask.add_argument("--grace", type=float, default=2.0, help="Grace window in seconds after idle before AX capture (default: 2.0)")
    p_ask.add_argument("--wait-attention", action="store_true", help="Keep waiting if Gemini shows a manual confirmation card")
    p_ask.add_argument("--fail-if-busy", action="store_true", help="Fail immediately with exit code 4 if target chat is busy")
    p_ask.add_argument("--task-id", help="Optional custom task ID")
    p_ask.add_argument("--out", help="Write final reply text atomically to this file")
    p_ask.add_argument("--on-done", help="Optional shell command to run upon completion (reply fed via stdin)")
    p_ask.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES, help="Max UTF-8 bytes for message/reply")
    p_ask.add_argument("--max-lines", type=int, default=DEFAULT_MAX_MESSAGE_LINES, help="Max lines for message/reply")
    p_ask.add_argument("--json", action="store_true", help="Output structured JSON")

    p_poll = sub.add_parser("poll", help="Check or wait for an async task submitted via 'ask --no-wait'")
    p_poll.add_argument("task_id", help="Task ID returned by 'ask --no-wait'")
    p_poll.add_argument("--wait", action="store_true", help="Block until task completes or times out")
    p_poll.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds (default: 600)")
    p_poll.add_argument("--poll-interval", type=float, default=1.5, help="Polling interval in seconds (default: 1.5)")
    p_poll.add_argument("--grace", type=float, default=2.0, help="Grace window after idle; only applies with --wait (default: 2.0)")
    p_poll.add_argument("--wait-attention", action="store_true", help="Keep waiting on manual confirmation cards")
    p_poll.add_argument("--out", help="Write final reply text atomically to this file")
    p_poll.add_argument("--on-done", help="Optional shell command to run upon completion (reply fed via stdin)")
    p_poll.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES, help="Max UTF-8 bytes for reply")
    p_poll.add_argument("--max-lines", type=int, default=DEFAULT_MAX_MESSAGE_LINES, help="Max lines for reply")
    p_poll.add_argument("--json", action="store_true", help="Output structured JSON")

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
    parser = build_parser()
    args = parser.parse_args(argv)
    client = GeminiDesktopClient(state_dir=args.state_dir, ax_driver=ax_driver)
    as_json = bool(getattr(args, "json", False))
    try:
        if args.cmd == "doctor":
            return cmd_doctor(client, as_json)
        if args.cmd == "chats":
            return cmd_chats(client, as_json, include_all=bool(args.all), limit=args.limit)
        if args.cmd == "folders":
            return cmd_folders(client, as_json)
        if args.cmd == "model":
            return cmd_model(client, args)
        if args.cmd == "new":
            return cmd_new(client, args)
        if args.cmd == "open":
            return cmd_open(client, args)
        if args.cmd == "read":
            return cmd_read(client, args)
        if args.cmd == "ask":
            return cmd_ask(client, args)
        if args.cmd == "poll":
            return cmd_poll(client, args)
        if args.cmd == "tasks":
            return cmd_tasks(client, args)
        raise GeminiCLIError("unknown_command", f"Unknown command: {args.cmd}")
    except GeminiCLIError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False, indent=2))
        else:
            print(f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": "os_error", "message": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"Error [os_error]: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        if as_json:
            print(json.dumps({"ok": False, "error": "interrupted", "message": "Interrupted by user"}, ensure_ascii=False))
        else:
            print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
