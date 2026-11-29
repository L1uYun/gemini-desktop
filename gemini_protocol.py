#!/usr/bin/env python3
"""Pure-text protocol, title matching, and reply extraction for gemini-desktop.

Platform-independent and side-effect-free (Python 3.9+ standard library only).
Shared by gemini_ax.py (macOS Accessibility driver) and gemini_desktop.py (CLI/state machine).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any


NEW_CHAT_TITLES = frozenset({"新对话", "New chat", "New Chat", ""})
SENTINEL_PREFIXES = ("[[GEMINI_CLI_", "[[T3_BRIDGE_")
SENTINEL_START_PREFIX = "[[GEMINI_CLI_START:"
SENTINEL_DONE_PREFIX = "[[GEMINI_CLI_DONE:"
SENTINEL_SUFFIX = "]]"

DEFAULT_MAX_MESSAGE_BYTES = 131072
DEFAULT_MAX_MESSAGE_LINES = 2000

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

# Only a marker carrying a real task id (YYYYMMDD-HHMMSS-*) marks a turn boundary.
# Replies often quote the sentinel syntax with placeholders such as "[[..._DONE:{tid}]]"
# while explaining or testing it; treating those as later turns truncates the whole reply.
_ANY_DONE_RE = re.compile(r"\[\[(?:GEMINI_CLI|T3_BRIDGE)_DONE:(\d{8}-\d{6}-[^\]]+)\]\]")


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


@dataclass(frozen=True)
class TitleHit:
    element: Any
    title: str
    kind: str  # "exact" | "stem_exact" | "ellipsis"


@dataclass(frozen=True)
class TitleMatch:
    exact: tuple[TitleHit, ...]
    ellipsis: tuple[TitleHit, ...]
    ambiguous: bool
    stem_exact: tuple[TitleHit, ...] = ()

    @property
    def unique_hit(self) -> TitleHit | None:
        if self.ambiguous:
            return None
        if len(self.exact) == 1:
            return self.exact[0]
        if not self.exact:
            secondary = (*self.stem_exact, *self.ellipsis)
            if len(secondary) == 1:
                return secondary[0]
        return None

    @property
    def has_any(self) -> bool:
        return bool(self.exact or self.stem_exact or self.ellipsis)


@dataclass(frozen=True)
class AddressingPolicy:
    name: str
    fast_rows: int | None = None
    deep: bool = False
    allow_stem_exact: bool = False
    press_timeout_s: float = 0.8


def ellipsis_stem(*candidates: str, min_len: int = 10) -> str:
    """Return the first candidate's normalized stem without trailing ellipsis if >= min_len."""
    for cand in candidates:
        normalized = normalize_title_text(cand)
        if normalized.endswith(("…", "...")):
            stem = normalized.rstrip("….").strip()
            if len(stem) >= min_len:
                return stem
    return ""


def titles_match(expected: str, actual: str, *, mode: str = "any") -> bool:
    """Compare conversation titles under exact, prefix, ellipsis, or any (default) mode."""
    if not actual or not expected:
        return False
    if mode == "any" and actual == expected:
        return True
    norm_exp = normalize_title_text(expected)
    norm_act = normalize_title_text(actual)
    if not norm_exp or not norm_act:
        return False
    if mode == "exact":
        return norm_exp == norm_act
    if mode == "prefix":
        return norm_act.startswith(norm_exp)
    if mode == "any":
        if norm_act == norm_exp:
            return True
        if "\n" in actual or "\r" in actual or "\n" in expected or "\r" in expected:
            if re.sub(r"\s+", "", norm_act) == re.sub(r"\s+", "", norm_exp):
                return True
    for src, other in ((norm_exp, norm_act), (norm_act, norm_exp)):
        stem = ellipsis_stem(src)
        if stem and other.startswith(stem):
            return True
    return False


