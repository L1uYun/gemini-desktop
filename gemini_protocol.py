#!/usr/bin/env python3
"""Pure-text protocol, title matching, and reply extraction for gemini-desktop."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, NamedTuple
NEW_CHAT_TITLES = frozenset({"新对话", "New chat", "New Chat", ""})
SENTINEL_PREFIXES = ("[[GEMINI_CLI_", "[[T3_BRIDGE_")
SENTINEL_START_PREFIX, SENTINEL_DONE_PREFIX, SENTINEL_SUFFIX = "[[GEMINI_CLI_START:", "[[GEMINI_CLI_DONE:", "]]"
DEFAULT_MAX_MESSAGE_BYTES, DEFAULT_MAX_MESSAGE_LINES = 131072, 2000
SIDEBAR_STATIC_LABELS = frozenset({"库", "图片", "已排定", "学生", "更多", "笔记本", "项目", "排程", "技能", "Library", "Images", "Scheduled", "Students", "More", "Notebooks", "Projects", "Schedules", "Skills",})
CHROME_TEXTS = frozenset({"Gemini 是 AI，可能会出错。", "Gemini is AI and can make mistakes.", "问问 Gemini", "分配任务", "描述任务", "Ask Gemini", "Assign a task", "Describe a task", "Message Gemini", "附加", "共享屏幕", "使用麦克风", "Speak to Window", "对话", "任务", "Chat", "Task", "Folders", "文件夹", "拷贝", "Copy", "Copy response", "提交", "Submit", "Send", "停止回答", "停止", "Stop", "Stop response", "What’s next?", "What's next?", "接下来做什么？", "Tag me in! What’s next?", "Tag me in! What's next?", "Gemini",})
_GENERATING_STATUS_TEXTS = frozenset({"generating your response", "generating your response…", "generating your response...", "正在生成回答", "正在生成回答…", "正在生成回答...",})
_UI_NOISE_EXACT = frozenset({"Gemini said", "Gemini 说", "Show thinking", "显示思路", "Hide thinking", "隐藏思路", "Thinking", "正在思考", "Sources", "来源", "Sources and related content", "来源和相关内容", "Good response", "Bad response", "Share & export", "More", "Modify response", "Drafts", "Regenerate draft", "Listen", "朗读", "好回答", "不好", "分享和导出", "修改回答", "重新生成草稿",})
MENU_ACTION_ITEMS = frozenset({"近期对话", "查看所有对话", "搜索", "新对话", "recent chats", "view all chats", "search", "new chat",})
_BADGE_MAP = {"进行中": "in_progress", "In progress": "in_progress", "需要注意": "needs_attention", "Needs attention": "needs_attention", "准备就绪": "ready", "Ready": "ready",}
_BADGE_ALT = "|".join(re.escape(k) for k in sorted(_BADGE_MAP, key=len, reverse=True))
_BADGE_PATTERNS = (re.compile(r"^“(.+)”，(" + _BADGE_ALT + r")$", re.DOTALL), re.compile(r'^"(.+)",\s*(' + _BADGE_ALT + r")$", re.DOTALL), re.compile(r"^(.+?)[，,]\s*(" + _BADGE_ALT + r")$", re.DOTALL),)
_SEARCH_TIME_SUFFIX_RE = re.compile(r"[、,，]\s*(?:刚刚|今天|昨天|前天|上周|上个月|Today|Yesterday|Last week|" r"\d+\s*(?:秒|秒钟|分钟|小时|天|周|个月|年)(?:前|钟)?|\d+\s*(?:m|min|h|hr|d|w|mo|y)|" r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}|" r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)\s*$")
_ANY_DONE_RE = re.compile(r"\[\[(?:GEMINI_CLI|T3_BRIDGE)_DONE:(\d{8}-\d{6}-[^\]]+)\]\]")

def is_generating_status(text: str) -> bool:
    return (text or "").strip().lower() in _GENERATING_STATUS_TEXTS
def is_chrome_text(text: str, *, allow_greeting: bool = True) -> bool:
    if not text or text in CHROME_TEXTS:
        return True
    if not allow_greeting or len(text) > 120 or "\n" in text:
        return False
    low = text.lower()
    return text.endswith("，想聊点什么？") or "what’s on your mind?" in low or "what's on your mind?" in low
def parse_model_label(raw: str) -> str | None:
    text = (raw or "").strip()
    for sep in ("，", ",", ":", "："):
        if sep in text:
            return text.split(sep, 1)[0].strip() or None
    return text or None
def normalize_window_title(raw: str) -> str:
    text = (raw or "").strip()
    if text == "Gemini":
        return ""
    for prefix in ("Gemini - ", "Gemini — ", "Gemini – ", "Gemini: "):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text
def normalize_title_text(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip().strip("\"'`“”‘’「」『』").strip()

class TitleHit(NamedTuple):
    element: Any
    title: str
    kind: str

class AddressingPolicy(NamedTuple):
    name: str
    fast_rows: int | None = None
    allow_stem_exact: bool = False
    press_timeout_s: float = 0.8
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
        sec = (*self.stem_exact, *self.ellipsis)
        return sec[0] if (not self.exact and len(sec) == 1) else None
    @property
    def has_any(self) -> bool:
        return bool(self.exact or self.stem_exact or self.ellipsis)
def ellipsis_stem(*candidates: str, min_len: int = 10) -> str:
    for cand in candidates:
        norm = normalize_title_text(cand)
        if norm.endswith(("…", "...")) and len(stem := norm.rstrip("….").strip()) >= min_len:
            return stem
    return ""
def titles_match(expected: str, actual: str, *, mode: str = "any") -> bool:
    if not actual or not expected:
        return False
    if mode == "any" and actual == expected:
        return True
    ne, na = normalize_title_text(expected), normalize_title_text(actual)
    if not ne or not na:
        return False
    if mode == "exact":
        return ne == na
    if mode == "prefix":
        return na.startswith(ne)
    if mode == "any" and (na == ne or (any(c in actual or c in expected for c in ("\n", "\r")) and re.sub(r"\s+", "", na) == re.sub(r"\s+", "", ne))):
        return True
    return any((s := ellipsis_stem(src)) and other.startswith(s) for src, other in ((ne, na), (na, ne)))
def classify_title_hits(items: list[tuple[Any, str]], target: str, *, allow_stem_exact: bool = False) -> TitleMatch:
    exact: list[TitleHit] = []
    stem_exact: list[TitleHit] = []
    ellipsis: list[TitleHit] = []
    for el, title in items:
        if titles_match(target, title, mode="exact"):
            exact.append(TitleHit(el, title, "exact"))
        elif allow_stem_exact and title.endswith(("…", "...")) and (st := title.rstrip("….").strip()) and titles_match(target, st, mode="exact"):
            stem_exact.append(TitleHit(el, title, "stem_exact"))
        elif titles_match(target, title, mode="ellipsis"):
            ellipsis.append(TitleHit(el, title, "ellipsis"))
    ambiguous = (len({h.element for h in (*exact, *stem_exact, *ellipsis)}) > 1 if target.endswith(("…", "...")) else (len(exact) > 1 or (not exact and len(stem_exact) + len(ellipsis) > 1)))
    return TitleMatch(tuple(exact), tuple(ellipsis), ambiguous, tuple(stem_exact))
def parse_sidebar_row_label(raw: str) -> dict[str, Any]:
    def _strip(s: str, suffixes: tuple[str, ...]) -> tuple[str, bool]:
        for suf in suffixes:
            if s.endswith(suf):
                return s[: -len(suf)].rstrip(), True
        return s, False
    text, pinned = _strip((raw or "").strip(), ("，已固定", ", Pinned"))
    title, badge = text, None
    for rx in _BADGE_PATTERNS:
        if (m := rx.match(text)):
            title, badge = m.group(1).strip(), _BADGE_MAP[m.group(2)]
            break
    if not pinned:
        title, pinned = _strip(title, ("，已固定", ", Pinned"))
    title, _ = _strip(title, (", On this Mac", "，在此 Mac 上"))
    return {"raw": raw, "title": title, "pinned": pinned, "badge": badge}
def strip_search_time_suffix(raw: str) -> str:
    return _SEARCH_TIME_SUFFIX_RE.sub("", parse_sidebar_row_label(raw)["title"]).strip()
def build_framed_prompt(task_id: str, message: str, outbox_path: Path, reply_mode: str = "ax", title_hint: str = "") -> str:
    done = f'end with a standalone line formed by concatenating "{SENTINEL_DONE_PREFIX}" and "{task_id}{SENTINEL_SUFFIX}" with no spaces or quotes between them.'
    outbox = f'atomically write `{outbox_path}` with JSON containing only `{{"taskId": "{task_id}", "message": "<full summary and absolute paths>"}}`'
    instr = {"ax": f"When finished, reply directly in this chat and {done}\n", "outbox": f"When finished, report results by writing a structured receipt: {outbox} (if `{outbox_path.parent}` is not yet a Connected Folder in this chat, reply in chat and {done}).\n",}.get(reply_mode, f"When finished, report results (no manual confirmation needed):\n- If `{outbox_path.parent}` is a Connected Folder in this chat, {outbox};\n- Otherwise reply directly in this chat and {done}\n",)
    prefix = f"{title_hint.strip()}\n\n" if title_hint.strip() else ""
    return f"{prefix}{SENTINEL_START_PREFIX}{task_id}{SENTINEL_SUFFIX}\n[CLI Auto-Dispatch] taskId={task_id}\n{instr}--- TASK ---\n{message.rstrip()}\n"
def clip_baseline_chunks(chunks: Any, max_bytes: int = 524288) -> list[str]:
    total, out = 0, []
    for chunk in reversed([c for c in (chunks or []) if isinstance(c, str) and c.strip()][-8:]):
        size = len(chunk.encode("utf-8"))
        if out and total + size > max_bytes:
            break
        out.append(chunk)
        total += size
    return list(reversed(out))
def clip_to_limits(text: str, max_bytes: int, max_lines: int) -> str:
    lines = text.splitlines()
    notice = "\n\n[Note: Reply truncated to fit CLI size limits; inspect Gemini.app for the full response.]"
    nb = len(notice.encode("utf-8"))
    clipped = len(lines) > max_lines
    out = "\n".join(lines[: max(1, max_lines - 3)] if clipped else lines).strip()
    encoded = out.encode("utf-8")
    if len(encoded) > max_bytes - (nb if clipped else 0):
        clipped = True
        out = encoded[: max(256, max_bytes - nb)].decode("utf-8", errors="ignore").rstrip()
    return out + notice if clipped else out
def _find_baseline_cut(chunks: list[str], base: list[str]) -> int:
    blen = len(base)
    for i in range(len(chunks) - blen + 1):
        if chunks[i : i + blen] == base:
            return i + blen
    for k in range(min(blen, len(chunks)), 0, -1):
        if chunks[:k] == base[-k:]:
            return k
    for anchor in reversed(base[-8:]):
        if len(anchor) >= 6:
            for idx in range(len(chunks) - 1, -1, -1):
                if chunks[idx] == anchor:
                    return idx + 1
    return 0
def _cut_after_raw_prompt(chunks: list[str], cut_idx: int, sent_text: str) -> list[str]:
    if not sent_text:
        return chunks[cut_idx:]
    sent_lines = [ln.strip() for ln in sent_text.splitlines() if ln.strip()]
    span = len(sent_lines)
    idx = next((i + 1 for i in range(cut_idx, len(chunks)) if chunks[i].strip() == sent_text), None)
    if idx is None and span >= 2:
        idx = next((i + span for i in range(cut_idx, len(chunks) - span + 1) if [c.strip() for c in chunks[i : i + span]] == sent_lines), None)
    tail = chunks[idx if idx is not None else cut_idx :]
    if tail and tail[0].strip() == sent_text:
        return tail[1:]
    return tail[span:] if (span and len(tail) >= span and [c.strip() for c in tail[:span]] == sent_lines) else tail
def extract_gemini_reply(poll_text: str, task_id: str, *, baseline_text: str = "", baseline_chunks: list[str] | None = None, current_chunks: list[str] | None = None, raw_mode: bool = False, sent_message: str = "", max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES, max_lines: int = DEFAULT_MAX_MESSAGE_LINES,) -> tuple[bool, str]:
    start_m, done_m = f"{SENTINEL_START_PREFIX}{task_id}{SENTINEL_SUFFIX}", f"{SENTINEL_DONE_PREFIX}{task_id}{SENTINEL_SUFFIX}"
    sent_text = sent_message.replace("\r\n", "\n").replace("\r", "\n").strip() if sent_message else ""
    if current_chunks is not None:
        chunks = [c for c in current_chunks if c and c.strip()]
        base = [c for c in (baseline_chunks or []) if c and c.strip()]
        s_idx = -1
        if not raw_mode:
            s_idxs = [i for i, ch in enumerate(chunks) if start_m in ch]
            e_idxs = [i for i in s_idxs if "--- TASK ---" in chunks[i]]
            s_idx = e_idxs[0] if e_idxs else (s_idxs[0] if s_idxs else -1)
        cut_idx = s_idx + 1 if s_idx != -1 else 0
        if not raw_mode:
            for idx in range(s_idx if s_idx != -1 else len(chunks)):
                if any(m.group(0) != done_m for m in _ANY_DONE_RE.finditer(chunks[idx])):
                    cut_idx = max(cut_idx, idx + 1)
        if base and s_idx == -1:
            cut_idx = max(cut_idx, _find_baseline_cut(chunks, base))
        raw_reply = "\n".join(_cut_after_raw_prompt(chunks, cut_idx, sent_text) if raw_mode else chunks[cut_idx:])
    else:
        raw_reply = poll_text or ""
        if not raw_mode and start_m in raw_reply:
            positions, pos = [], raw_reply.find(start_m)
            while pos != -1:
                positions.append(pos)
                pos = raw_reply.find(start_m, pos + 1)
            after = raw_reply[next((p for p in positions if "--- TASK ---" in raw_reply[p:]), positions[0]) + len(start_m) :]
            if "--- TASK ---" in after:
                return False, ""
            raw_reply = after
        elif baseline_text and raw_reply.startswith(baseline_text):
            raw_reply = raw_reply[len(baseline_text):]
        if raw_mode and sent_text and raw_reply.strip().startswith(sent_text):
            raw_reply = raw_reply.strip()[len(sent_text):].lstrip()
    has_sentinel = (not raw_mode) and (done_m in raw_reply)
    cleaned, skip_echo, raw_lines = [], False, raw_reply.splitlines()
    for i, line in enumerate(raw_lines):
        s = line.strip()
        if not raw_mode and s == start_m and any(tok in "\n".join(raw_lines[i + 1 : i + 6]) for tok in ("[CLI Auto-Dispatch]", "--- TASK ---")):
            skip_echo = True
            continue
        if skip_echo:
            if "--- TASK ---" in s:
                skip_echo = False
            continue
        stop = False
        if not raw_mode and done_m in s:
            s = s.replace(done_m, "").strip()
            if not s:
                break
            line, stop = s, True
        if s in _UI_NOISE_EXACT or s in CHROME_TEXTS:
            if stop:
                break
            continue
        cleaned.append(line)
        if stop:
            break
    body = "\n".join(cleaned).strip()
    return (has_sentinel, clip_to_limits(body, max_bytes=max_bytes, max_lines=max_lines)) if body else (has_sentinel, "")