def classify_title_hits(
    items: list[tuple[Any, str]], target: str, *, allow_stem_exact: bool = False
) -> TitleMatch:
    """Split (element, title) rows into exact / stem_exact / ellipsis hits and flag ambiguity."""
    exact: list[TitleHit] = []
    stem_exact: list[TitleHit] = []
    ellipsis: list[TitleHit] = []
    for el, title in items:
        if titles_match(target, title, mode="exact"):
            exact.append(TitleHit(el, title, "exact"))
        elif allow_stem_exact and title.endswith(("…", "...")):
            stem_only = title.rstrip("….").strip()
            if stem_only and titles_match(target, stem_only, mode="exact"):
                stem_exact.append(TitleHit(el, title, "stem_exact"))
            elif titles_match(target, title, mode="ellipsis"):
                ellipsis.append(TitleHit(el, title, "ellipsis"))
        elif titles_match(target, title, mode="ellipsis"):
            ellipsis.append(TitleHit(el, title, "ellipsis"))
    if target.endswith(("…", "...")):
        ambiguous = len({h.element for h in (*exact, *stem_exact, *ellipsis)}) > 1
    else:
        ambiguous = len(exact) > 1 or (not exact and len(stem_exact) + len(ellipsis) > 1)
    return TitleMatch(tuple(exact), tuple(ellipsis), ambiguous, tuple(stem_exact))


def parse_sidebar_row_label(raw: str) -> dict[str, Any]:
    """Parse Gemini sidebar row accessibility label (zh_CN + en) into structured fields."""
    text = (raw or "").strip()
    pinned = False
    badge = None

    def _strip_suffix(s: str, suffixes: tuple[str, ...]) -> tuple[str, bool]:
        for suf in suffixes:
            if s.endswith(suf):
                return s[: -len(suf)].rstrip(), True
        return s, False

    text, pinned = _strip_suffix(text, ("，已固定", ", Pinned"))
    title = text
    for rx in (_QUOTED_BADGE_ZH_RE, _QUOTED_BADGE_EN_RE, _PLAIN_BADGE_RE):
        m = rx.match(text)
        if m:
            title, badge = m.group(1).strip(), _BADGE_MAP[m.group(2)]
            break
    if not pinned:
        title, pinned = _strip_suffix(title, ("，已固定", ", Pinned"))
    title, _ = _strip_suffix(title, (", On this Mac", "，在此 Mac 上"))
    return {"raw": raw, "title": title, "pinned": pinned, "badge": badge}


def strip_search_time_suffix(raw: str) -> str:
    """Extract the clean title from a search-overlay row label (stripping badge/time suffix)."""
    return _SEARCH_TIME_SUFFIX_RE.sub("", parse_sidebar_row_label(raw)["title"]).strip()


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


def _find_baseline_cut(chunks: list[str], base: list[str]) -> int:
    """Locate the end of the baseline block/prefix/anchor inside chunks."""
    if len(chunks) >= len(base):
        base_len = len(base)
        for i in range(len(chunks) - base_len + 1):
            if chunks[i : i + base_len] == base:
                return i + base_len
    max_k = min(len(base), len(chunks))
    for k in range(max_k, 0, -1):
        if chunks[:k] == base[-k:]:
            return k
    for anchor in reversed(base[-8:]):
        if len(anchor) < 6:
            continue
        for idx in range(len(chunks) - 1, -1, -1):
            if chunks[idx] == anchor:
                return idx + 1
    return 0


def _cut_after_raw_prompt(chunks: list[str], cut_idx: int, sent_text: str) -> list[str]:
    """Advance past an echoed raw-mode user prompt bubble and strip a leading duplicate."""
    if not sent_text:
        return chunks[cut_idx:]
    sent_lines = [ln.strip() for ln in sent_text.splitlines() if ln.strip()]
    found = False
    for idx in range(cut_idx, len(chunks)):
        if chunks[idx].strip() == sent_text:
            cut_idx = idx + 1
            found = True
            break
    if not found and len(sent_lines) >= 2:
        span = len(sent_lines)
        for idx in range(cut_idx, len(chunks) - span + 1):
            if [c.strip() for c in chunks[idx : idx + span]] == sent_lines:
                cut_idx = idx + span
                break
    tail = chunks[cut_idx:]
    if tail and tail[0].strip() == sent_text:
        return tail[1:]
    if sent_lines and len(tail) >= len(sent_lines):
        if [c.strip() for c in tail[: len(sent_lines)]] == sent_lines:
            return tail[len(sent_lines) :]
    return tail


def _find_turn_cut_idx(
    chunks: list[str], base: list[str], *, start_marker: str, done_marker: str, raw_mode: bool
) -> int:
    last_start_idx = -1
    if not raw_mode:
        start_idxs = [i for i, ch in enumerate(chunks) if start_marker in ch]
        echo_idxs = [i for i in start_idxs if "--- TASK ---" in chunks[i]]
        last_start_idx = echo_idxs[0] if echo_idxs else (start_idxs[0] if start_idxs else -1)
    cut_idx = (last_start_idx + 1) if last_start_idx != -1 else 0
    if not raw_mode:
        limit = last_start_idx if last_start_idx != -1 else len(chunks)
        for idx in range(limit):
            if any(m.group(0) != done_marker for m in _ANY_DONE_RE.finditer(chunks[idx])):
                cut_idx = max(cut_idx, idx + 1)
    if base and last_start_idx == -1:
        cut_idx = max(cut_idx, _find_baseline_cut(chunks, base))
    return cut_idx


def _extract_raw_reply_from_chunks(
    current_chunks: list[str],
    baseline_chunks: list[str] | None,
    *,
    start_marker: str,
    done_marker: str,
    raw_mode: bool,
    sent_text: str,
) -> str:
    chunks = [c for c in current_chunks if c and c.strip()]
    base = [c for c in (baseline_chunks or []) if c and c.strip()]
    cut_idx = _find_turn_cut_idx(
        chunks, base, start_marker=start_marker, done_marker=done_marker, raw_mode=raw_mode
    )
    tail = _cut_after_raw_prompt(chunks, cut_idx, sent_text) if raw_mode else chunks[cut_idx:]
    return "\n".join(tail)


def _clean_reply_lines(
    raw_reply: str,
    *,
    start_marker: str,
    done_marker: str,
    raw_mode: bool,
) -> str:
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
        if s in _UI_NOISE_EXACT or s in CHROME_TEXTS:
            if stop_after_line:
                # The sentinel line itself is UI noise (e.g. prefixed by "Copy"); the reply
                # still ends here, so a stray tail after it must not leak in.
                break
            continue
        cleaned_lines.append(line)
        if stop_after_line:
            break
    return "\n".join(cleaned_lines).strip()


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

    # write_prompt_and_submit normalizes CRLF to LF before injecting, so the echoed
    # bubble is LF; compare against the same form or the prompt is never stripped.
    sent_text = sent_message.replace("\r\n", "\n").replace("\r", "\n").strip() if sent_message else ""

    if current_chunks is not None:
        raw_reply = _extract_raw_reply_from_chunks(
            current_chunks,
            baseline_chunks,
            start_marker=start_marker,
            done_marker=done_marker,
            raw_mode=raw_mode,
            sent_text=sent_text,
        )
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
        if raw_mode and sent_text:
            if raw_reply.strip().startswith(sent_text):
                raw_reply = raw_reply.strip()[len(sent_text) :].lstrip()

    has_sentinel = (not raw_mode) and (done_marker in raw_reply)
    cleaned = _clean_reply_lines(
        raw_reply,
        start_marker=start_marker,
        done_marker=done_marker,
        raw_mode=raw_mode,
    )
    if not cleaned:
        return has_sentinel, ""
    return has_sentinel, clip_to_limits(cleaned, max_bytes=max_bytes, max_lines=max_lines)
