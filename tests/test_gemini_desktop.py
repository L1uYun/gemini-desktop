#!/usr/bin/env python3
"""Offline unit tests for gemini_desktop CLI and sentinel/outbox/AX flows."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import gemini_desktop as gd  # noqa: E402


class FakeAXDriver:
    def __init__(self) -> None:
        self._probes = {
            "platform": "darwin",
            "axTrusted": True,
            "screenLocked": False,
            "geminiRunning": True,
            "geminiPid": 4242,
        }
        self.active_title = "Reviewer"
        self.conversations: list[dict] = [
            {"title": "Reviewer", "pinned": False, "badge": None},
            {"title": "Research", "pinned": True, "badge": "in_progress"},
        ]
        self.folders: list[dict] = [
            {"name": "agentwork", "path": "/Users/test/agentwork"},
        ]
        self.poll_states: dict[str, list[dict]] = {}
        self.submitted: list[tuple[str, str]] = []
        self.created: list[dict] = []
        self.menubar_titles: list[str] = []
        self.model = "Hydrogen"
        self.model_cycle = ["Hydrogen", "Neon", "Oxygen"]

    def probes(self) -> dict:
        return dict(self._probes)

    def get_selected_model(self, pid: int) -> str:
        return self.model

    def is_hidden(self, pid: int) -> bool:
        return bool(getattr(self, "hidden", False))

    def set_hidden(self, pid: int, hidden: bool) -> None:
        self.hidden = hidden

    def ensure_main_window_silent(self, pid: int) -> tuple[bool, bool]:
        return True, True

    def has_usable_main_window(self, pid: int) -> bool:
        return True

    def get_window_title(self, pid: int) -> str:
        return self.active_title

    def list_conversations(
        self,
        pid: int,
        include_menubar: bool = True,
        max_sidebar: int | None = None,
    ) -> dict:
        convs = list(self.conversations)
        if max_sidebar is not None:
            convs = convs[:max_sidebar]
        if include_menubar and self.menubar_titles:
            seen = {c["title"] for c in convs}
            convs += [
                {"title": t, "pinned": False, "badge": None, "source": "menubar"}
                for t in self.menubar_titles
                if t not in seen
            ]
        return {"hasWindow": True, "currentTitle": self.active_title, "conversations": convs}

    def list_bookmarked_folders(self, pid: int) -> list[str]:
        # The real AX layer reports folder labels as plain strings.
        return [f["name"] if isinstance(f, dict) else str(f) for f in self.folders]

    def open_conversation(self, pid: int, target_title: str, deep: bool = True) -> tuple[bool, str]:
        if getattr(self, "open_error", None):
            return False, self.open_error
        if target_title == self.active_title:
            return True, "already_open"
        for c in self.conversations:
            if c["title"] == target_title:
                self.active_title = target_title
                return True, "sidebar"
        if target_title in self.menubar_titles:
            self.active_title = target_title
            return True, "menubar"
        return False, "conversation_not_found"

    def poll_conversation(self, pid: int) -> dict:
        queue = self.poll_states.get(self.active_title)
        if queue:
            if len(queue) > 1:
                return queue.pop(0)
            return queue[0]
        return {
            "has_window": True,
            "window_title": self.active_title,
            "busy": False,
            "confirmation_card": None,
            "has_copy_button": True,
            "chunks": ["Prior answer"],
            "text": "Prior answer",
            "truncated": False,
        }

    def write_prompt_and_submit(self, pid: int, prompt_text: str) -> tuple[bool, str]:
        self.submitted.append((self.active_title, prompt_text))
        return True, "submitted_composer_cleared"

    def attach_workspace_folder(
        self, pid: int, workspace_path: str, *, allow_default_removal: bool = False
    ) -> tuple[bool, str]:
        self.attached = getattr(self, "attached", [])
        self.attached.append(workspace_path)
        return True, "already_attached"

    def prepare_new_task_conversation(
        self,
        pid: int,
        workspace_path: str | None = None,
        workspace_required: bool = True,
    ) -> tuple[bool, str]:
        self.prepared = getattr(self, "prepared", [])
        self.prepared.append({"workspace": workspace_path, "required": workspace_required})
        self.active_title = "新对话"
        return True, "ready"

    def wait_for_chat_title(self, pid: int, timeout_s: float = 3.0) -> str:
        # Simulate Gemini naming the chat from the first real message.
        if self.active_title in ("新对话", "", "New chat"):
            raw = self.submitted[-1][1] if self.submitted else "新对话"
            body = raw.split("--- TASK ---", 1)[-1].strip() or "新对话"
            self.active_title = body.splitlines()[0][:24] + "（稳定）"
            self.conversations.append({"title": self.active_title, "pinned": False, "badge": None})
        return self.active_title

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
        self.title_settle_used = title_settle
        self.wait_for_reply_used = wait_for_reply
        auto_title = f"{init_prompt.strip().splitlines()[0][:40]}"
        self.created.append(
            {
                "title": target_title,
                "init_prompt": init_prompt,
                "workspace": workspace_path,
                "rename": rename,
            }
        )
        final = target_title if rename else auto_title
        # Gemini rewrites the auto-generated title once after the first reply.
        if not rename and final:
            final = f"{final}（稳定）"
        self.conversations.append({"title": final, "pinned": False, "badge": None})
        self.active_title = final
        return True, final, ("renamed" if rename else "auto_titled")


class _StateTestCase(unittest.TestCase):
    """Temporary state dir + client/record factories shared by the regression suites."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.addCleanup(self.tmp.cleanup)

    def _client(self, drv: FakeAXDriver | None = None) -> "gd.GeminiDesktopClient":
        return gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=drv or FakeAXDriver())

    def _record(self, tid: str, chat: str = "Reviewer", **extra) -> dict:
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": chat,
            "requestedChat": chat,
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "completedAt": None,
            "channel": None,
            "reply": None,
        }
        rec.update(extra)
        return rec


class TestPromptAndExtraction(unittest.TestCase):
    def test_split_sentinel_prompt_echo_immunity(self) -> None:
        tid = "20261127-120000-abc123"
        outbox = Path("/tmp/outbox/20261127-120000-abc123.json")
        framed = gd.build_framed_prompt(tid, "请审查核心模块。", outbox, reply_mode="auto")
        self.assertIn(f"[[GEMINI_CLI_START:{tid}]]", framed)
        # Unbroken done sentinel MUST NOT exist in prompt text
        self.assertNotIn(f"[[GEMINI_CLI_DONE:{tid}]]", framed)

        # Prompt echoed alone must not trigger sentinel completion
        has_sentinel, reply = gd.extract_gemini_reply(
            framed,
            tid,
            current_chunks=[framed],
        )
        self.assertFalse(has_sentinel)
        self.assertEqual(reply, "")

    def test_sentinel_placeholders_inside_a_reply_do_not_truncate_it(self) -> None:
        """A reply that quotes the sentinel syntax (e.g. test code) must not be read as a later turn."""
        tid = "20261128-094031-89a3b0"
        prompt = f"[[GEMINI_CLI_START:{tid}]]\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\n给修复方案"
        reply = (
            "测试里会写：[[GEMINI_CLI_DONE:{tid}]] 这样的占位符。\n"
            f"真正结尾\n[[GEMINI_CLI_DONE:{tid}]]"
        )
        has_sentinel, text = gd.extract_gemini_reply(
            prompt,
            tid,
            current_chunks=[prompt, reply],
        )
        self.assertTrue(has_sentinel)
        self.assertIn("占位符", text)
        self.assertIn("[[GEMINI_CLI_DONE:{tid}]]", text)
        self.assertNotIn(f"[[GEMINI_CLI_DONE:{tid}]]", text)

    def test_extract_reply_ignores_prior_turns_and_chrome_zh_cn(self) -> None:
        tid = "20261127-120001-def456"
        chunks = [
            "旧问题",
            "旧回答\n[[GEMINI_CLI_DONE:20261127-110000-old111]]",
            f"[[GEMINI_CLI_START:{tid}]]\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\n分析日志",
            "Gemini 说",
            "显示思路",
            "发现 2 个中文 UTF-8 编码问题：\n1. 头部缺失\n2. 截断边界",
            f"[[GEMINI_CLI_DONE:{tid}]]",
            "拷贝",
            "接下来做什么？",
        ]
        has_sentinel, reply = gd.extract_gemini_reply(
            "\n".join(chunks),
            tid,
            baseline_chunks=chunks[:2],
            current_chunks=chunks,
        )
        self.assertTrue(has_sentinel)
        self.assertIn("发现 2 个中文 UTF-8 编码问题", reply)
        self.assertNotIn("旧回答", reply)
        self.assertNotIn("Gemini 说", reply)
        self.assertNotIn("[[GEMINI_CLI_DONE:", reply)

    def test_extract_reply_raw_mode_strips_user_bubble(self) -> None:
        baseline = ["历史问", "历史答"]
        current = ["历史问", "历史答", "你好，请回复 OK", "Gemini 说", "OK，已收到。"]
        has_sentinel, reply = gd.extract_gemini_reply(
            "\n".join(current),
            "t1",
            baseline_chunks=baseline,
            current_chunks=current,
            raw_mode=True,
            sent_message="你好，请回复 OK",
        )
        self.assertFalse(has_sentinel)
        self.assertEqual(reply, "OK，已收到。")


class _CLITestCase(_StateTestCase):
    """CLI-level harness: one FakeAXDriver and captured stdout/stderr."""

    def setUp(self) -> None:
        super().setUp()
        self.drv = FakeAXDriver()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with patch.object(sys, "stdout", out_buf), patch.object(sys, "stderr", err_buf):
            code = gd.main(["--state-dir", str(self.state_dir), *argv], ax_driver=self.drv)
        return code, out_buf.getvalue(), err_buf.getvalue()


class TestCLIFlows(_CLITestCase):
    def test_chats_and_folders(self) -> None:
        code, out, _ = self._run_cli(["chats", "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["currentTitle"], "Reviewer")
        self.assertEqual(len(data["conversations"]), 2)

        code, txt_out, _ = self._run_cli(["chats"])
        self.assertEqual(code, gd.EXIT_OK)
        self.assertIn("Active window: 'Reviewer'", txt_out)
        self.assertIn("1. Reviewer", txt_out)

        code, out, _ = self._run_cli(["folders", "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        self.assertEqual(json.loads(out)["folders"][0]["name"], "agentwork")

    def test_ask_sync_via_ax_sentinel_and_out_file_and_on_done(self) -> None:
        tid = "task-sync-001"
        out_file = Path(self.tmp.name) / "reply.txt"
        hook_file = Path(self.tmp.name) / "hook.txt"

        self.drv.poll_states["Reviewer"] = [
            # Initial pre-dispatch poll
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "chunks": ["old msg"],
                "text": "old msg",
            },
            # First post-dispatch poll: busy
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": True,
                "confirmation_card": None,
                "chunks": ["old msg"],
                "text": "old msg",
            },
            # Second poll: final reply with sentinel
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "chunks": [
                    "old msg",
                    f"[[GEMINI_CLI_START:{tid}]]\n--- TASK ---\n检查中文",
                    f"中文审阅完成：一切正常。\n[[GEMINI_CLI_DONE:{tid}]]",
                ],
                "text": f"old msg\n[[GEMINI_CLI_START:{tid}]]\n中文审阅完成：一切正常。\n[[GEMINI_CLI_DONE:{tid}]]",
            },
        ]

        code, out, err = self._run_cli(
            [
                "ask",
                "--chat",
                "Reviewer",
                "--task-id",
                tid,
                "-m",
                "检查中文",
                "--grace",
                "0",
                "--poll-interval",
                "0.2",
                "--timeout",
                "10",
                "--out",
                str(out_file),
                "--on-done",
                f"printf '%s|%s|' \"$GEMINI_TASK_ID\" \"$GEMINI_CHANNEL\" > {hook_file} && cat >> {hook_file}",
                "--json",
            ]
        )
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["channel"], "ax_sentinel")
        self.assertEqual(res["reply"], "中文审阅完成：一切正常。")
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "中文审阅完成：一切正常。")
        self.assertEqual(hook_file.read_text(encoding="utf-8"), f"{tid}|ax_sentinel|中文审阅完成：一切正常。")

    def test_ask_async_then_outbox_poll(self) -> None:
        tid = "task-async-outbox"
        code, out, _ = self._run_cli(
            ["ask", "--chat", "Reviewer", "--task-id", tid, "--no-wait", "-m", "写报告", "--json"]
        )
        self.assertEqual(code, gd.EXIT_OK)
        res = json.loads(out)
        self.assertEqual(res["status"], "in_flight")

        # Simulate Gemini writing structured outbox receipt
        outbox_path = Path(res["outboxPath"])
        gd.atomic_write_json(outbox_path, {"taskId": tid, "message": "结构化报告完成 /tmp/report.md"})

        code, out, _ = self._run_cli(["poll", tid, "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        polled = json.loads(out)
        self.assertEqual(polled["channel"], "outbox_json")
        self.assertEqual(polled["reply"], "结构化报告完成 /tmp/report.md")
        self.assertFalse(outbox_path.exists())
        self.assertTrue((self.state_dir / "done" / f"{tid}.outbox.json").exists())

    def test_needs_attention_returns_exit_3_and_can_resume(self) -> None:
        tid = "task-attn-001"
        self.drv.poll_states["Reviewer"] = [
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "chunks": ["init"],
                "text": "init",
            },
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": "ActionCardRemyConfirmationCard",
                "chunks": ["init"],
                "text": "init",
            },
        ]
        code, out, _ = self._run_cli(
            [
                "ask",
                "--chat",
                "Reviewer",
                "--task-id",
                tid,
                "-m",
                "执行操作",
                "--grace",
                "0",
                "--poll-interval",
                "0.2",
                "--json",
            ]
        )
        self.assertEqual(code, gd.EXIT_NEEDS_ATTENTION)
        self.assertEqual(json.loads(out)["status"], "needs_attention")

        # User confirms card, Gemini writes outbox receipt, resume via poll
        gd.atomic_write_json(self.state_dir / "outbox" / f"{tid}.json", {"taskId": tid, "message": "已执行完毕"})
        code, out, _ = self._run_cli(["poll", tid])
        self.assertEqual(code, gd.EXIT_OK)
        self.assertEqual(out.strip(), "已执行完毕")

    def test_fail_if_busy_returns_exit_4(self) -> None:
        self.drv.poll_states["Reviewer"] = [
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": True,
                "confirmation_card": None,
                "chunks": [],
                "text": "",
            }
        ]
        code, out, _ = self._run_cli(
            ["ask", "--chat", "Reviewer", "-m", "hello", "--fail-if-busy", "--json"]
        )
        self.assertEqual(code, gd.EXIT_BUSY)
        self.assertEqual(json.loads(out)["error"], "chat_busy")

    def test_create_if_missing_creates_chat_before_dispatch(self) -> None:
        ws = Path(self.tmp.name) / "ws"
        ws.mkdir()
        code, out, _ = self._run_cli(
            [
                "ask",
                "--chat",
                "New Worker",
                "--create",
                "--workspace",
                str(ws),
                "--no-wait",
                "-m",
                "开始任务",
                "--json",
            ]
        )
        self.assertEqual(code, gd.EXIT_OK)
        self.assertEqual(len(self.drv.prepared), 1)
        self.assertEqual(self.drv.prepared[0]["workspace"], str(ws.resolve()))
        self.assertEqual(self.drv.created, [])

    def test_symlink_outbox_rejected_and_strict_json(self) -> None:
        with self.assertRaises(gd.GeminiCLIError):
            gd.decode_strict_json('{"a": 1, "a": 2}')
        with self.assertRaises(gd.GeminiCLIError):
            gd.decode_strict_json('{"x": NaN}')

        target = Path(self.tmp.name) / "secret.txt"
        target.write_text("secret", encoding="utf-8")
        link = Path(self.tmp.name) / "link.json"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            gd.read_regular_bytes(link, 1024)

    def test_one_shot_poll_captures_ax_sentinel_immediately(self) -> None:
        tid = "task-oneshot-ax"
        self._run_cli(["ask", "--chat", "Reviewer", "--task-id", tid, "--no-wait", "-m", "输出代码块", "--json"])
        self.drv.poll_states["Reviewer"] = [
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "chunks": [
                    f"[[GEMINI_CLI_START:{tid}]]\n--- TASK ---\n输出代码块",
                    f"这里是代码块结果：\n```json\n{{\"ok\": true}}\n```\n[[GEMINI_CLI_DONE:{tid}]]",
                ],
                "text": f"[[GEMINI_CLI_START:{tid}]]\n这里是代码块结果：\n```json\n{{\"ok\": true}}\n```\n[[GEMINI_CLI_DONE:{tid}]]",
            }
        ]
        code, out, _ = self._run_cli(["poll", tid, "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        polled = json.loads(out)
        self.assertEqual(polled["channel"], "ax_sentinel")
        self.assertIn("```json", polled["reply"])

    def test_no_false_completion_on_midstream_pause(self) -> None:
        tid = "task-midstream-pause"
        client = gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=self.drv)
        record = client.dispatch_task("Reviewer", "执行多步分析", task_id=tid, reply_mode="ax")

        prompt_chunk = f"[[GEMINI_CLI_START:{tid}]]\n--- TASK ---\n执行多步分析"
        part_a = "第一阶段分析完成：已读取配置。"
        part_b = "第一阶段分析完成：已读取配置。\n第二阶段分析完成：结论如下。"
        part_b_done = f"{part_b}\n[[GEMINI_CLI_DONE:{tid}]]"

        def _state(reply_chunk: str) -> dict:
            chunks = ["Prior answer", prompt_chunk, reply_chunk]
            return {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": chunks,
                "text": "\n".join(chunks),
            }

        # Grow to A, pause twice with unchanged text, grow to B, then emit DONE sentinel.
        self.drv.poll_states["Reviewer"] = [
            _state(part_a),
            _state(part_a),
            _state(part_a),
            _state(part_b),
            _state(part_b_done),
        ]

        for _ in range(4):
            record = client.check_task_once(record, grace_seconds=0.0)
            self.assertEqual(record["status"], "in_flight")

        record = client.check_task_once(record, grace_seconds=0.0)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["channel"], "ax_sentinel")
        self.assertEqual(record["reply"], part_b)


    def test_folders_normalizes_plain_string_names(self) -> None:
        """The AX layer reports folder labels as strings; the CLI must not call .get on them."""
        self.drv.list_bookmarked_folders = lambda pid: ["agentwork", "~"]  # type: ignore[assignment]
        client = gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=self.drv)
        self.assertEqual(
            client.list_folders(),
            [{"name": "agentwork", "path": None}, {"name": "~", "path": None}],
        )

    def test_one_shot_poll_settles_after_grace_elapsed(self) -> None:
        """A fresh `poll` process must not restart the idle grace clock forever."""
        tid = "20261128-101010-abc123"
        client = gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=self.drv)
        record = client.dispatch_task("Reviewer", "短回复自检", task_id=tid, reply_mode="ax")
        chunks = [
            f"[[GEMINI_CLI_START:{tid}]]\n--- TASK ---\n短回复自检",
            f"ok\n[[GEMINI_CLI_DONE:{tid}]]",
        ]
        self.drv.poll_states["Reviewer"] = [
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": chunks,
                "text": "\n".join(chunks),
            }
        ]
        record["idleSince"] = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        out = client.check_task_once(record)
        self.assertEqual(out.get("status"), "completed")
        self.assertEqual(out.get("reply"), "ok")


class TestAXThinkingSummaryFilter(unittest.TestCase):
    def test_thinking_summary_heading_detected_vs_user_bubble(self) -> None:
        import gemini_ax

        class StubCF:
            ARR_TID = 42

            def __init__(self, children_map: dict[int, list[int]]) -> None:
                self.children_map = children_map

            def CFGetTypeID(self, ref: int) -> int:
                return self.ARR_TID

            def CFArrayGetTypeID(self) -> int:
                return self.ARR_TID

            def CFArrayGetCount(self, arr: int) -> int:
                return len(self.children_map.get(arr, []))

            def CFArrayGetValueAtIndex(self, arr: int, idx: int) -> int:
                return self.children_map[arr][idx]

            def CFRelease(self, _ref: int) -> None:
                pass

            def CFEqual(self, a: int, b: int) -> bool:
                return a == b

        # Parent 100 (assistant turn): [10=AXHeading(thinking), 11=AXStaticText(body), 12=AXGroup(toolbar)]
        # Parent 200 (user bubble):    [20=AXHeading(user message)]
        bridge = gemini_ax.MacOSAXBridge.__new__(gemini_ax.MacOSAXBridge)
        bridge.cf = StubCF({1000: [10, 11, 12], 2000: [20]})

        attrs = {
            (10, "AXParent"): 1000,
            (20, "AXParent"): 2000,
            (1000, "AXChildren"): 1000,
            (2000, "AXChildren"): 2000,
        }
        strs = {
            (10, "AXRole"): "AXHeading",
            (11, "AXRole"): "AXStaticText",
            (12, "AXRole"): "AXGroup",
            (20, "AXRole"): "AXHeading",
        }
        bridge._copy_attr = lambda el, name: attrs.get((el, name), 0)  # type: ignore[method-assign]
        bridge._get_str = lambda el, name: strs.get((el, name), "")  # type: ignore[method-assign]

        self.assertTrue(bridge._is_thinking_summary_heading(10, ""))
        self.assertFalse(bridge._is_thinking_summary_heading(10, "userMessage.expandButton"))
        self.assertFalse(bridge._is_thinking_summary_heading(20, ""))

        # A long reply can expose one composite copy/code-widget button instead of a
        # standalone code-widget-* child; the heading filter must recognize it too.
        composite = gemini_ax.MacOSAXBridge.__new__(gemini_ax.MacOSAXBridge)
        composite.cf = StubCF({3000: [30, 31]})
        attrs2 = {
            (30, "AXParent"): 3000,
            (3000, "AXChildren"): 3000,
        }
        strs2 = {
            (30, "AXRole"): "AXHeading",
            (31, "AXRole"): "AXButton",
            (31, "AXIdentifier"): "copy-button-copy-button-code-widget-download-button-code-widget",
        }
        composite._copy_attr = lambda el, name: attrs2.get((el, name), 0)  # type: ignore[method-assign]
        composite._get_str = lambda el, name: strs2.get((el, name), "")  # type: ignore[method-assign]
        self.assertTrue(composite._is_thinking_summary_heading(30, ""))


class TestCreateChatRenamePolicy(_CLITestCase):
    """Renaming opens Gemini's inline editor and activates the app, so it is opt-in only."""

    def test_new_does_not_rename_by_default(self) -> None:
        code, out, err = self._run_cli(["new", "--title", "鹈鹕测试", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        self.assertFalse(self.drv.created[0]["rename"])
        res = json.loads(out)
        self.assertEqual(res["renameStatus"], "auto_titled")
        self.assertEqual(res["chat"], "鹈鹕测试（稳定）")
        aliases = json.loads((self.state_dir / "aliases.json").read_text(encoding="utf-8"))
        self.assertEqual(aliases["鹈鹕测试"], ["鹈鹕测试（稳定）"])

    def test_create_waits_out_the_title_rewrite_window(self) -> None:
        """Settling after two 1s reads recorded pre-rewrite titles; rewrites landed at 2.7s, 3.8s and 5.0s."""
        code, _, err = self._run_cli(["new", "--title", "等待窗口", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        self.assertGreaterEqual(self.drv.title_settle_used or 0.0, gd.TITLE_REWRITE_SETTLE_SEC)

    def test_async_create_does_not_block_on_the_reply(self) -> None:
        """--create --no-wait builds an empty Task chat and submits the real message as turn one."""
        code, out, err = self._run_cli(
            ["ask", "--chat", "异步建聊", "--create", "--no-wait", "-m", "只回复收到", "--json"]
        )
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        self.assertEqual(len(self.drv.prepared), 1)
        self.assertEqual(self.drv.created, [])  # no throwaway seed turn
        self.assertEqual(self.drv.submitted[-1][1].count("--- TASK ---"), 1)
        self.assertIn("只回复收到", self.drv.submitted[-1][1])
        self.assertEqual(json.loads(out)["chat"], "只回复收到（稳定）")

    def test_new_rename_is_opt_in(self) -> None:
        code, out, err = self._run_cli(["new", "--title", "鹈鹕测试", "--rename", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        self.assertTrue(self.drv.created[0]["rename"])
        self.assertEqual(json.loads(out)["chat"], "鹈鹕测试")

    def test_ask_create_uses_auto_title_by_default(self) -> None:
        code, out, err = self._run_cli(
            ["ask", "--chat", "自动标题会话", "--create", "--no-wait", "-m", "你好", "--json"]
        )
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        # The chat is created empty and the real message becomes the first turn, so there is
        # no throwaway seed prompt and no inline-editor rename.
        self.assertEqual(self.drv.created, [])
        self.assertFalse([c for c in self.drv.prepared if c.get("workspace")])
        self.assertEqual(json.loads(out)["chat"], "你好（稳定）")
        aliases = json.loads((self.state_dir / "aliases.json").read_text(encoding="utf-8"))
        self.assertEqual(aliases["自动标题会话"], ["你好（稳定）"])

    def test_alias_resolves_for_followup_ask(self) -> None:
        code, _, err = self._run_cli(["new", "--title", "别名测试", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        # Later calls may address the chat by the originally requested title.
        code, _, err = self._run_cli(["ask", "--chat", "别名测试", "--no-wait", "-m", "继续", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)


class TestModelSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.drv = FakeAXDriver()

        def fake_press(_instance: object, pairs) -> None:
            direction = "next" if "下一个" in pairs[0][1] or "Next" in pairs[0][1] else "prev"
            cycle = self.drv.model_cycle
            idx = cycle.index(self.drv.model)
            step = 1 if direction == "next" else -1
            self.drv.model = cycle[(idx + step) % len(cycle)]

        self._patcher = patch.object(
            gd.GeminiDesktopClient,
            "_press_model_menu_unlocked",
            autospec=True,
            side_effect=fake_press,
        )
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _client(self) -> "gd.GeminiDesktopClient":
        return gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=self.drv)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with patch.object(sys, "stdout", out_buf), patch.object(sys, "stderr", err_buf):
            code = gd.main(["--state-dir", str(self.state_dir), *argv], ax_driver=self.drv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_parse_model_label(self) -> None:
        import gemini_ax

        self.assertEqual(gemini_ax.parse_model_label("Neon，选择模型"), "Neon")
        self.assertEqual(gemini_ax.parse_model_label("Hydrogen, Choose model"), "Hydrogen")
        self.assertEqual(gemini_ax.parse_model_label("Oxygen: select model"), "Oxygen")
        self.assertIsNone(gemini_ax.parse_model_label(""))

    def test_model_show(self) -> None:
        code, out, _ = self._run_cli(["model", "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        res = json.loads(out)
        self.assertEqual(res["model"], "Hydrogen")
        self.assertIsNone(res["defaultModel"])

    def test_switch_model_cycles_until_match(self) -> None:
        res = self._client().set_model("Oxygen")
        self.assertTrue(res["changed"])
        self.assertEqual(res["from"], "Hydrogen")
        self.assertEqual(res["model"], "Oxygen")
        self.assertEqual(self.drv.model, "Oxygen")

    def test_switch_model_not_found_restores_original(self) -> None:
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            self._client().set_model("Unobtainium")
        self.assertEqual(ctx.exception.code, "model_not_found")
        self.assertEqual(self.drv.model, "Hydrogen")

    def test_set_default_persists_and_applies_before_ask(self) -> None:
        code, out, _ = self._run_cli(["model", "Neon", "--set-default", "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        res = json.loads(out)
        self.assertEqual(res["model"], "Neon")
        self.assertEqual(res["defaultModel"], "Neon")

        # Another process drifts the model away; the next ask must restore the default first.
        self.drv.model = "Hydrogen"
        code, _, err = self._run_cli(["ask", "--chat", "Reviewer", "--no-wait", "-m", "hi", "--json"])
        self.assertEqual(code, gd.EXIT_OK, msg=err)
        self.assertEqual(self.drv.model, "Neon")

    def test_clear_default(self) -> None:
        cfg = {"schemaVersion": 1, "defaultModel": "Neon"}
        gd.atomic_write_json(self.state_dir / "config.json", cfg)
        code, _, _ = self._run_cli(["model", "--clear-default", "--json"])
        self.assertEqual(code, gd.EXIT_OK)
        data = json.loads((self.state_dir / "config.json").read_text(encoding="utf-8"))
        self.assertIsNone(data["defaultModel"])


class TestFocusGuard(unittest.TestCase):
    """Gemini.app must never be left in the foreground after a CLI operation."""

    def _run(self, front_sequence: list[int | None], hidden: bool = False):
        drv = FakeAXDriver()
        drv.hidden = hidden
        activated: list[int] = []
        seq = list(front_sequence)

        def fake_front() -> int | None:
            return seq.pop(0) if seq else None

        with patch.object(gd, "_frontmost_app_pid", side_effect=fake_front), patch.object(
            gd, "_activate_app", side_effect=activated.append
        ):
            with gd.focus_guard(drv, 4242):
                pass
        return activated, drv

    def test_restores_previous_front_app_when_gemini_stolen(self) -> None:
        activated, _ = self._run([111, 4242])
        self.assertEqual(activated, [111])

    def test_no_activation_when_front_app_unchanged(self) -> None:
        activated, _ = self._run([111, 111])
        self.assertEqual(activated, [])

    def test_never_steals_from_gemini_when_it_was_already_front(self) -> None:
        activated, _ = self._run([4242, 4242])
        self.assertEqual(activated, [])

    def test_hidden_gemini_is_hidden_again(self) -> None:
        _, drv = self._run([111, 111], hidden=True)
        self.assertTrue(drv.hidden)


class TestTitleAddressing(unittest.TestCase):
    def test_title_matches_normalizes_quotes_and_newlines(self) -> None:
        self.assertTrue(
            gd.gemini_ax.titles_match("gemini-desktop 闪烁修复", "“gemini-desktop\n闪烁修复”")
        )
        self.assertTrue(gd.gemini_ax.titles_match("修复闪烁", "「修复\n闪烁」"))
        self.assertFalse(gd.gemini_ax.titles_match("修复闪烁", "完全不同的标题"))

    def test_titles_containing_task_id(self) -> None:
        tid = "20261128-092519-d377bc"
        titles = [
            "Codex 规则文件审计",
            f"“规则审计 Claude\n\n[[GEMINI_CLI_START:{tid}]]",
            "无关",
        ]
        self.assertEqual(gd.GeminiDesktopClient._titles_containing_task_id(titles, tid), [titles[1]])
        bare = f"规则审计 {tid}"
        self.assertEqual(gd.GeminiDesktopClient._titles_containing_task_id([bare], tid), [bare])

    def test_short_custom_task_id_requires_the_dispatch_marker(self) -> None:
        titles = ["Security audit", "Unit test results", "[[GEMINI_CLI_START:audit]]"]
        self.assertEqual(
            gd.GeminiDesktopClient._titles_containing_task_id(titles, "audit"), [titles[2]]
        )
        self.assertEqual(
            gd.GeminiDesktopClient._titles_containing_task_id(titles[:2], "audit"), []
        )
        prefix_collisions = [
            "[[GEMINI_CLI_START:audit-2]]",
            "[CLI Auto-Dispatch] taskId=audit-2",
        ]
        self.assertEqual(
            gd.GeminiDesktopClient._titles_containing_task_id(prefix_collisions, "audit"), []
        )
        self.assertFalse(
            gd.GeminiDesktopClient._title_has_exact_task_marker(prefix_collisions[1], "audit")
        )
        for truncated in (
            "[CLI Auto-Dispatch] taskId=audit…",
            "[CLI Auto-Dispatch] taskId=audit⋯",
        ):
            self.assertFalse(
                gd.GeminiDesktopClient._title_has_exact_task_marker(truncated, "audit")
            )

    def test_restore_front_after_show_returns_focus_immediately(self) -> None:
        """File > Open App may restore the window, but the previous app must come back at once."""
        activated: list[int] = []
        with patch.object(gd.gemini_ax, "front_pid", side_effect=lambda: 4242), patch.object(
            gd.gemini_ax, "activate_pid", side_effect=lambda pid: (activated.append(pid), True)[1]
        ):
            ok = gd.gemini_ax.restore_front_after_show(4242, 111, timeout_s=0.5)
        self.assertTrue(ok)
        self.assertEqual(activated, [111])

    def test_prepare_refuses_hidden_app_without_touching_ui(self) -> None:
        bridge = gd.gemini_ax.MacOSAXBridge.__new__(gd.gemini_ax.MacOSAXBridge)
        calls: list[str] = []
        bridge.is_hidden = lambda pid: True  # type: ignore[assignment]
        bridge._app_el = lambda pid: calls.append("app_el")  # type: ignore[assignment]
        ok, reason = bridge.prepare_new_task_conversation(4242)
        self.assertFalse(ok)
        self.assertEqual(reason, "app_hidden")
        self.assertEqual(calls, [])


class TestAuditRegressions(_StateTestCase):
    """Guards for the blockers found by the independent audit (B2/B4/B5/B6/B7)."""

    def _record(self, tid: str, chat: str = "Reviewer", **extra) -> dict:
        return super()._record(tid, chat, rawMode=True, sentMessage="hi", **extra)

    def test_chrome_filter_keeps_legitimate_english_greetings(self) -> None:
        ax = gd.gemini_ax
        self.assertFalse(ax.is_chrome_text("Hi Alice,"))
        self.assertFalse(ax.is_chrome_text("Hi team, please review the draft."))
        self.assertTrue(ax.is_chrome_text("Hi, what's on your mind?"))
        self.assertTrue(ax.is_chrome_text("What’s on your mind?"))
        # A long reply that quotes the banner phrase is content, not chrome.
        self.assertFalse(ax.is_chrome_text("报告正文。" * 100 + " what's on your mind?"))
        # Once a chat has real content the greeting phrase is reply text, not chrome.
        self.assertFalse(ax.is_chrome_text("Hi, what's on your mind?", allow_greeting=False))
        self.assertFalse(ax.is_chrome_text("第一行\nwhat's on your mind?", allow_greeting=True))
        self.assertTrue(ax.is_generating_status("正在生成回答"))
        self.assertFalse(ax.is_generating_status("报告正文。" * 100 + " 正在生成回答"))

    def test_walk_reports_budget_truncation(self) -> None:
        ax = gd.gemini_ax
        nodes = {i: [i + 1] if i < 11 else [] for i in range(12)}

        class FakeCF:
            @staticmethod
            def CFArrayGetTypeID() -> int:
                return 7

            @staticmethod
            def CFGetTypeID(_ref: object) -> int:
                return 7

            @staticmethod
            def CFArrayGetCount(ref: list) -> int:
                return len(ref)

            @staticmethod
            def CFArrayGetValueAtIndex(ref: list, idx: int) -> int:
                return ref[idx]

            @staticmethod
            def CFRelease(_ref: object) -> None:
                return None

        class ChainBridge:
            cf = FakeCF()

            def _get_str(self, _el: int, _attr: str) -> str:
                return "AXGroup"

            def _copy_attr(self, el: int, _attr: str) -> list:
                return nodes[el]

        bridge = ChainBridge()
        seen: list[int] = []
        visitor = lambda el, role: seen.append(el) or False  # noqa: E731
        truncated = ax.MacOSAXBridge._walk(
            bridge, 0, visitor, max_nodes=5, max_depth=50, skip_outline=False
        )
        self.assertTrue(truncated)
        self.assertLessEqual(len(seen), 5)
        seen.clear()
        truncated = ax.MacOSAXBridge._walk(
            bridge, 0, visitor, max_nodes=100, max_depth=50, skip_outline=False
        )
        self.assertFalse(truncated)
        self.assertEqual(len(seen), 12)

    def test_one_shot_polls_converge_across_processes(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261128-120000-persist1"
        gd.atomic_write_json(client.task_file(tid), self._record(tid))

        def one_poll() -> dict:
            fresh = self._client(drv)  # a separate process: no in-memory state survives
            fresh.check_task_once(fresh.load_task(tid), grace_seconds=0.0)
            return fresh.load_task(tid)

        rec = one_poll()
        self.assertEqual(rec["status"], "in_flight")
        self.assertTrue(rec.get("stableSince"))
        # Backdate the persisted stability window instead of sleeping 4s in a unit test.
        rec = client.load_task(tid)
        rec["stableSince"] = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        gd.atomic_write_json(client.task_file(tid), rec)
        rec = one_poll()
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["channel"], "ax_stable")
        self.assertIn("Prior answer", rec["reply"])

    def test_in_progress_badge_clears_persisted_grace_clock(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [{"title": "Reviewer", "pinned": False, "badge": "in_progress"}]
        client = self._client(drv)
        client.setup()
        tid = "20261128-120001-grace01"
        record = self._record(tid)
        old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        record.update({"idleSince": old, "stableSince": old, "lastReplyHash": "deadbeef"})
        gd.atomic_write_json(client.task_file(tid), record)
        client.check_task_once(record, grace_seconds=0.0)
        saved = client.load_task(tid)
        self.assertIsNone(saved.get("idleSince"))
        self.assertIsNone(saved.get("stableSince"))
        self.assertIsNone(saved.get("lastReplyHash"))

    def test_truncated_ax_tree_never_completes_on_a_stale_prefix(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261128-120002-trunc1"
        record = self._record(tid)
        gd.atomic_write_json(client.task_file(tid), record)
        original = drv.poll_conversation

        def truncated_poll(pid: int) -> dict:
            info = original(pid)
            info["truncated"] = True
            return info

        drv.poll_conversation = truncated_poll  # type: ignore[assignment]
        saved = client.check_task_once(record, grace_seconds=0.0)
        self.assertNotEqual(saved["status"], "completed")
        self.assertEqual(saved.get("lastLookupError"), "ax_tree_truncated")

    def test_create_dedupes_with_current_title_when_sidebar_is_hidden(self) -> None:
        """R2-2: a live window title used to make the Chats-menu fallback dead code."""
        drv = FakeAXDriver()
        drv.conversations = []
        drv.active_title = "Other Chat"
        drv.menubar_titles = ["Reviewer"]
        client = self._client(drv)
        client.dispatch_task("Reviewer", "hello", create_if_missing=True)
        self.assertFalse(getattr(drv, "prepared", None), "must reuse the existing chat")
        self.assertTrue(drv.submitted)

    def test_truncated_empty_reply_records_ax_tree_truncated(self) -> None:
        """R2-4: truncation is what empties the reply in a long chat; it must be reported."""
        drv = FakeAXDriver()
        drv.poll_states = {
            "Reviewer": [
                {
                    "has_window": True,
                    "window_title": "Reviewer",
                    "busy": False,
                    "confirmation_card": None,
                    "has_copy_button": True,
                    "chunks": [],
                    "text": "",
                    "truncated": True,
                }
            ]
        }
        client = self._client(drv)
        client.setup()
        tid = "20261128-120003-trunc2"
        record = self._record(tid)
        gd.atomic_write_json(client.task_file(tid), record)
        saved = client.check_task_once(record, grace_seconds=0.0)
        self.assertEqual(saved.get("lastLookupError"), "ax_tree_truncated")

    def test_save_alias_never_records_placeholder_titles(self) -> None:
        """R2-6: "New chat" is shared by every empty conversation."""
        client = self._client()
        client.setup()
        client.save_alias("My Task", "新对话")
        client.save_alias("My Task", "New chat")
        self.assertEqual(client.aliases(), {})

    def test_save_alias_refuses_to_clobber_an_unreadable_table(self) -> None:
        """R2-11: a read failure must not rewrite aliases.json as a one-entry table."""
        client = self._client()
        client.setup()
        path = client.state_dir / "aliases.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(gd.GeminiCLIError):
            client.save_alias("A", "B")
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_create_uses_menubar_when_sidebar_is_hidden(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = []
        drv.active_title = ""
        drv.menubar_titles = ["Reviewer"]
        client = self._client(drv)
        client.dispatch_task("Reviewer", "hello", create_if_missing=True)
        self.assertFalse(getattr(drv, "prepared", None), "must not create a duplicate chat")
        self.assertTrue(drv.submitted)
        self.assertEqual(drv.submitted[0][0], "Reviewer")

    def test_fresh_chat_aborts_when_another_process_switches_away(self) -> None:
        class SwitchingDriver(FakeAXDriver):
            def poll_conversation(self, pid: int) -> dict:
                if getattr(self, "prepared", None):
                    self.active_title = "Research"  # another process switched the window
                return super().poll_conversation(pid)

        drv = SwitchingDriver()
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.dispatch_task("Brand New", "hello", create_if_missing=True)
        self.assertEqual(ctx.exception.code, "fresh_chat_lost")
        self.assertFalse(drv.submitted, "a stale fresh_chat must never send into another chat")


class TestDefaultWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.ws = self.state / "ws"
        self.ws.mkdir()
        (self.state / "config.json").write_text(
            json.dumps({"schemaVersion": 1, "defaultWorkspace": str(self.ws)}), encoding="utf-8"
        )
        self.client = gd.GeminiDesktopClient(state_dir=self.state)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_workspace_wins(self) -> None:
        self.assertEqual(self.client.resolve_workspace("/x", False), ("/x", True))

    def test_default_workspace_used_when_omitted(self) -> None:
        self.assertEqual(self.client.resolve_workspace(None, False), (str(self.ws), False))

    def test_missing_default_workspace_is_skipped_with_a_warning(self) -> None:
        gd.atomic_write_json(
            self.state / "config.json",
            {"schemaVersion": 1, "defaultWorkspace": str(self.state / "gone")},
        )
        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            self.assertEqual(self.client.resolve_workspace(None, False), (None, False))
        self.assertIn("defaultWorkspace", err.getvalue())

    def test_no_workspace_opts_out(self) -> None:
        self.assertEqual(self.client.resolve_workspace(None, True), (None, False))




class _PressStub(gd.gemini_ax.MacOSAXBridge):
    """Minimal bridge double for the result-based press helpers; no ctypes involved."""

    def __init__(self, titles: list[str | None], rc: int = -25205) -> None:
        self.titles = list(titles)
        self.rc = rc
        self.presses = 0
        self.send_buttons: list[int] = []
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def get_window_title(self, pid: int) -> str | None:
        if not self.titles:
            return None
        if len(self.titles) > 1:
            return self.titles.pop(0)
        return self.titles[0]

    def perform_action(self, el: int, action: str) -> int:
        self.presses += 1
        return self.rc

    def _find_element(self, *args, **kwargs):  # type: ignore[override]
        return self.send_buttons.pop(0) if self.send_buttons else None


class _NewChatStub(gd.gemini_ax.MacOSAXBridge):
    """press_new_chat double: toolbar button and menu item are distinguishable by root id."""

    def __init__(self, button_result: str | None, menu_result: str | None, rc: int = -25204) -> None:
        self.title = "Old chat"
        self.button_result = button_result
        self.menu_result = menu_result
        self.rc = rc
        self.presses: list[int] = []
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _find_element(self, root, pred, **kwargs):  # type: ignore[override]
        if root == 2:
            return 3
        if root == 5:
            return 10
        return None

    def _get_bool(self, el, name, default=True):  # type: ignore[override]
        return True

    def _copy_attr(self, el, name):  # type: ignore[override]
        return 5 if name == "AXMenuBar" else 0

    def _assert_safe_to_show_window(self, pid):  # type: ignore[override]
        return True, ""

    def perform_action(self, el: int, action: str) -> int:
        self.presses.append(el)
        if el == 3 and self.button_result:
            self.title = self.button_result
        if el == 10 and self.menu_result:
            self.title = self.menu_result
        return self.rc

    def get_window_title(self, pid: int) -> str:
        return self.title


class TestResultBasedPress(unittest.TestCase):
    """Neon R3: SwiftUI presses report -25205/-25204 while still working; judge by the UI."""

    def test_nonzero_return_code_with_title_change_is_success(self) -> None:
        bridge = _PressStub(["Old", "Old", "Target"])
        self.assertTrue(bridge._press_and_confirm_title(1, 100, "Target", timeout_s=0.2))
        self.assertEqual(bridge.presses, 1)

    def test_prefix_already_present_before_press_is_not_success(self) -> None:
        bridge = _PressStub(["Shared prefix — old chat"])
        self.assertFalse(
            bridge._press_and_confirm_title(
                1, 100, "Shared prefix — target chat", expected_prefix="Shared prefix", timeout_s=0.12
            )
        )

    def test_none_window_title_does_not_crash(self) -> None:
        bridge = _PressStub([None, None, "Target"])
        self.assertTrue(bridge._press_and_confirm_title(1, 100, "Target", timeout_s=0.2))

    def test_normalized_quotes_and_spacing_match(self) -> None:
        bridge = _PressStub(["Other", "“目标 对话”"])
        self.assertTrue(bridge._press_and_confirm_title(1, 100, "目标 对话", timeout_s=0.2))

    def test_send_button_pressed_exactly_once_despite_nonzero_rc(self) -> None:
        bridge = _PressStub([], rc=-25205)
        bridge.send_buttons = [7]
        self.assertTrue(bridge._press_send_button(200, timeout_s=0.1))
        self.assertEqual(bridge.presses, 1)

    def test_send_button_absent_is_reported(self) -> None:
        bridge = _PressStub([], rc=0)
        self.assertFalse(bridge._press_send_button(200, timeout_s=0.1))
        self.assertEqual(bridge.presses, 0)

    def test_new_chat_button_decision_uses_the_title_not_the_return_code(self) -> None:
        bridge = _NewChatStub(button_result="New chat", menu_result=None)
        self.assertTrue(bridge.press_new_chat(1, timeout_s=0.3))
        self.assertEqual(bridge.presses, [3])

    def test_new_chat_falls_back_to_menu_only_when_button_did_nothing(self) -> None:
        bridge = _NewChatStub(button_result=None, menu_result="新对话")
        self.assertTrue(bridge.press_new_chat(1, timeout_s=0.3))
        self.assertEqual(bridge.presses, [3, 10])

    def test_no_press_is_gated_by_ax_return_code(self) -> None:
        src = (REPO_DIR / "gemini_ax.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"perform_action\([^\n]*\)\s*(?:==|!=)\s*0", src))


class _PollStub(gd.gemini_ax.MacOSAXBridge):
    """poll_conversation double: a fixed node list with per-node attributes."""

    def __init__(self, win_title: str, nodes: list[tuple[int, str]], attrs: dict) -> None:
        self.win_title = win_title
        self.nodes = nodes
        self.attrs = dict(attrs)
        self.attrs[(2, "AXTitle")] = win_title
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _get_str(self, el, name):  # type: ignore[override]
        return self.attrs.get((el, name), "")

    def _walk(self, root, visitor, **kwargs):  # type: ignore[override]
        for el, role in self.nodes:
            visitor(el, role)
        return False

    def _is_thinking_summary_heading(self, el, ident):  # type: ignore[override]
        return False


class TestPollConversationRegressions(unittest.TestCase):
    """Neon R3 blockers: quoted generation banners and greeting gating inside poll_conversation."""

    def test_long_reply_quoting_the_generation_banner_is_not_busy(self) -> None:
        text = "审查结论。" * 300 + " 正文引用了 正在生成回答 这个短语。"
        bridge = _PollStub("Named chat", [(10, "AXStaticText")], {(10, "AXValue"): text})
        poll = bridge.poll_conversation(1)
        self.assertFalse(poll["busy"])
        self.assertIn("正在生成回答", poll["text"])

    def test_short_status_node_still_marks_busy(self) -> None:
        bridge = _PollStub("Named chat", [(12, "AXGroup")], {(12, "AXValue"): "正在生成回答"})
        self.assertTrue(bridge.poll_conversation(1)["busy"])

    def test_greeting_is_filtered_only_in_an_untitled_chat(self) -> None:
        greeting = "你好，想聊点什么？"
        empty = _PollStub("新对话", [(11, "AXStaticText")], {(11, "AXValue"): greeting})
        self.assertEqual(empty.poll_conversation(1)["text"], "")
        named = _PollStub("正式对话", [(11, "AXStaticText")], {(11, "AXValue"): greeting})
        self.assertEqual(named.poll_conversation(1)["text"], greeting)


class TestQuotedSentinelAndReconcile(unittest.TestCase):
    """Neon R3: quoted sentinels must not truncate replies; stale records get a cleanup path."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.addCleanup(self.tmp.cleanup)

    def _client(self) -> "gd.GeminiDesktopClient":
        return gd.GeminiDesktopClient(state_dir=self.state_dir, ax_driver=FakeAXDriver())

    def test_reply_quoting_another_tasks_sentinel_is_not_truncated(self) -> None:
        tid = "20261128-100000-aaaaaa"
        start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        foreign = "[[GEMINI_CLI_DONE:20261120-101010-bbbbbb]]"
        chunks = [start, "第一段结论", f"审查材料里引用了 {foreign} 作为格式示例", "第二段建议", done]
        has, reply = gd.extract_gemini_reply("", tid, current_chunks=chunks)
        self.assertTrue(has)
        self.assertIn("第一段结论", reply)
        self.assertIn("第二段建议", reply)

    def _write_record(self, tid: str, *, status: str, updated_at: str, lookup_error: str | None = None) -> None:
        client = self._client()
        client.setup()
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Some chat",
            "requestedChat": "Some chat",
            "status": status,
            "replyMode": "ax",
            "rawMode": True,
            "createdAt": updated_at,
            "updatedAt": updated_at,
            "reply": None,
        }
        if lookup_error:
            rec["lastLookupError"] = lookup_error
        gd.atomic_write_json(client.task_file(tid), rec)

    def test_reconcile_is_dry_run_by_default_then_apply_marks_abandoned(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        fresh = gd.now_iso()
        self._write_record("20261127-000000-aaaaaa", status="in_flight", updated_at=old)
        self._write_record("20261127-000000-bbbbbb", status="in_flight", updated_at=fresh)
        self._write_record("20261127-000000-cccccc", status="completed", updated_at=old)
        client = self._client()

        dry = client.reconcile_tasks(2 * 3600)
        self.assertEqual([e["taskId"] for e in dry], ["20261127-000000-aaaaaa"])
        self.assertEqual(dry[0]["action"], "abandon")
        self.assertEqual(client.load_task("20261127-000000-aaaaaa")["status"], "in_flight")

        applied = client.reconcile_tasks(2 * 3600, apply=True)
        self.assertEqual(applied[0]["action"], "abandon")
        rec = client.load_task("20261127-000000-aaaaaa")
        self.assertEqual(rec["status"], "abandoned")
        self.assertEqual(rec["abandonedReason"], "stale_inactive")
        self.assertEqual(rec["previousStatus"], "in_flight")
        self.assertEqual(client.load_task("20261127-000000-bbbbbb")["status"], "in_flight")
        self.assertEqual(client.load_task("20261127-000000-cccccc")["status"], "completed")
        self.assertEqual(client.reconcile_tasks(2 * 3600), [])
        self.assertEqual(len(client.list_tasks(status="abandoned")), 1)

    def test_reconcile_never_abandons_a_pending_outbox_receipt(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        tid = "20261127-000000-dddddd"
        self._write_record(tid, status="in_flight", updated_at=old, lookup_error="conversation_not_found")
        client = self._client()
        (self.state_dir / "outbox" / f"{tid}.json").write_text("{}", encoding="utf-8")

        entries = client.reconcile_tasks(2 * 3600, apply=True)
        self.assertEqual(entries[0]["action"], "skip")
        self.assertEqual(entries[0]["reason"], "outbox_pending")
        self.assertEqual(client.load_task(tid)["status"], "in_flight")


class _OpenStub(gd.gemini_ax.MacOSAXBridge):
    """open_conversation double: sidebar and Chats-menu routes are directly observable."""

    def __init__(
        self,
        *,
        has_sidebar: bool,
        rows: list[str] | None = None,
        menu_ok: bool = True,
        after_title: str = "",
        initial_title: str = "Some other chat",
        row_id_base: int = 100,
        menu_title: str | None = None,
        search_result: str = "",
    ) -> None:
        self.has_sidebar = has_sidebar
        self.row_id_base = row_id_base
        self.menu_title = menu_title
        self.search_result = search_result
        self.initial_title = initial_title
        self.rows = rows or []
        self.menu_ok = menu_ok
        self.after_title = after_title
        self.pressed = False
        self.pressed_els: list[int] = []
        self.menu_calls = 0
        self.search_calls = 0
        self.cf = types.SimpleNamespace(
            CFRelease=lambda ref: None,
            CFArrayGetTypeID=lambda: 7,
            CFGetTypeID=lambda ref: 7,
        )

    def is_hidden(self, pid: int) -> bool:  # type: ignore[override]
        return False

    def has_usable_main_window(self, pid: int) -> bool:  # type: ignore[override]
        return True

    def ensure_main_window_silent(self, pid: int):  # type: ignore[override]
        return True, False

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _assert_safe_to_show_window(self, pid: int):  # type: ignore[override]
        return True, "ok"

    def get_window_title(self, pid: int):  # type: ignore[override]
        return self.after_title if self.pressed else self.initial_title

    def _ensure_sidebar_open(self, pid: int, win: int):  # type: ignore[override]
        return 3 if self.has_sidebar else None

    def _iter_sidebar_buttons(self, outline, *, max_items=None, start_row=0, max_rows=None):  # type: ignore[override]
        first = max(0, start_row)
        stop = len(self.rows) if max_rows is None else min(len(self.rows), first + max_rows)
        rows = self.rows[first:stop]
        if max_items is not None:
            rows = rows[:max_items]
        return [(self.row_id_base + first + i, {"title": row}) for i, row in enumerate(rows)]

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        self.pressed = True
        self.pressed_els.append(el)
        return -25205

    def _open_via_menubar(self, app_el: int, pid: int, target_title: str) -> str:  # type: ignore[override]
        self.menu_calls += 1
        if self.menu_ok:
            self.pressed = True
            self.after_title = self.menu_title or target_title
            return "menubar"
        return ""

    def _open_via_search(self, app_el: int, pid: int, win: int, target_title: str) -> str:  # type: ignore[override]
        self.search_calls += 1
        return self.search_result


class TestR4OpenRoutes(unittest.TestCase):
    """R4-1/R4-7: shallow alias candidates must still reach the Chats menu; truncation is a prefix."""

    def test_task_mode_shallow_candidate_uses_the_chats_menu(self) -> None:
        bridge = _OpenStub(has_sidebar=False, menu_ok=True)
        ok, method = bridge.open_conversation(1, "Auto Title", deep=False)
        self.assertTrue(ok)
        self.assertEqual(method, "menubar")
        self.assertEqual(bridge.menu_calls, 1)
        self.assertEqual(bridge.search_calls, 0)

    def test_search_overlay_stays_deep_only(self) -> None:
        shallow = _OpenStub(has_sidebar=False, menu_ok=False)
        ok, reason = shallow.open_conversation(1, "Ghost", deep=False)
        self.assertFalse(ok)
        self.assertEqual(shallow.search_calls, 0)
        deep = _OpenStub(has_sidebar=False, menu_ok=False)
        ok, reason = deep.open_conversation(1, "Ghost", deep=True)
        self.assertFalse(ok)
        self.assertEqual(deep.search_calls, 1)

    def test_truncated_target_is_opened_and_verified_by_prefix(self) -> None:
        truncated = "A very long conversation title…"
        bridge = _OpenStub(
            has_sidebar=True,
            rows=[truncated],
            menu_ok=False,
            after_title="A very long conversation title that continues here",
        )
        ok, method = bridge.open_conversation(1, truncated, deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "sidebar_ellipsis")


class TestR4ReplyAndTaskRecords(_StateTestCase):
    """R4-4/R4-9/R4-10: reply extraction, task-record symlinks and shrinking transcripts."""

    def test_baseline_anchor_does_not_cut_a_reused_heading(self) -> None:
        tid = "20261128-150000-aaaaaa"
        start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        chunks = [
            "Old intro",
            f"{start}\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\nhi",
            "## Summary",
            "Intro paragraph of new answer",
            "Only tail survives",
            done,
        ]
        has, reply = gd.extract_gemini_reply(
            "", tid, baseline_chunks=["Old intro", "## Summary"], current_chunks=chunks
        )
        self.assertTrue(has)
        self.assertIn("## Summary", reply)
        self.assertIn("Intro paragraph of new answer", reply)
        self.assertIn("Only tail survives", reply)

    def test_reply_quoting_the_start_marker_is_kept(self) -> None:
        tid = "20261128-150000-bbbbbb"
        start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        chunks = [
            f"{start}\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\nhi",
            "回答开始。",
            f"正文引用了 {start} 这个标记。",
            start,
            "回答结束。",
            done,
        ]
        has, reply = gd.extract_gemini_reply("", tid, current_chunks=chunks)
        self.assertTrue(has)
        self.assertIn("回答开始", reply)
        self.assertIn("回答结束", reply)

    def test_text_after_the_done_sentinel_is_not_part_of_the_reply(self) -> None:
        tid = "20261128-150000-eeeeee"
        start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        chunks = [
            f"{start}\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\nhi",
            f"OK\n{done}",
            "info",
        ]
        has, reply = gd.extract_gemini_reply("", tid, current_chunks=chunks)
        self.assertTrue(has)
        self.assertEqual(reply, "OK")

    def test_task_record_symlink_is_reported_not_crashed(self) -> None:
        client = self._client()
        client.setup()
        tasks = self.state_dir / "tasks"
        (tasks / "20260101-000000-aaaaaa.json").symlink_to(tasks / "missing.json")
        self.assertEqual(client.list_tasks(), [])
        with self.assertRaises(gd.GeminiCLIError):
            client.load_task("20260101-000000-aaaaaa")

    def test_shrunk_transcript_with_visible_echo_keeps_checking(self) -> None:
        drv = FakeAXDriver()
        tid = "20261128-150000-cccccc"
        start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        drv.active_title = "Reviewer"
        drv.poll_states["Reviewer"] = [
            {
                "has_window": True,
                "window_title": "Reviewer",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [f"{start}\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\nhi", "new answer"],
                "text": f"{start} new answer",
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Reviewer",
            "requestedChat": "Reviewer",
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "sentMessage": "hi",
            "baselineTextLen": 5000,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertNotEqual(out.get("status"), "completed")
        self.assertTrue(out.get("lastReplyHash"), "the stability window must start despite the shorter transcript")


class TestR4NeedsAttentionResume(unittest.TestCase):
    def test_wait_after_confirming_completes_instead_of_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            drv = FakeAXDriver()
            drv.active_title = "Reviewer"
            tid = "20261128-150000-dddddd"
            start = f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
            done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
            drv.poll_states["Reviewer"] = [
                {
                    "has_window": True,
                    "window_title": "Reviewer",
                    "busy": False,
                    "confirmation_card": None,
                    "has_copy_button": True,
                    "chunks": [f"{start}\n[CLI Auto-Dispatch] taskId={tid}\n--- TASK ---\nhi", "ok", done],
                    "text": f"{start}\nok\n{done}",
                    "truncated": False,
                }
            ]
            client = gd.GeminiDesktopClient(state_dir=state_dir, ax_driver=drv)
            client.setup()
            rec = {
                "schemaVersion": 1,
                "taskId": tid,
                "chat": "Reviewer",
                "requestedChat": "Reviewer",
                "status": "needs_attention",
                "confirmationCard": "ActionCardRemyConfirmationCard",
                "replyMode": "ax",
                "rawMode": False,
                "sentMessage": "hi",
                "baselineTextLen": 0,
                "baselineChunks": [],
                "createdAt": gd.now_iso(),
                "updatedAt": gd.now_iso(),
                "reply": None,
            }
            gd.atomic_write_json(client.task_file(tid), rec)
            code, res = client.wait_for_task(
                tid, timeout=5.0, poll_interval=0.05, grace_seconds=0.3
            )
            self.assertEqual(code, 0, res)
            self.assertEqual(res.get("status"), "completed")
            self.assertEqual(res.get("reply"), "ok")


class TestR4CreateDedupe(unittest.TestCase):
    def test_truncated_sidebar_title_prevents_duplicate_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            drv = FakeAXDriver()
            truncated = "A very long conversation title…"
            full = "A very long conversation title that continues"
            drv.conversations = [{"title": truncated, "pinned": False, "badge": None}]
            drv.active_title = truncated
            client = gd.GeminiDesktopClient(state_dir=state_dir, ax_driver=drv)
            client.setup()
            with patch.object(
                client, "_open_any_title", return_value=(True, truncated, "sidebar_ellipsis")
            ):
                record = client.dispatch_task(full, "hello", create_if_missing=True)
            self.assertFalse(getattr(drv, "prepared", []), "an ellipsized existing chat must not be recreated")
            self.assertTrue(drv.submitted)
            self.assertEqual(record["chat"], truncated)


class _HiddenClosedDriver(FakeAXDriver):
    def is_hidden(self, pid: int) -> bool:
        return True

    def has_usable_main_window(self, pid: int) -> bool:
        return False

    def ensure_main_window_silent(self, pid: int) -> tuple[bool, bool]:
        raise AssertionError("a hidden app without a window must not be restored")


class _MenuStub(gd.gemini_ax.MacOSAXBridge):
    """Chats-menu double for truncated-title lookup."""

    def __init__(self, titles: str | list[str]) -> None:
        self.titles = [titles] if isinstance(titles, str) else list(titles)
        self.full_title = self.titles[0] if self.titles else ""
        self.pressed = False
        self.cf = types.SimpleNamespace(
            CFRelease=lambda ref: None, CFRetain=lambda ref: None
        )

    def _copy_attr(self, el, name):  # type: ignore[override]
        return 5 if name == "AXMenuBar" else 0

    def _find_element(self, root, pred, **kwargs):  # type: ignore[override]
        if root == 5:
            return 6
        if root == 6:
            return 7
        return None

    def _get_str(self, el, name):  # type: ignore[override]
        if name != "AXTitle" or el < 100 or el - 100 >= len(self.titles):
            return ""
        return self.titles[el - 100]

    def _walk(self, root, visitor, **kwargs):  # type: ignore[override]
        for idx in range(len(self.titles)):
            visitor(100 + idx, "AXMenuItem")
        return False

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        self.pressed = True
        return -25204

    def get_window_title(self, pid: int):  # type: ignore[override]
        return self.full_title if self.pressed else "Other chat"


class TestR5Regressions(_StateTestCase):
    """Guards for the fifth independent review: record size, ellipsis matching, hidden window."""

    def test_task_record_larger_than_receipt_limit_is_readable(self) -> None:
        client = self._client()
        client.setup()
        tid = "20260101-000000-aaaaaa"
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Long chat",
            "status": "in_flight",
            "baselineChunks": ["x" * 300_000],
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        loaded = client.load_task(tid)
        self.assertEqual(len(loaded["baselineChunks"][0]), 300_000)

    def test_baseline_clipping_keeps_only_the_tail(self) -> None:
        chunks = ["a" * 400_000, "tail", *["c" * 10 for _ in range(10)]]
        clipped = gd.clip_baseline_chunks(chunks, max_bytes=1000)
        self.assertLessEqual(len(clipped), 8)
        self.assertEqual(clipped[-1], chunks[-1])
        self.assertNotIn("a" * 400_000, clipped)

    def test_ellipsis_matching_works_both_ways_but_needs_an_ellipsis(self) -> None:
        m = gd.gemini_ax.titles_match
        self.assertTrue(m("A very long conversation title", "A very long…"))
        self.assertTrue(m("A very long…", "A very long conversation title"))
        self.assertFalse(m("Project Alpha v2", "Project Alpha"))

    def test_open_chat_refuses_hidden_windowless_app_without_restoring(self) -> None:
        client = self._client(_HiddenClosedDriver())
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.open_chat("Reviewer")
        self.assertEqual(ctx.exception.code, "app_hidden")

    def test_poll_records_app_hidden_without_restoring_the_window(self) -> None:
        client = self._client(_HiddenClosedDriver())
        client.setup()
        rec = {
            "schemaVersion": 1,
            "taskId": "20260101-000000-bbbbbb",
            "chat": "Reviewer",
            "requestedChat": "Reviewer",
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("lastLookupError"), "app_hidden")

    def test_explicit_workspace_on_hidden_app_fails_instead_of_sending_without_it(self) -> None:
        ws = Path(self.tmp.name) / "ws"
        ws.mkdir()
        drv = FakeAXDriver()
        drv.hidden = True
        drv.active_title = "Reviewer"
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.dispatch_task(
                "Reviewer",
                "hello",
                workspace=str(ws),
                workspace_required=True,
            )
        self.assertEqual(ctx.exception.code, "workspace_attach_failed")
        self.assertEqual(drv.submitted, [])

    def test_atomic_write_failure_is_a_cli_error(self) -> None:
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("x", encoding="utf-8")
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            gd.atomic_write_bytes(blocker / "out.txt", b"payload")
        self.assertEqual(ctx.exception.code, "write_failed")

    def test_on_done_timeout_is_reported_not_raised(self) -> None:
        client = self._client()
        with patch.object(
            gd.subprocess, "run", side_effect=gd.subprocess.TimeoutExpired("cmd", 60)
        ):
            res = client._run_on_done("sleep 61", {"taskId": "t"})
        self.assertEqual(res["exitCode"], 124)

    def test_clear_default_survives_unavailable_gui(self) -> None:
        client = self._client()
        client.update_config({"defaultModel": "Neon"})
        out = io.StringIO()
        args = type(
            "Args", (), {"clear_default": True, "set_default": False, "name": None,
                         "direction": "next", "json": True}
        )()
        with patch.object(client, "current_model", side_effect=gd.GeminiCLIError("screen_locked", "locked")),                 patch("sys.stdout", out):
            code = gd.cmd_model(client, args)
        self.assertEqual(code, 0)
        self.assertIsNone(client.config().get("defaultModel"))
        self.assertIn("screen_locked", out.getvalue())

    def test_set_default_without_a_name_is_rejected(self) -> None:
        client = self._client()
        args = type(
            "Args", (), {"clear_default": False, "set_default": True, "name": None,
                         "direction": "next", "json": True}
        )()
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            gd.cmd_model(client, args)
        self.assertEqual(ctx.exception.code, "model_name_required")

    def test_chats_menu_accepts_a_truncated_target(self) -> None:
        full = "A very long conversation title that continues"
        bridge = _MenuStub(full)
        self.assertEqual(
            bridge._open_via_menubar(1, 2, "A very long conversation title…"), "menubar"
        )


class _PrepareOrderStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def is_hidden(self, pid: int) -> bool:  # type: ignore[override]
        return False

    def ensure_main_window_silent(self, pid: int):  # type: ignore[override]
        self.calls.append("ensure")
        return True, False

    def _assert_safe_to_show_window(self, pid: int):  # type: ignore[override]
        self.calls.append("assert")
        return True, "ok"

    def press_new_chat(self, pid: int, timeout_s: float = 2.0, allow_menu: bool = True) -> bool:  # type: ignore[override]
        self.calls.append("new_chat")
        return True

    def ensure_task_mode(self, pid: int, timeout_s: float = 1.5) -> bool:  # type: ignore[override]
        self.calls.append("task_mode")
        return True


class TestR6Regressions(_StateTestCase):
    def test_truncated_title_opened_from_the_chats_menu_passes_verification(self) -> None:
        full = "A very long conversation title that continues"
        bridge = _OpenStub(has_sidebar=False, menu_ok=True, menu_title=full)
        ok, method = bridge.open_conversation(1, "A very long conversation title…", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "menubar")
        self.assertTrue(
            gd.gemini_ax.titles_match(
                "A very long conversation title…", full
            )
        )

    def test_truncated_title_for_the_already_open_chat_is_recognized(self) -> None:
        full = "A very long conversation title that continues"
        bridge = _OpenStub(has_sidebar=True, initial_title=full)
        ok, method = bridge.open_conversation(1, "A very long conversation title…", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "already_open_ellipsis")

    def test_alias_save_failure_does_not_abort_a_created_task(self) -> None:
        client = self._client()
        client.setup()
        (self.state_dir / "aliases.json").write_text("{broken", encoding="utf-8")
        record = client.dispatch_task("Brand New", "hello", create_if_missing=True)
        self.assertTrue(record.get("taskId"))
        self.assertTrue(client.load_task(record["taskId"]))

    def test_wait_for_task_picks_up_a_completion_written_by_another_process(self) -> None:
        tid = "20261128-160000-aaaaaa"
        client = self._client()
        client.setup()
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Reviewer",
            "requestedChat": "Reviewer",
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        other = self._client()

        class CompletingDriver(FakeAXDriver):
            done = False

            def poll_conversation(self, pid: int) -> dict:
                if not self.done:
                    self.done = True
                    other.update_task(
                        tid,
                        {
                            "status": "completed",
                            "channel": "outbox_json",
                            "reply": "from another process",
                            "completedAt": gd.now_iso(),
                            "updatedAt": gd.now_iso(),
                        },
                    )
                return super().poll_conversation(pid)

        drv = CompletingDriver()
        drv.active_title = "Reviewer"
        client = self._client(drv)
        started = time.monotonic()
        code, res = client.wait_for_task(
            tid, timeout=10.0, poll_interval=0.05, grace_seconds=0.0
        )
        self.assertLess(time.monotonic() - started, 4.0, "must not wait for the deadline")
        self.assertEqual(code, 0, res)
        self.assertEqual(res.get("reply"), "from another process")

    def test_fresh_create_uses_the_requested_title_not_a_stale_alias(self) -> None:
        client = self._client()
        client.setup()
        gd.atomic_write_json(
            self.state_dir / "aliases.json",
            {"My Review": ["Old Deleted Auto Title"]},
        )
        drv = FakeAXDriver()
        drv.active_title = "Some other chat"
        client = self._client(drv)
        client.dispatch_task("My Review", "hello", create_if_missing=True)
        prompt = drv.submitted[0][1]
        self.assertTrue(prompt.startswith("My Review\n"), prompt[:60])
        self.assertNotIn("Old Deleted Auto Title", prompt.split("--- TASK ---")[0])

    def test_truncated_sidebar_row_does_not_override_the_open_chat_state(self) -> None:
        full = "A very long conversation title that continues"
        truncated = "A very long conversation title…"
        drv = FakeAXDriver()
        drv.conversations = [{"title": truncated, "pinned": False, "badge": "in_progress"}]
        # The full title is what the open chat shows; the sidebar row is its truncated form.
        drv.active_title = full
        client = self._client(drv)
        client.setup()
        rec = {
            "schemaVersion": 1,
            "taskId": "20261128-160000-bbbbbb",
            "chat": full,
            "requestedChat": full,
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "in_flight")
        self.assertIsNone(out.get("lastLookupError"))
        self.assertEqual(drv.active_title, full)

    def test_prepare_restores_a_visible_closed_window_before_the_preflight(self) -> None:
        bridge = _PrepareOrderStub()
        ok, reason = bridge.prepare_new_task_conversation(4242)
        self.assertTrue(ok, reason)
        self.assertEqual(bridge.calls, ["ensure", "assert", "new_chat", "task_mode"])


class _RenameFallbackDriver(FakeAXDriver):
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
        self.conversations.append({"title": "Auto Title", "pinned": False, "badge": None})
        self.active_title = "Auto Title"
        return True, "Auto Title", "auto_titled"


class TestR7Regressions(_StateTestCase):

    def test_ellipsized_rows_are_only_pressed_when_unique_and_never_before_exact(self) -> None:
        full = "Very long conversation title that continues"
        truncated = "Very long conversation title…"
        ambiguous = _OpenStub(
            has_sidebar=True,
            rows=[truncated, truncated],
            menu_ok=False,
            after_title=full,
        )
        ambiguous.open_conversation(1, full, deep=True)
        self.assertFalse(ambiguous.pressed, "two truncated rows must not be guessed between")

        preempt = _OpenStub(
            has_sidebar=True,
            rows=["Exact Targ…", "Exact Target"],
            menu_ok=False,
            after_title="Exact Target",
        )
        ok, method = preempt.open_conversation(1, "Exact Target", deep=True)
        self.assertTrue(ok)
        self.assertEqual(preempt.pressed_els, [101], "the exact row must be pressed, not the ellipsized one")

    def test_concurrent_create_fallback_probes_several_recent_titles(self) -> None:
        tid = "20261128-170000-aaaaaa"
        renamed = "Task One Renamed"
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": "Task Two", "pinned": False, "badge": None},
            {"title": renamed, "pinned": False, "badge": None},
        ]
        drv.active_title = "Other chat"
        drv.poll_states["Task Two"] = [{
            "has_window": True, "window_title": "Task Two", "busy": False,
            "confirmation_card": None, "has_copy_button": True,
            "chunks": ["unrelated"], "text": "unrelated", "truncated": False,
        }]
        drv.poll_states[renamed] = [{
            "has_window": True, "window_title": renamed, "busy": True,
            "confirmation_card": None, "has_copy_button": True,
            "chunks": [f"[[GEMINI_CLI_START:{tid}]]"],
            "text": f"[[GEMINI_CLI_START:{tid}]]", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        rec = self._record(tid, "Old Recorded Title")
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertIsNone(out.get("lastLookupError"))
        self.assertEqual(out.get("chat"), renamed)
        self.assertEqual(drv.active_title, renamed)

    def test_task_mode_fallback_uses_the_chats_menu(self) -> None:
        tid = "20261128-170000-bbbbbb"
        renamed = "Task One Renamed"
        drv = FakeAXDriver()
        drv.conversations = []
        drv.menubar_titles = [renamed]
        drv.active_title = "Other chat"
        drv.poll_states[renamed] = [{
            "has_window": True, "window_title": renamed, "busy": True,
            "confirmation_card": None, "has_copy_button": True,
            "chunks": [f"[[GEMINI_CLI_START:{tid}]]"],
            "text": f"[[GEMINI_CLI_START:{tid}]]", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        out = client.check_task_once(self._record(tid, "Old Recorded Title"), grace_seconds=0.0)
        self.assertIsNone(out.get("lastLookupError"))
        self.assertEqual(drv.active_title, renamed)

    def test_short_historical_node_mentioning_the_banner_is_not_busy(self) -> None:
        bridge = _PollStub("Named chat", [(10, "AXStaticText")], {(10, "AXValue"): "正在生成回答 状态检查"})
        self.assertFalse(bridge.poll_conversation(1)["busy"])
        exact = _PollStub("Named chat", [(10, "AXStaticText")], {(10, "AXValue"): "正在生成回答"})
        self.assertTrue(exact.poll_conversation(1)["busy"])

    def test_atomic_write_handles_short_writes(self) -> None:
        path = Path(self.tmp.name) / "payload.bin"
        real_write = gd.os.write

        def partial_write(fd: int, data) -> int:
            return real_write(fd, bytes(data)[:3])

        with patch.object(gd.os, "write", side_effect=partial_write):
            gd.atomic_write_bytes(path, b"hello world")
        self.assertEqual(path.read_bytes(), b"hello world")

    def test_degraded_rename_still_saves_the_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drv = _RenameFallbackDriver()
            client = gd.GeminiDesktopClient(state_dir=Path(tmp) / "state", ax_driver=drv)
            res = client.create_chat("Requested Title", rename=True, wait_for_reply=False)
            self.assertEqual(res["chat"], "Auto Title")
            self.assertEqual(client.aliases().get("Requested Title"), ["Auto Title"])

    def test_raw_mode_short_new_reply_starts_the_stability_window(self) -> None:
        drv = FakeAXDriver()
        tid = "20261128-170000-cccccc"
        drv.active_title = "Reviewer"
        drv.poll_states["Reviewer"] = [{
            "has_window": True, "window_title": "Reviewer", "busy": False,
            "confirmation_card": None, "has_copy_button": True,
            "chunks": ["hi", "2"], "text": "hi2", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        rec = self._record(tid, "Reviewer")
        rec.update({"rawMode": True, "sentMessage": "hi", "baselineTextLen": 5000})
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertTrue(out.get("lastReplyHash"), "a short raw reply must reach the stability window")

    def test_update_task_guard_blocks_a_stale_abandon(self) -> None:
        client = self._client()
        client.setup()
        tid = "20261128-170000-dddddd"
        gd.atomic_write_json(client.task_file(tid), self._record(tid, "Reviewer"))
        out = client.update_task(
            tid, {"status": "abandoned"}, guard=lambda current: False
        )
        self.assertEqual(out.get("status"), "in_flight")
        self.assertEqual(client.load_task(tid).get("status"), "in_flight")

    def test_second_completion_cannot_overwrite_the_first(self) -> None:
        client = self._client()
        client.setup()
        tid = "20261128-170000-ffffff"
        gd.atomic_write_json(
            client.task_file(tid),
            self._record(
                tid,
                "Reviewer",
                status="completed",
                channel="outbox_json",
                reply="first reply",
                completedAt=gd.now_iso(),
            ),
        )
        out = client.update_task(
            tid,
            {
                "status": "completed",
                "channel": "ax_sentinel",
                "reply": "second reply",
                "updatedAt": gd.now_iso(),
            },
        )
        self.assertEqual(out.get("channel"), "outbox_json")
        self.assertEqual(out.get("reply"), "first reply")
        self.assertEqual(client.load_task(tid).get("channel"), "outbox_json")
        self.assertEqual(client.load_task(tid).get("reply"), "first reply")

    def test_single_poll_json_exposes_confirmation_card(self) -> None:
        drv = FakeAXDriver()
        tid = "20261128-170000-eeeeee"
        drv.active_title = "Reviewer"
        drv.poll_states["Reviewer"] = [{
            "has_window": True, "window_title": "Reviewer", "busy": False,
            "confirmation_card": "ActionCardRemyConfirmationCard",
            "has_copy_button": False, "chunks": [], "text": "", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        gd.atomic_write_json(client.task_file(tid), self._record(tid, "Reviewer"))
        out = io.StringIO()
        args = type("Args", (), {
            "task_id": tid, "wait": False, "json": True, "grace": 2.0,
            "max_bytes": gd.DEFAULT_MAX_MESSAGE_BYTES,
            "max_lines": gd.DEFAULT_MAX_MESSAGE_LINES,
            "out": None, "on_done": None, "wait_attention": False,
        })()
        with patch("sys.stdout", out):
            code = gd.cmd_poll(client, args)
        self.assertEqual(code, gd.EXIT_NEEDS_ATTENTION)
        self.assertIn('"confirmationCard": "ActionCardRemyConfirmationCard"', out.getvalue())


class _ChipStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self, nodes: list[tuple[int, str]], attrs: dict, texts: dict) -> None:
        self.nodes = nodes
        self.attrs = attrs
        self.texts = texts
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def _walk(self, root, visitor, **kwargs):  # type: ignore[override]
        for el, role in self.nodes:
            visitor(el, role)
        return False

    def _get_str(self, el, name):  # type: ignore[override]
        return self.attrs.get((el, name), "")

    def _collect_texts(self, el, max_depth=2):  # type: ignore[override]
        return self.texts.get(el, [])


class TestR8Regressions(_StateTestCase):

    def test_chats_menu_does_not_guess_between_shared_prefix_items(self) -> None:
        bridge = _MenuStub(
            ["Very Long Project Audit Round 1", "Very Long Project Audit Round 2"]
        )
        self.assertEqual(
            bridge._open_via_menubar(1, 2, "Very Long Project Audit…"), "ambiguous"
        )
        self.assertFalse(bridge.pressed)

    def test_already_open_ellipsis_refuses_an_ambiguous_target(self) -> None:
        target = "Very Long Project Audit…"
        bridge = _OpenStub(
            has_sidebar=True,
            rows=["Very Long Project Audit Round 1…", "Very Long Project Audit Round 2…"],
            initial_title="Very Long Project Audit Round 1",
        )
        ok, reason = bridge.open_conversation(1, target, deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")

    def test_needs_attention_with_timeout_shorter_than_grace_still_returns_exit_3(self) -> None:
        drv = FakeAXDriver()
        tid = "20261128-180000-aaaaaa"
        drv.active_title = "Reviewer"
        drv.poll_states["Reviewer"] = [{
            "has_window": True, "window_title": "Reviewer", "busy": False,
            "confirmation_card": "ActionCardRemyConfirmationCard",
            "has_copy_button": False, "chunks": [], "text": "", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        rec = self._record(tid)
        rec["status"] = "needs_attention"
        rec["confirmationCard"] = "ActionCardRemyConfirmationCard"
        gd.atomic_write_json(client.task_file(tid), rec)
        code, res = client.wait_for_task(tid, timeout=1.0, poll_interval=0.2, grace_seconds=2.0)
        self.assertEqual(code, gd.EXIT_NEEDS_ATTENTION, res)
        self.assertEqual(client.load_task(tid).get("status"), "needs_attention")

    def test_multiline_titles_still_parse_badges(self) -> None:
        import gemini_ax
        cases = [
            ("“第一行\n第二行”，进行中", "第一行\n第二行", "in_progress"),
            ('"Line 1\nLine 2", In progress', "Line 1\nLine 2", "in_progress"),
            ("第一行\n第二行，进行中", "第一行\n第二行", "in_progress"),
        ]
        for raw, title, badge in cases:
            parsed = gemini_ax.parse_sidebar_row_label(raw)
            self.assertEqual(parsed["title"], title, raw)
            self.assertEqual(parsed["badge"], badge, raw)

    def test_bare_folder_name_in_transcript_is_not_an_attached_chip(self) -> None:
        attrs = {(10, "AXValue"): "project", (10, "AXDescription"): "", (10, "AXTitle"): "", (10, "AXIdentifier"): ""}
        generic = _ChipStub([(10, "AXGroup")], attrs, {})
        self.assertFalse(generic._has_folder_chip(1, "/Users/me/work/project", "project"))
        chip_attrs = {(11, "AXIdentifier"): "folder-chip", (11, "AXDescription"): "", (11, "AXTitle"): "", (11, "AXValue"): ""}
        chip = _ChipStub([(11, "AXGroup")], chip_attrs, {11: ["project"]})
        self.assertTrue(chip._has_folder_chip(1, "/Users/me/work/project", "project"))
        # Live shape: an anonymous button whose description is only the folder name.
        live_attrs = {
            (12, "AXIdentifier"): "",
            (12, "AXDescription"): "project",
            (12, "AXTitle"): "",
            (12, "AXValue"): "",
        }
        live = _ChipStub([(12, "AXButton")], live_attrs, {})
        self.assertTrue(live._has_folder_chip(1, "/Users/me/work/project", "project"))

    def test_lock_symlink_becomes_a_structured_cli_error(self) -> None:
        state = Path(self.tmp.name) / "locked-state"
        state.mkdir()
        (state / ".config.lock").symlink_to(state / "missing.lock")
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = gd.main(
                ["--state-dir", str(state), "model", "--clear-default", "--json"],
                ax_driver=FakeAXDriver(),
            )
        self.assertEqual(code, gd.EXIT_ERROR)
        self.assertIn("lock_unavailable", out.getvalue())

    def test_reconcile_reports_skip_when_the_guarded_write_is_refused(self) -> None:
        client = self._client()
        client.setup()
        tid = "20261128-180000-bbbbbb"
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        rec = self._record(tid)
        rec["updatedAt"] = old
        rec["createdAt"] = old
        gd.atomic_write_json(client.task_file(tid), rec)
        original = client.update_task

        def racing_update(task_id, updates, **kwargs):
            # Another process refreshes the record between our read and the guarded write.
            original(task_id, {"updatedAt": gd.now_iso()})
            return original(task_id, updates, **kwargs)

        with patch.object(client, "update_task", side_effect=racing_update):
            entries = client.reconcile_tasks(2 * 3600, apply=True)
        self.assertEqual(entries[0]["action"], "skip")
        self.assertEqual(entries[0]["reason"], "changed_during_reconcile")
        self.assertEqual(client.load_task(tid).get("status"), "in_flight")

    def test_raw_short_reply_equal_to_a_baseline_substring_is_kept(self) -> None:
        drv = FakeAXDriver()
        tid = "20261128-180000-cccccc"
        drv.active_title = "Reviewer"
        drv.poll_states["Reviewer"] = [{
            "has_window": True, "window_title": "Reviewer", "busy": False,
            "confirmation_card": None, "has_copy_button": True,
            "chunks": ["hi", "OK"], "text": "hiOK", "truncated": False,
        }]
        client = self._client(drv)
        client.setup()
        rec = self._record(tid)
        rec.update({
            "rawMode": True,
            "sentMessage": "hi",
            "baselineTextLen": 5000,
            "baselineChunks": ["Prior reply: OK"],
        })
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertTrue(out.get("lastReplyHash"))

    def test_initialize_confirmation_card_returns_exit_3(self) -> None:
        drv = FakeAXDriver()
        drv.create_task_conversation = lambda *a, **kw: (
            False, "init_requires_confirmation", "Clarifying questions"
        )
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.create_chat("New Chat", rename=False, wait_for_reply=False)
        self.assertEqual(ctx.exception.exit_code, gd.EXIT_NEEDS_ATTENTION)

    def test_bad_workspace_is_rejected_before_model_alignment(self) -> None:
        drv = FakeAXDriver()
        drv.active_title = "Reviewer"
        client = self._client(drv)
        with patch.object(client, "_align_default_model", side_effect=AssertionError("must not run")):
            with self.assertRaises(gd.GeminiCLIError) as ctx:
                client.dispatch_task("Reviewer", "hi", workspace="/no/such/dir/xyz")
        self.assertEqual(ctx.exception.code, "workspace_not_found")


class TestR9Regressions(_StateTestCase):
    def test_identical_truncated_labels_are_treated_as_ambiguous(self) -> None:
        label = "Very Long Project Title…"
        bridge = _OpenStub(
            has_sidebar=True,
            rows=[label, label],
            menu_ok=False,
        )
        ok, reason = bridge.open_conversation(1, label, deep=True)
        self.assertFalse(ok)
        self.assertFalse(bridge.pressed)

    def test_already_open_identical_truncated_labels_are_ambiguous(self) -> None:
        label = "Very Long Project Title…"
        bridge = _OpenStub(
            has_sidebar=True,
            rows=[label, label],
            initial_title="Very Long Project Title Alpha",
        )
        ok, reason = bridge.open_conversation(1, label, deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")

    def test_chats_falls_back_to_the_chats_menu_without_a_sidebar(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = []
        drv.menubar_titles = ["Recent One", "Recent Two"]
        client = self._client(drv)
        info = client.list_chats(include_menubar=False)
        self.assertEqual([c["title"] for c in info["conversations"]], drv.menubar_titles)
        self.assertTrue(info.get("menubarFallback"))

    def test_init_confirmation_uses_the_real_bridge_tuple_order(self) -> None:
        drv = FakeAXDriver()
        drv.create_task_conversation = lambda *a, **kw: (
            False, "init_requires_confirmation", "Clarifying questions"
        )
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.create_chat("New Chat", rename=False, wait_for_reply=False)
        self.assertEqual(ctx.exception.exit_code, gd.EXIT_NEEDS_ATTENTION)
        self.assertEqual(ctx.exception.code, "needs_attention")


class _SearchRowStub(gd.gemini_ax.MacOSAXBridge):
    """Search-overlay double: only gemini_search_row_* elements are real result rows."""

    def __init__(self, nodes: list[tuple[int, str, str]]) -> None:
        self.nodes = nodes
        self.released: list[int] = []
        self.cf = types.SimpleNamespace(
            CFRelease=self.released.append,
            CFRetain=lambda ref: None,
            CFEqual=lambda a, b: a == b,
        )

    def _walk(self, root, visitor, **kwargs):  # type: ignore[override]
        for el, _ident, _desc in self.nodes:
            visitor(el, "AXButton")
        return False

    def _get_str(self, el, name):  # type: ignore[override]
        for node_el, ident, desc in self.nodes:
            if node_el != el:
                continue
            if name == "AXIdentifier":
                return ident
            if name == "AXDescription":
                return desc
        return ""

    def _pick_search_row(
        self, roots: list[int], target_title: str, *, require_identifier: bool = True
    ) -> tuple[int | None, bool]:
        items = self._collect_search_candidates(
            roots, target_title, require_identifier=require_identifier
        )
        _result, match = self._resolve_and_press(
            1, items, target_title, gd.gemini_ax.SEARCH_POLICY, press=False
        )
        hit = match.unique_hit
        keep = hit.element if hit is not None else None
        self._release_all(el for el, _ in items if el != keep)
        return keep, match.ambiguous


class TestR12Regressions(_StateTestCase):
    """Guards for the twelfth review: prefix-only dedupe must not block --create, badges
    must not cross chats, outbox receipts survive a failed completion write, and a unique
    exact row wins over longer chats that truncate to the same prefix."""


    def test_prefix_only_dedupe_falls_back_to_create(self) -> None:
        drv = FakeAXDriver()
        drv.open_error = "title_verification_failed"
        drv.conversations = [
            {"title": "Gemini Desktop R12 Code Review…", "pinned": False, "badge": None}
        ]
        drv.active_title = "Some other chat"
        client = self._client(drv)
        record = client.dispatch_task(
            "Gemini Desktop R12 Code Review Part 2",
            "hello",
            create_if_missing=True,
            wait_for_reply_on_create=False,
        )
        self.assertTrue(drv.prepared, "the dispatch must create instead of failing")
        self.assertEqual(len(drv.submitted), 1)
        self.assertEqual(record["status"], "in_flight")

    def test_badge_from_a_prefix_row_is_not_applied_before_open_verifies(self) -> None:
        full = "Gemini Desktop R12 Code Review Part 2"
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": "Gemini Desktop R12 Code Review…", "pinned": False, "badge": "needs_attention"}
        ]
        drv.active_title = "Some other chat"
        client = self._client(drv)
        client.setup()
        tid = "20261129-140000-r12bad"
        rec = self._record(tid, full)
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertNotEqual(out.get("status"), "needs_attention")
        self.assertEqual(out.get("lastLookupError"), "conversation_not_found")

    def test_outbox_receipt_survives_a_failed_completion_write(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-140001-r12obx"
        rec = self._record(tid, "Reviewer")
        gd.atomic_write_json(client.task_file(tid), rec)
        gd.atomic_write_json(client.outbox_file(tid), {"taskId": tid, "message": "from outbox"})
        with patch.object(
            client,
            "update_task",
            side_effect=gd.GeminiCLIError("write_failed", "disk full"),
        ):
            with self.assertRaises(gd.GeminiCLIError):
                client.check_task_once(rec, grace_seconds=0.0)
        self.assertTrue(client.outbox_file(tid).exists(), "receipt must not be archived on failure")
        self.assertFalse((self.state_dir / "done" / f"{tid}.outbox.json").exists())
        # The next poll must still see the receipt and complete the task.
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "completed")
        self.assertEqual(out.get("reply"), "from outbox")
        self.assertFalse(client.outbox_file(tid).exists())
        self.assertTrue((self.state_dir / "done" / f"{tid}.outbox.json").exists())

    def test_unique_exact_row_beats_two_prefix_rows(self) -> None:
        bridge = _OpenStub(
            has_sidebar=True,
            rows=["Weekly Review", "Weekly Review Alpha…", "Weekly Review Beta…"],
            after_title="Weekly Review",
        )
        ok, method = bridge.open_conversation(1, "Weekly Review", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "sidebar")

    def test_chats_menu_unique_exact_item_beats_two_prefix_items(self) -> None:
        bridge = _MenuStub(
            ["Weekly Review", "Weekly Review Alpha…", "Weekly Review Beta…"]
        )
        self.assertEqual(
            bridge._open_via_menubar(1, 2, "Weekly Review"), "menubar"
        )

    def test_search_rows_with_date_suffixes_are_ambiguous(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "Weekly Sync、今天"),
                (2, "gemini_search_row_2", "Weekly Sync、昨天"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], "Weekly Sync")
        self.assertIsNone(hit)
        self.assertTrue(ambiguous)


class TestR11Regressions(_StateTestCase):
    """Guards for the eleventh independent review: search overlay memory safety and
    ambiguity propagation, alias ambiguity, hidden-app model side effects, sentinel tails,
    and corrupt timestamps."""


    def test_ambiguous_alias_stops_before_later_candidates(self) -> None:
        drv = FakeAXDriver()

        def open_conv(pid: int, title: str, deep: bool = True) -> tuple[bool, str]:
            if title == "AliasDup":
                return False, "ambiguous_title"
            drv.active_title = title
            return True, "sidebar"

        drv.open_conversation = open_conv  # type: ignore[assignment]
        client = self._client(drv)
        ok, _, reason = client._open_any_title(drv, 4242, ["AliasDup", "Requested"])
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")
        self.assertEqual(drv.active_title, "Reviewer")

    def test_exact_and_prefix_rows_for_a_truncated_target_are_ambiguous(self) -> None:
        target = "Very Long Project Audit…"
        bridge = _OpenStub(
            has_sidebar=True,
            rows=[target, "Very Long Project Audit Round 2"],
            after_title=target,
        )
        ok, reason = bridge.open_conversation(1, target, deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")
        self.assertEqual(bridge.pressed_els, [])

    def test_chats_menu_exact_and_prefix_rows_are_ambiguous(self) -> None:
        target = "Same Title…"
        bridge = _MenuStub([target, "Same Title Extra"])
        self.assertEqual(bridge._open_via_menubar(1, 2, target), "ambiguous")
        self.assertFalse(bridge.pressed)

    def test_search_ambiguity_is_propagated_not_reported_as_not_found(self) -> None:
        bridge = _OpenStub(has_sidebar=False, menu_ok=False, search_result="ambiguous")
        ok, reason = bridge.open_conversation(1, "Some Chat", deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")

    def test_search_rows_with_identical_exact_titles_are_ambiguous(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "Same Title"),
                (2, "gemini_search_row_2", "Same Title"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], "Same Title")
        self.assertIsNone(hit)
        self.assertTrue(ambiguous)

    def test_hidden_app_does_not_change_the_global_model(self) -> None:
        gd.atomic_write_json(self.state_dir / "config.json", {"schemaVersion": 1, "defaultModel": "Neon"})
        drv = FakeAXDriver()
        drv.hidden = True
        drv.model = "Hydrogen"
        client = self._client(drv)
        self.assertIsNone(client._align_default_model())
        self.assertEqual(drv.model, "Hydrogen")

    def test_done_sentinel_with_a_noise_prefix_still_ends_the_reply(self) -> None:
        tid = "20261129-130000-r11sig"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        has, reply = gd.extract_gemini_reply(
            f"Real answer\nCopy {done}\nSTRAY_TAIL", tid
        )
        self.assertTrue(has)
        self.assertEqual(reply, "Real answer")

    def test_corrupt_idle_since_is_rewritten_instead_of_looping(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-130001-r11idl"
        rec = self._record(tid, idleSince="NOT-A-TIMESTAMP")
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=5.0)
        self.assertEqual(out.get("status"), "in_flight")
        saved = client.load_task(tid)
        self.assertNotEqual(saved.get("idleSince"), "NOT-A-TIMESTAMP")
        self.assertIsNotNone(
            datetime.fromisoformat(str(saved["idleSince"]).replace("Z", "+00:00"))
        )

    def test_corrupt_stable_since_is_rewritten_instead_of_looping(self) -> None:
        import hashlib

        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-130002-r11stb"
        rec = self._record(
            tid,
            stableSince="NOT-A-TIMESTAMP",
            stableCount=5,
            lastReplyHash=hashlib.sha256(b"Prior answer").hexdigest(),
        )
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "in_flight")
        saved = client.load_task(tid)
        self.assertNotEqual(saved.get("stableSince"), "NOT-A-TIMESTAMP")
        self.assertIsNotNone(
            datetime.fromisoformat(str(saved["stableSince"]).replace("Z", "+00:00"))
        )


class TestR10Regressions(_StateTestCase):
    """Guards for the tenth independent review: ambiguity must stop every route, and raw
    dispatches must be re-found by their sent text, not an absent taskId."""

    def test_fast_batch_duplicate_exact_titles_stop_before_the_menu(self) -> None:
        bridge = _OpenStub(
            has_sidebar=True,
            rows=["Same Title", "Same Title"],
            after_title="Same Title",
        )
        ok, reason = bridge.open_conversation(1, "Same Title", deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")
        self.assertEqual(bridge.pressed_els, [])
        self.assertEqual(bridge.menu_calls, 0)

    def test_deep_batch_second_match_after_a_failed_press_is_ambiguous(self) -> None:
        rows = ["Same Title", *[f"Filler chat {i}" for i in range(1, 80)], "Same Title"]
        bridge = _OpenStub(has_sidebar=True, rows=rows)
        ok, reason = bridge.open_conversation(1, "Same Title", deep=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")
        # Only the fast pass's unique row was pressed; the deep duplicate was not.
        self.assertEqual(len(bridge.pressed_els), 1)
        self.assertEqual(bridge.menu_calls, 0)

    def test_chats_menu_duplicate_exact_titles_are_ambiguous(self) -> None:
        bridge = _MenuStub(["Same Title", "Same Title"])
        self.assertEqual(bridge._open_via_menubar(1, 2, "Same Title"), "ambiguous")
        self.assertFalse(bridge.pressed)

    def test_badge_from_an_ambiguous_truncated_title_is_not_trusted(self) -> None:
        target = "A very long conversation title…"
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": "A very long conversation title Round 1…", "pinned": False, "badge": "needs_attention"},
            {"title": "A very long conversation title Round 2…", "pinned": False, "badge": None},
        ]
        drv.active_title = "Other chat"
        client = self._client(drv)
        client.setup()
        tid = "20261129-120000-r10bad"
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": target,
            "requestedChat": target,
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertNotEqual(out.get("status"), "needs_attention")
        self.assertEqual(out.get("lastLookupError"), "conversation_not_found")

    def test_raw_create_probe_adopts_a_chat_by_the_sent_message(self) -> None:
        sent = (
            "Please audit the raw dispatch path and report every concrete issue "
            "you can prove, with file and line references."
        )
        body = f"Echo: {sent}\n\nNo task id is present in this bubble."
        drv = FakeAXDriver()
        drv.conversations = [{"title": "Renamed Raw Chat", "pinned": False, "badge": None}]
        drv.active_title = "Other chat"
        drv.poll_states["Renamed Raw Chat"] = [
            {
                "has_window": True,
                "window_title": "Renamed Raw Chat",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [body],
                "text": body,
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        tid = "20261129-120001-r10raw"
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Auto Title",
            "requestedChat": "Auto Title",
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": True,
            "sentMessage": sent,
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(drv.active_title, "Renamed Raw Chat")
        self.assertIsNone(out.get("lastLookupError"))
        self.assertIn("Renamed Raw Chat", client.resolve_chat_titles("Auto Title"))

    def test_search_rows_for_a_truncated_target_must_be_unique(self) -> None:
        target = "Very Long Project Audit…"
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "Very Long Project Audit Round 1"),
                (2, "gemini_search_row_2", "Very Long Project Audit Round 2"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], target)
        self.assertIsNone(hit)
        self.assertTrue(ambiguous)
        self.assertEqual(sorted(stub.released), [1, 2])

    def test_search_row_is_used_only_when_it_is_alone(self) -> None:
        target = "Very Long Project Audit…"
        stub = _SearchRowStub(
            [
                (1, "", "Very Long Project Audit Round 1"),  # generic title text
                (2, "gemini_search_row_2", "Very Long Project Audit Round 1"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], target)
        self.assertEqual(hit, 2)
        self.assertFalse(ambiguous)
        self.assertEqual(stub.released, [])

    def test_search_candidates_continue_past_a_root_with_unrelated_rows(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "Unrelated"),
                (2, "gemini_search_row_2", "Target"),
            ]
        )
        per_root = {9: [(1, "gemini_search_row_1", "Unrelated")],
                    10: [(2, "gemini_search_row_2", "Target")]}

        def walk(root, visitor, **_kwargs):
            for el, _ident, _desc in per_root.get(root, []):
                visitor(el, "AXButton")
            return False

        stub._walk = walk  # type: ignore[method-assign]
        items = stub._collect_search_candidates([9, 10], "Target")
        self.assertEqual([title for _, title in items], ["Target"])
        self.assertEqual(stub.released, [1], "unrelated rows from the first root must be released")

    def test_model_cycle_returns_zero_steps_when_already_on_target(self) -> None:
        drv = FakeAXDriver()
        drv.model = "Neon"
        client = self._client(drv)
        with patch.object(gd.GeminiDesktopClient, "_press_model_menu_unlocked", autospec=True) as press:
            name, steps = client._cycle_model_to("Neon")
        self.assertEqual((name, steps), ("Neon", 0))
        press.assert_not_called()

    def test_model_cycle_still_switches_when_started_elsewhere(self) -> None:
        drv = FakeAXDriver()
        drv.model = "Hydrogen"
        client = self._client(drv)

        def fake_press(_instance: object, pairs) -> None:
            idx = drv.model_cycle.index(drv.model)
            drv.model = drv.model_cycle[(idx + 1) % len(drv.model_cycle)]

        with patch.object(gd.GeminiDesktopClient, "_press_model_menu_unlocked", autospec=True, side_effect=fake_press):
            name, steps = client._cycle_model_to("Oxygen")
        self.assertEqual((name, steps), ("Oxygen", 2))


class _PerElementOpenStub(_OpenStub):
    """Paged sidebar where each row press switches to that row's real window title."""

    def __init__(self, rows: list[str], window_titles: list[str]) -> None:
        super().__init__(has_sidebar=True, rows=rows, row_id_base=1000)
        self.window_titles = window_titles

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        idx = el - 1000
        self.pressed = True
        self.pressed_els.append(el)
        self.after_title = self.window_titles[idx]
        return -25205


class TestR13Regressions(_StateTestCase):
    """Guards for the thirteenth review: prefix-only presses must not skip deeper exact
    rows, hidden already-open chats still get the default model, short titles with date
    suffixes are ambiguous, and naive ISO timestamps do not crash the JSON contract."""


    def test_prefix_press_does_not_count_for_a_full_target(self) -> None:
        bridge = _OpenStub(
            has_sidebar=True,
            rows=["My Long Chat Title…"],
            after_title="My Long Chat Title Part 1",
        )
        self.assertFalse(
            bridge._press_and_confirm_title(
                1, 100, "My Long Chat Title Part 2", expected_prefix="My Long Chat Title"
            )
        )

    def test_full_target_found_deeper_after_a_prefix_row_fails(self) -> None:
        rows = ["My Long Chat Title…", *[f"Filler chat {i}" for i in range(1, 80)],
                "My Long Chat Title Part 2"]
        titles = ["My Long Chat Title Part 1", *[f"Filler chat {i}" for i in range(1, 80)],
                  "My Long Chat Title Part 2"]
        bridge = _PerElementOpenStub(rows, titles)
        ok, method = bridge.open_conversation(1, "My Long Chat Title Part 2", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "sidebar")
        self.assertEqual(bridge.after_title, "My Long Chat Title Part 2")
        self.assertIn(1080, bridge.pressed_els)

    def test_hidden_already_open_chat_still_gets_the_default_model(self) -> None:
        gd.atomic_write_json(self.state_dir / "config.json", {"schemaVersion": 1, "defaultModel": "Neon"})
        drv = FakeAXDriver()
        drv.hidden = True
        drv.model = "Hydrogen"
        drv.active_title = "Reviewer"
        client = self._client(drv)

        def fake_press(_instance: object, pairs) -> None:
            idx = drv.model_cycle.index(drv.model)
            drv.model = drv.model_cycle[(idx + 1) % len(drv.model_cycle)]

        with patch.object(
            gd.GeminiDesktopClient, "_press_model_menu_unlocked", autospec=True, side_effect=fake_press
        ):
            client._align_default_model("Reviewer")
        self.assertEqual(drv.model, "Neon")

    def test_hidden_unrelated_chat_does_not_change_the_model(self) -> None:
        gd.atomic_write_json(self.state_dir / "config.json", {"schemaVersion": 1, "defaultModel": "Neon"})
        drv = FakeAXDriver()
        drv.hidden = True
        drv.model = "Hydrogen"
        drv.active_title = "Some other chat"
        client = self._client(drv)
        self.assertIsNone(client._align_default_model("Reviewer"))
        self.assertEqual(drv.model, "Hydrogen")

    def test_search_rows_with_short_titles_and_dates_are_ambiguous(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "方案审阅、昨天"),
                (2, "gemini_search_row_2", "方案审阅、上周"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], "方案审阅")
        self.assertIsNone(hit)
        self.assertTrue(ambiguous)

    def test_naive_idle_since_does_not_raise_type_error(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-150000-r13idn"
        rec = self._record(tid, idleSince="2026-11-28T12:00:00")
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=5.0)
        self.assertEqual(out.get("status"), "in_flight")
        saved = client.load_task(tid)
        self.assertNotEqual(saved.get("idleSince"), "2026-11-28T12:00:00")
        self.assertIsNotNone(
            datetime.fromisoformat(str(saved["idleSince"]).replace("Z", "+00:00"))
        )

    def test_naive_stable_since_does_not_raise_type_error(self) -> None:
        import hashlib

        drv = FakeAXDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-150001-r13stn"
        rec = self._record(
            tid,
            stableSince="2026-11-28T12:00:00",
            stableCount=5,
            lastReplyHash=hashlib.sha256(b"Prior answer").hexdigest(),
        )
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "in_flight")
        saved = client.load_task(tid)
        self.assertNotEqual(saved.get("stableSince"), "2026-11-28T12:00:00")
        self.assertIsNotNone(
            datetime.fromisoformat(str(saved["stableSince"]).replace("Z", "+00:00"))
        )

    def test_naive_created_at_is_not_treated_as_fresh(self) -> None:
        rec = self._record("20261129-150002-r13frs", createdAt="2026-11-28T12:00:00")
        self.assertFalse(gd.GeminiDesktopClient._is_fresh_task(rec))


class _SidebarDupStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self, rows: list[tuple[str, str | None]]) -> None:
        self.rows = rows
        self.cf = types.SimpleNamespace(
            CFRelease=lambda ref: None,
            CFArrayGetTypeID=lambda: 7,
            CFGetTypeID=lambda ref: 7,
        )

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _get_str(self, el, name):  # type: ignore[override]
        return "Current" if (el == 2 and name == "AXTitle") else ""

    def _find_sidebar_outline(self, win: int):  # type: ignore[override]
        return 3

    def _iter_sidebar_buttons(self, outline, **kwargs):  # type: ignore[override]
        return [
            (100 + i, {"title": title, "pinned": False, "badge": badge})
            for i, (title, badge) in enumerate(self.rows)
        ]

    def _list_menubar_conversations(self, app_el: int) -> list[str]:  # type: ignore[override]
        return []


class _TaskModeAmbiguityStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self, names: list[str]) -> None:
        self.names = names
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _ensure_sidebar_open(self, pid: int, win: int):  # type: ignore[override]
        return None

    def _list_menubar_conversations(self, app_el: int) -> list[str]:  # type: ignore[override]
        return self.names


class TestR14Regressions(_StateTestCase):
    """Guards for the fourteenth review: prefix badges never override the opened chat,
    duplicate sidebar labels stay visible to ambiguity checks, --create retries on a
    prefix-only not-found, naive reconcile timestamps do not crash, and Task mode checks
    the Chats menu for truncated-title ambiguity."""


    def test_prefix_badge_never_overrides_a_completed_poll(self) -> None:
        full = "Long Project Audit Round 14"
        tid = "20261129-160000-r14bdg"
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": "Long Project Audit…", "pinned": False, "badge": "needs_attention"}
        ]
        drv.active_title = full
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        drv.poll_states[full] = [
            {
                "has_window": True,
                "window_title": full,
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [f"Answer\n{done}"],
                "text": f"Answer\n{done}",
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        rec = self._record(tid, full)
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "completed")
        self.assertEqual(out.get("reply"), "Answer")

    def test_duplicate_sidebar_labels_are_not_collapsed(self) -> None:
        bridge = _SidebarDupStub([("Audit", "needs_attention"), ("Audit", None)])
        info = bridge.list_conversations(1, include_menubar=False)
        self.assertEqual([c["title"] for c in info["conversations"]], ["Audit", "Audit"])
        self.assertEqual(
            [c.get("badge") for c in info["conversations"]], ["needs_attention", None]
        )

    def test_create_retries_when_prefix_open_reports_not_found(self) -> None:
        drv = FakeAXDriver()
        drv.open_error = "conversation_not_found"
        drv.conversations = [
            {"title": "Gemini Desktop R12 Code Review…", "pinned": False, "badge": None}
        ]
        drv.active_title = "Some other chat"
        client = self._client(drv)
        record = client.dispatch_task(
            "Gemini Desktop R12 Code Review Part 2",
            "hello",
            create_if_missing=True,
            wait_for_reply_on_create=False,
        )
        self.assertTrue(drv.prepared, "the dispatch must create instead of failing")
        self.assertEqual(len(drv.submitted), 1)
        self.assertEqual(record["status"], "in_flight")

    def test_reconcile_tolerates_a_naive_timestamp(self) -> None:
        client = self._client()
        client.setup()
        tid = "20261129-160001-r14rec"
        rec = self._record(tid, "Reviewer")
        rec["updatedAt"] = "2026-01-01T00:00:00"
        path = client.task_file(tid)
        gd.atomic_write_json(path, rec)
        old = time.time() - 3 * 3600
        os.utime(path, (old, old))
        entries = client.reconcile_tasks(3600, apply=True)
        self.assertEqual(entries[0]["action"], "abandon")
        self.assertEqual(client.load_task(tid)["status"], "abandoned")

    def test_task_mode_truncated_title_checks_the_chats_menu(self) -> None:
        target = "Long Project Audit…"
        bridge = _TaskModeAmbiguityStub(
            ["Long Project Audit Round 1", "Long Project Audit Round 2"]
        )
        self.assertTrue(bridge._is_ellipsis_ambiguous(1, 1, 2, target))
        single = _TaskModeAmbiguityStub(["Long Project Audit Round 1"])
        self.assertFalse(single._is_ellipsis_ambiguous(1, 1, 2, target))


class _TruncatedProbeDriver(FakeAXDriver):
    """A recent chat whose sidebar label is truncated; opening it yields the full title."""

    def __init__(self) -> None:
        super().__init__()
        self.conversations = [
            {"title": "Long Chat Conversation…", "pinned": False, "badge": None}
        ]
        self.active_title = "Other chat"

    def open_conversation(self, pid: int, target_title: str, deep: bool = True) -> tuple[bool, str]:
        if target_title == "Long Chat Conversation…":
            self.active_title = "Long Chat Conversation Complete"
            return True, "sidebar_ellipsis"
        return super().open_conversation(pid, target_title, deep)


class _DisabledNewChatStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self) -> None:
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)
        self.performed = False

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _find_element(self, root, pred, **kwargs):  # type: ignore[override]
        return 7 if root == 2 else None

    def _get_str(self, el, name):  # type: ignore[override]
        return "New chat" if (el == 7 and name == "AXTitle") else ""

    def _get_bool(self, el, name, default=False):  # type: ignore[override]
        return False

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        self.performed = True
        return 0

    def get_window_title(self, pid: int) -> str:  # type: ignore[override]
        return "Existing chat"


class TestR15Regressions(_StateTestCase):
    """Guards for the fifteenth review: hidden truncated titles must not change the model,
    search matching must not press transcript/first-hit rows, probe aliases must store the
    full title, an exact row's failed press must still reach menu/search, a disabled new
    chat control is not success, and --out honors its requested mode."""


    def test_hidden_truncated_target_does_not_change_the_model(self) -> None:
        gd.atomic_write_json(self.state_dir / "config.json", {"schemaVersion": 1, "defaultModel": "Neon"})
        drv = FakeAXDriver()
        drv.hidden = True
        drv.model = "Hydrogen"
        drv.active_title = "Long Project Review Part 1"
        client = self._client(drv)
        self.assertIsNone(client._align_default_model("Long Project Review…"))
        self.assertEqual(drv.model, "Hydrogen")

    def test_search_unique_exact_row_wins_over_a_prefix_row(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "gemini_search_row_1", "Project Alpha Review、今天"),
                (2, "gemini_search_row_2", "Project Alpha Review…"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], "Project Alpha Review")
        self.assertEqual(hit, 1)
        self.assertFalse(ambiguous)
        self.assertEqual(stub.released, [2])

    def test_search_overlay_fallback_still_requires_a_unique_clickable_row(self) -> None:
        stub = _SearchRowStub(
            [
                (1, "", "Audit"),
                (2, "", "Audit"),
            ]
        )
        hit, ambiguous = stub._pick_search_row([9], "Audit", require_identifier=False)
        self.assertIsNone(hit)
        self.assertTrue(ambiguous)
        single = _SearchRowStub([(3, "", "Audit")])
        hit, ambiguous = single._pick_search_row([9], "Audit", require_identifier=False)
        self.assertEqual(hit, 3)
        self.assertFalse(ambiguous)

    def test_probe_saves_the_full_title_not_the_truncated_label(self) -> None:
        drv = _TruncatedProbeDriver()
        client = self._client(drv)
        client.setup()
        tid = "20261129-170000-r15als"
        drv.poll_states["Long Chat Conversation Complete"] = [
            {
                "has_window": True,
                "window_title": "Long Chat Conversation Complete",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [f"[[GEMINI_CLI_START:{tid}]]\nReply about {tid}"],
                "text": f"[[GEMINI_CLI_START:{tid}]]\nReply about {tid}",
                "truncated": False,
            }
        ]
        rec = self._record(tid, "Auto Title")
        gd.atomic_write_json(client.task_file(tid), rec)
        client.check_task_once(rec, grace_seconds=0.0)
        aliases = client.resolve_chat_titles("Auto Title")
        self.assertIn("Long Chat Conversation Complete", aliases)
        self.assertNotIn("Long Chat Conversation…", aliases)

    def test_failed_exact_row_still_reaches_the_menu(self) -> None:
        rows = ["Weekly Review", *[f"Filler chat {i}" for i in range(1, 80)],
                "Weekly Review…"]
        titles = ["Other chat", *[f"Filler chat {i}" for i in range(1, 80)],
                  "Other chat"]
        bridge = _PerElementOpenStub(rows, titles)
        ok, method = bridge.open_conversation(1, "Weekly Review", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "menubar")

    def test_disabled_new_chat_control_is_not_success(self) -> None:
        bridge = _DisabledNewChatStub()
        self.assertFalse(bridge.press_new_chat(1, timeout_s=0.1, allow_menu=False))
        self.assertFalse(bridge.performed)

    def test_out_file_mode_is_not_masked_by_umask(self) -> None:
        client = self._client()
        client.setup()
        out = self.state_dir / "reply.md"
        gd.atomic_write_bytes(out, b"x", mode=0o644)
        self.assertEqual(out.stat().st_mode & 0o777, 0o644)


class _NoSearchUiStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self) -> None:
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)
        self.performed = False

    def _copy_attr(self, el, name):  # type: ignore[override]
        return None

    def _find_element(self, root, pred, **kwargs):  # type: ignore[override]
        return None

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        self.performed = True
        return 0


class TestR16Regressions(_StateTestCase):
    """Guards for the sixteenth review: aliases of a reused logical name must not adopt
    another chat, clipped baselines must still anchor, search must not write unrelated
    text fields, and deep prefix rows must not block the menu retry of an exact row."""

    def test_clipped_baseline_is_found_as_a_block(self) -> None:
        tid = "20261129-180000-r16ext"
        base = [f"chunk{i}" for i in range(12)]
        base[-1] = "No issues found."
        clipped = gd.clip_baseline_chunks(base)
        sent = "do review"
        chunks = base + [sent, "Part 1", "No issues found."]
        _, reply = gd.extract_gemini_reply(
            "", tid, baseline_chunks=clipped, current_chunks=chunks,
            raw_mode=True, sent_message=sent,
        )
        self.assertEqual(reply, "Part 1\nNo issues found.")

    def test_old_alias_chat_is_not_adopted_without_the_task_marker(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": "Task 1 Summary", "pinned": False, "badge": "needs_attention"}
        ]
        drv.active_title = "Task 1 Summary"
        drv.poll_states["Task 1 Summary"] = [
            {
                "has_window": True,
                "window_title": "Task 1 Summary",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": ["Old prompt", "WRONG REPLY FROM OLD CHAT"],
                "text": "Old prompt\nWRONG REPLY FROM OLD CHAT",
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        gd.atomic_write_json(self.state_dir / "aliases.json", {"二脑审阅": ["Task 1 Summary"]})
        tid = "20261129-180001-r16als"
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Task 2 Summary",
            "requestedChat": "二脑审阅",
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "in_flight")
        self.assertNotEqual(out.get("status"), "needs_attention")
        self.assertEqual(out.get("chat"), "Task 2 Summary")
        self.assertIsNone(out.get("reply"))
        self.assertIsNotNone(out.get("lastLookupError"))

    def test_done_sentinel_alone_confirms_the_task_chat(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [{"title": "Renamed Chat", "pinned": False, "badge": None}]
        drv.active_title = "Other"
        tid = "20261129-180002-r16done"
        done = f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}"
        drv.poll_states["Renamed Chat"] = [
            {
                "has_window": True,
                "window_title": "Renamed Chat",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [done],
                "text": done,
                "truncated": False,
            }
        ]
        client = self._client(drv)
        markers = (
            f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}",
            done,
        )
        ok, actual, _reason, probe = client._open_task_chat(
            drv, 1, ["Renamed Chat"], markers, []
        )
        self.assertTrue(ok)
        self.assertEqual(actual, "Renamed Chat")
        self.assertIsNotNone(probe)
        self.assertEqual(drv.active_title, "Renamed Chat")

    def test_unrelated_text_field_is_never_used_for_search(self) -> None:
        stub = _NoSearchUiStub()
        result = stub._open_via_search(1, 2, 3, "Target Chat")
        self.assertEqual(result, "")
        self.assertFalse(stub.performed)

    def test_two_deep_prefix_rows_do_not_block_the_exact_row_menu_retry(self) -> None:
        rows = ["Weekly Review", *[f"Filler chat {i}" for i in range(1, 80)],
                "Weekly Review…", "Weekly Review…"]
        titles = ["Other chat", *[f"Filler chat {i}" for i in range(1, 80)],
                  "Other chat", "Other chat"]
        bridge = _PerElementOpenStub(rows, titles)
        ok, method = bridge.open_conversation(1, "Weekly Review", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "menubar")


class _AttachRemoveStub(gd.gemini_ax.MacOSAXBridge):
    def __init__(self) -> None:
        self.pressed = False
        self.cf = types.SimpleNamespace(CFRelease=lambda ref: None)

    def _app_el(self, pid: int) -> int:  # type: ignore[override]
        return 1

    def _find_main_window(self, app_el: int):  # type: ignore[override]
        return 2

    def _has_folder_chip(self, win: int, target_dir: str, target_name: str) -> bool:  # type: ignore[override]
        return False

    def _find_folders_button(self, win: int):  # type: ignore[override]
        return None

    def _find_element(self, root, pred, **kwargs):  # type: ignore[override]
        return 7

    def perform_action(self, el: int, action: str) -> int:  # type: ignore[override]
        self.pressed = True
        return 0


class TestR17Regressions(_StateTestCase):
    """Guards for the seventeenth review: unconfirmed titles must not skip marker checks,
    ambiguity aborts task opening, existing workspaces are never detached, menu actions are
    not conversations, and missing defaults degrade to a warning."""

    def test_unconfirmed_requested_title_does_not_skip_the_marker(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [{"title": "Daily", "pinned": False, "badge": None}]
        drv.active_title = "Daily"
        drv.poll_states["Daily"] = [
            {
                "has_window": True,
                "window_title": "Daily",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": ["Old historical reply from last month"],
                "text": "Old historical reply from last month",
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        tid = "20261129-200000-r17unc"
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Daily",
            "requestedChat": "Daily",
            "titleConfirmed": False,
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": False,
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": gd.now_iso(),
            "updatedAt": gd.now_iso(),
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out.get("status"), "in_flight")
        self.assertIsNone(out.get("reply"))
        self.assertIsNotNone(out.get("lastLookupError"))

    def test_task_open_aborts_on_ambiguous_title(self) -> None:
        drv = FakeAXDriver()
        calls: list[str] = []

        def open_conv(pid: int, title: str, deep: bool = True) -> tuple[bool, str]:
            calls.append(title)
            if title == "A":
                return False, "ambiguous_title"
            drv.active_title = title
            return True, "sidebar"

        drv.open_conversation = open_conv  # type: ignore[assignment]
        client = self._client(drv)
        ok, _, reason, _ = client._open_task_chat(drv, 4242, ["A", "B"], (), [])
        self.assertFalse(ok)
        self.assertEqual(reason, "ambiguous_title")
        self.assertEqual(calls, ["A"])

    def test_existing_chat_workspace_is_never_removed(self) -> None:
        stub = _AttachRemoveStub()
        ok, reason = stub.attach_workspace_folder(1, "/tmp/current-ws", allow_default_removal=False)
        self.assertFalse(ok)
        self.assertEqual(reason, "folders_button_not_found")
        self.assertFalse(stub.pressed, "an existing workspace chip must not be removed")
        stub2 = _AttachRemoveStub()
        ok, reason = stub2.attach_workspace_folder(1, "/tmp/current-ws", allow_default_removal=True)
        self.assertFalse(ok)
        self.assertTrue(stub2.pressed, "a fresh chat may clear Gemini's default folder")

    def test_english_search_suffix_matches_the_title(self) -> None:
        stub = _SearchRowStub([(1, "gemini_search_row_1", "Weekly Sync, Yesterday")])
        hit, ambiguous = stub._pick_search_row([9], "Weekly Sync")
        self.assertEqual(hit, 1)
        self.assertFalse(ambiguous)
        stub2 = _SearchRowStub([(1, "gemini_search_row_1", "R3 Review、11月28日")])
        hit, ambiguous = stub2._pick_search_row([9], "R3 Review")
        self.assertEqual(hit, 1)
        self.assertFalse(ambiguous)

    def test_menu_action_items_are_not_conversations(self) -> None:
        bridge = _MenuStub(["搜索", "Target"])
        self.assertEqual(bridge._open_via_menubar(1, 2, "搜索"), "")
        self.assertFalse(bridge.pressed)

    def test_text_only_echo_never_leaks_the_user_prompt(self) -> None:
        tid = "20261129-200001-r17txt"
        framed = gd.build_framed_prompt(tid, "SECRET PROMPT LINE", Path("/tmp/x.json"), reply_mode="auto")
        has, reply = gd.extract_gemini_reply(framed + "\nActual answer", tid)
        self.assertFalse(has)
        self.assertEqual(reply, "")


class TestR18Regressions(_StateTestCase):
    """Guards for the eighteenth review: a rewritten title right after a seeded create is
    ours, --fail-if-busy must not fire on our own seed generation, deep opens must surface
    duplicates below the fast sidebar window, raw extraction must cut at the new bubble,
    hidden apps cannot list folders, and pinned chats must not starve the recent probe."""

    class _SeededCreateDriver(FakeAXDriver):
        """create_chat sends the seed, then Gemini rewrites the auto title."""

        def __init__(self, status: str, first_title: str, live_title: str) -> None:
            super().__init__()
            self.status = status
            self.first_title = first_title
            self.live_title = live_title
            self.seed = ""

        def create_task_conversation(self, pid, target_title, init_prompt, **kwargs):
            self.seed = init_prompt
            self.active_title = self.first_title
            return True, self.first_title, self.status

        def poll_conversation(self, pid: int) -> dict:
            self.active_title = self.live_title
            return {
                "has_window": True,
                "window_title": self.live_title,
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": [self.seed, "seed reply"],
                "text": f"{self.seed}\nseed reply",
                "truncated": False,
            }

        def wait_for_chat_title(self, pid: int, timeout_s: float = 3.0) -> str:
            return self.active_title

    def test_seeded_create_adopts_a_rewritten_title_instead_of_fresh_chat_lost(self) -> None:
        for status, first in (
            ("auto_title_pending", ""),
            ("auto_titled", "Auto V1"),
        ):
            drv = self._SeededCreateDriver(status, first, "Auto V2")
            client = self._client(drv)
            record = client.dispatch_task(
                "My Review",
                "hello",
                create_if_missing=True,
                rename_on_create=True,
                wait_for_reply_on_create=False,
                poll_interval=0.01,
            )
            self.assertEqual(record["chat"], "Auto V2")
            self.assertTrue(drv.submitted, "the real prompt must be sent after adopting the title")

    def test_seeded_create_aborts_if_the_window_falls_back_to_new_chat(self) -> None:
        class HijackedSeedDriver(self._SeededCreateDriver):
            def poll_conversation(self, pid: int) -> dict:
                info = super().poll_conversation(pid)
                info.update(
                    window_title="New chat",
                    chunks=[],
                    text="",
                    has_copy_button=False,
                )
                return info

        drv = HijackedSeedDriver("auto_titled", "Auto V1", "Auto V2")
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.dispatch_task(
                "My Review",
                "hello",
                create_if_missing=True,
                rename_on_create=True,
                wait_for_reply_on_create=False,
                poll_interval=0.01,
            )
        self.assertEqual(ctx.exception.code, "fresh_chat_lost")
        self.assertFalse(drv.submitted, "must not send into a new empty chat")

    def test_fail_if_busy_waits_out_our_own_seed_generation(self) -> None:
        class BusySeedDriver(TestR18Regressions._SeededCreateDriver):
            def __init__(self) -> None:
                super().__init__("auto_title_pending", "", "Auto V1")
                self.busy_polls = 0

            def poll_conversation(self, pid: int) -> dict:
                info = super().poll_conversation(pid)
                if self.busy_polls < 2:
                    self.busy_polls += 1
                    info["busy"] = True
                return info

        drv = BusySeedDriver()
        client = self._client(drv)
        record = client.dispatch_task(
            "My Review",
            "hello",
            create_if_missing=True,
            rename_on_create=True,
            wait_for_reply_on_create=False,
            fail_if_busy=True,
            busy_wait_timeout=10,
            poll_interval=0.01,
        )
        self.assertEqual(drv.busy_polls, 2)
        self.assertTrue(drv.submitted)
        self.assertEqual(record["status"], "in_flight")

    def test_raw_reply_cuts_at_the_new_user_bubble(self) -> None:
        has, reply = gd.extract_gemini_reply(
            "",
            "20261129-210000-r18raw",
            baseline_chunks=["OK"],
            current_chunks=["OK", "Older turn Q", "Older turn A", "OK", "New Q", "New A"],
            raw_mode=True,
            sent_message="OK",
        )
        self.assertFalse(has)
        self.assertEqual(reply, "New Q\nNew A")

    def test_hidden_app_cannot_list_folders(self) -> None:
        drv = FakeAXDriver()
        drv.hidden = True
        client = self._client(drv)
        with self.assertRaises(gd.GeminiCLIError) as ctx:
            client.list_folders()
        self.assertEqual(ctx.exception.code, "app_hidden")

    def test_recent_probe_scans_past_a_large_pinned_block(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": f"Pinned {i}", "pinned": True, "badge": None} for i in range(12)
        ] + [
            {"title": "Recent A", "pinned": False, "badge": None},
            {"title": "Recent B", "pinned": False, "badge": None},
        ]
        client = self._client(drv)
        self.assertEqual(client._recent_chat_titles(drv, 1, limit=2), ["Recent A", "Recent B"])

    def test_recent_probe_uses_chats_menu_when_every_sidebar_row_is_pinned(self) -> None:
        drv = FakeAXDriver()
        drv.conversations = [
            {"title": f"Pinned {i}", "pinned": True, "badge": None} for i in range(12)
        ]
        drv.menubar_titles = ["Recent A", "Recent B"]
        client = self._client(drv)
        self.assertEqual(client._recent_chat_titles(drv, 1, limit=2), ["Recent A", "Recent B"])

    def test_scan_recent_sidebar_degrades_on_unexpected_driver_error(self) -> None:
        class RaisingDriver(FakeAXDriver):
            def list_conversations(self, *_args, **_kwargs):
                raise ValueError("unexpected driver failure")

        drv = RaisingDriver()
        client = self._client(drv)
        rows, seen, titles, ok, title = client._scan_recent_sidebar(drv, 1)
        self.assertEqual(rows, [])
        self.assertEqual(seen, [])
        self.assertEqual(titles, set())
        self.assertFalse(ok)
        self.assertEqual(title, "")

    def test_ambiguous_open_does_not_probe_recent_chats(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        tid = "20261129-120000-ambig"
        record = self._record(tid, "Daily Review", titleConfirmed=True)
        calls: list[int] = []
        client._open_task_chat = lambda *_a, **_k: (False, "", "ambiguous_title", None)  # type: ignore[method-assign]
        client._probe_recent_task_chat = lambda *_a, **_k: (  # type: ignore[method-assign]
            calls.append(1) or (False, "conversation_not_found", None, ["Daily Review"])
        )
        ok_win, _win_failure, ok_open, open_reason, _poll, _cands = (
            client._open_and_poll_task_unlocked(
                drv,
                1,
                record,
                candidates=["Daily Review"],
                own_titles=["Daily Review"],
                task_marker=(tid,),
                sidebar_ok=True,
                sidebar_titles={"Daily Review"},
                current_win_title="Daily Review",
            )
        )
        self.assertTrue(ok_win)
        self.assertFalse(ok_open)
        self.assertEqual(open_reason, "ambiguous_title")
        self.assertEqual(calls, [], "an ambiguous title must not trigger recent-chat probing")

    def test_failed_recent_probe_keeps_the_original_open_reason(self) -> None:
        drv = FakeAXDriver()
        client = self._client(drv)
        tid = "20261129-120000-other"
        record = self._record(tid, "Daily Review", titleConfirmed=True)
        calls: list[int] = []
        client._open_task_chat = lambda *_a, **_k: (False, "", "title_mismatch:Other", None)  # type: ignore[method-assign]
        client._probe_recent_task_chat = lambda *_a, **_k: (  # type: ignore[method-assign]
            calls.append(1) or (False, "conversation_not_found", None, ["Daily Review"])
        )
        _ok_win, _win_failure, ok_open, open_reason, _poll, _cands = (
            client._open_and_poll_task_unlocked(
                drv,
                1,
                record,
                candidates=["Daily Review"],
                own_titles=["Daily Review"],
                task_marker=(tid,),
                sidebar_ok=True,
                sidebar_titles={"Daily Review"},
                current_win_title="Daily Review",
            )
        )
        self.assertFalse(ok_open)
        self.assertEqual(open_reason, "title_mismatch:Other")
        self.assertEqual(calls, [1], "a non-terminal failure may still probe recent chats")

    def test_check_task_once_skips_task_id_titles_in_raw_mode(self) -> None:
        drv = FakeAXDriver()
        row = "Unit 20261129-120000-test"
        drv.conversations = [{"title": row, "pinned": False, "badge": "ready"}]
        drv.active_title = "Quick"
        client = self._client(drv)
        client.setup()
        tid = "20261129-120000-test"
        record = self._record(
            tid, "Quick", rawMode=True, sentMessage="hi", titleConfirmed=True
        )
        gd.atomic_write_json(client.task_file(tid), record)
        captured: dict = {}

        def fake_open(_drv, _pid, _record, **kwargs):
            captured.update(kwargs)
            return True, "", False, "conversation_not_found", {}, kwargs["candidates"]

        client._open_and_poll_task_unlocked = fake_open  # type: ignore[method-assign]
        client.check_task_once(record, grace_seconds=0.0)
        self.assertNotIn(row, captured["candidates"])
        self.assertNotIn(row, captured["own_titles"])

    def test_check_task_once_keeps_a_bare_task_id_title_as_candidate_only(self) -> None:
        drv = FakeAXDriver()
        row = "Unit 20261129-120000-test"
        drv.conversations = [{"title": row, "pinned": False, "badge": "ready"}]
        drv.active_title = "Quick"
        client = self._client(drv)
        client.setup()
        tid = "20261129-120000-test"
        record = self._record(tid, "Quick", titleConfirmed=False)
        gd.atomic_write_json(client.task_file(tid), record)
        captured: dict = {}

        def fake_open(_drv, _pid, _record, **kwargs):
            captured.update(kwargs)
            return True, "", False, "conversation_not_found", {}, kwargs["candidates"]

        client._open_and_poll_task_unlocked = fake_open  # type: ignore[method-assign]
        client.check_task_once(record, grace_seconds=0.0)
        self.assertIn(row, captured["candidates"])
        self.assertNotIn(row, captured["own_titles"])


class TestR19Regressions(_StateTestCase):
    """Guards for the nineteenth review: an unconfirmed auto title must stay unconfirmed,
    raw extraction must search the sent bubble only after the baseline, and a truncated
    hit must treat an identical truncated row below the fast window as ambiguous."""

    def test_missing_auto_title_keeps_title_confirmed_false(self) -> None:
        class UntitledDriver(FakeAXDriver):
            def wait_for_chat_title(self, pid: int, timeout_s: float = 3.0) -> str:
                return ""

        drv = UntitledDriver()
        client = self._client(drv)
        record = client.dispatch_task("Brand New", "hello", create_if_missing=True)
        self.assertFalse(record["titleConfirmed"])
        self.assertEqual(record["chat"], "Brand New")
        self.assertTrue(drv.submitted, "dispatch must still send the real prompt")

    def test_repeated_raw_prompt_waits_for_the_new_turn(self) -> None:
        base = ["Continue", "Old part 1", "Old part 2"]
        tid = "20261129-220000-r19raw"
        has, reply = gd.extract_gemini_reply(
            "",
            tid,
            baseline_chunks=base,
            current_chunks=[*base, "Continue"],
            raw_mode=True,
            sent_message="Continue",
        )
        self.assertFalse(has)
        self.assertEqual(reply, "", "an unanswered repeat must not return the old reply")
        has, reply = gd.extract_gemini_reply(
            "",
            tid,
            baseline_chunks=base,
            current_chunks=[*base, "Continue", "New answer"],
            raw_mode=True,
            sent_message="Continue",
        )
        self.assertFalse(has)
        self.assertEqual(reply, "New answer")


class TestR21Regressions(_StateTestCase):
    """Guards for the twenty-first review: short raw prompts cannot verify a recent
    chat by taskId, CRLF prompts are stripped from the echoed bubble, and a fast
    sidebar hit must not trigger a full sidebar rescan."""

    def test_short_raw_prompt_probe_does_not_adopt_a_stranger(self) -> None:
        drv = FakeAXDriver()
        drv.active_title = "Unrelated Chat"
        drv.conversations = [{"title": "Unrelated Chat", "pinned": False, "badge": None}]
        drv.poll_states["Unrelated Chat"] = [
            {
                "has_window": True,
                "window_title": "Unrelated Chat",
                "busy": False,
                "confirmation_card": None,
                "has_copy_button": True,
                "chunks": ["this body mentions test and ping"],
                "text": "this body mentions test and ping",
                "truncated": False,
            }
        ]
        client = self._client(drv)
        client.setup()
        tid = "test"
        now = datetime.now(timezone.utc).isoformat()
        rec = {
            "schemaVersion": 1,
            "taskId": tid,
            "chat": "Quick",
            "requestedChat": "Quick",
            "titleConfirmed": False,
            "status": "in_flight",
            "replyMode": "ax",
            "rawMode": True,
            "sentMessage": "ping",
            "outboxPath": str(client.outbox_file(tid)),
            "baselineTextLen": 0,
            "baselineChunks": [],
            "createdAt": now,
            "updatedAt": now,
            "completedAt": None,
            "channel": None,
            "reply": None,
        }
        gd.atomic_write_json(client.task_file(tid), rec)
        out = client.check_task_once(rec, grace_seconds=0.0)
        self.assertEqual(out["chat"], "Quick")
        self.assertEqual(out.get("lastLookupError"), "conversation_not_found")
        self.assertEqual(client.aliases(), {}, "a raw taskId substring must not map a stranger")

    def test_crlf_raw_prompt_is_stripped_from_the_echo(self) -> None:
        has, reply = gd.extract_gemini_reply(
            "",
            "20261129-230000-r21crlf",
            baseline_chunks=[],
            current_chunks=["Line 1\nLine 2"],
            raw_mode=True,
            sent_message="Line 1\r\nLine 2\r\n",
        )
        self.assertFalse(has)
        self.assertEqual(reply, "", "the user's CRLF prompt must not be returned as the reply")

    def test_fast_sidebar_hit_does_not_rescan_the_full_sidebar(self) -> None:
        class CountingOpenStub(_OpenStub):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                self.scans: list[tuple[int, int | None, int | None]] = []

            def _iter_sidebar_buttons(self, outline, *, max_items=None, start_row=0, max_rows=None):
                self.scans.append((start_row, max_items, max_rows))
                return super()._iter_sidebar_buttons(
                    outline, max_items=max_items, start_row=start_row, max_rows=max_rows
                )

        bridge = CountingOpenStub(
            has_sidebar=True, rows=["Target Chat"], menu_ok=False, after_title="Target Chat"
        )
        ok, method = bridge.open_conversation(1, "Target Chat", deep=True)
        self.assertTrue(ok)
        self.assertEqual(method, "sidebar")
        self.assertEqual(len(bridge.scans), 1, "a fast hit must not walk rows beyond 80")
        self.assertEqual(bridge.scans[0][0], 0)


class TestR22Architecture(unittest.TestCase):
    """The shared title classifier and clock helper must keep the route-specific rules."""

    def test_classify_title_hits_keeps_exact_and_prefix_rules(self) -> None:
        classify = gd.gemini_ax.classify_title_hits
        m = classify([(1, "Weekly Review"), (2, "Weekly Rev…")], "Weekly Review")
        self.assertEqual([h.element for h in m.exact], [1])
        self.assertEqual([h.element for h in m.ellipsis], [2])
        self.assertFalse(m.ambiguous, "a unique exact row wins over a longer chat's prefix")
        truncated = "A very long conversation title…"
        m2 = classify([(1, truncated), (2, truncated)], truncated)
        self.assertEqual(len(m2.exact), 2)
        self.assertTrue(m2.ambiguous, "two rows with the same truncated label are ambiguous")

    def test_iso_age_seconds_returns_none_for_malformed_values(self) -> None:
        self.assertIsNone(gd.iso_age_seconds("not-a-time"))
        self.assertIsNone(gd.iso_age_seconds(None))
        age = gd.iso_age_seconds(gd.now_iso())
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 0)


class TestR24Regressions(unittest.TestCase):
    """Long replies can arrive as one composite code-widget button, and a submit racing a
    busy app must report chat_busy instead of leaving the prompt in the composer."""

    def _bridge(self):
        import gemini_ax

        return gemini_ax.MacOSAXBridge.__new__(gemini_ax.MacOSAXBridge)

    def test_composite_code_widget_button_is_extracted(self) -> None:
        bridge = self._bridge()
        bridge.cf = types.SimpleNamespace(CFRelease=lambda _ref: None)
        attrs = {
            (2, "AXTitle"): "Chat",
            (10, "AXRole"): "AXStaticText",
            (10, "AXValue"): "PROMPT",
            (11, "AXRole"): "AXButton",
            (11, "AXIdentifier"): "copy-button-copy-button-code-widget-download-button-code-widget",
            (11, "AXValue"): "short value",
            (11, "AXDescription"): "FULL REPLY TEXT",
        }
        bridge._get_str = lambda el, name: attrs.get((el, name), "")  # type: ignore[method-assign]
        bridge._app_el = lambda pid: 1  # type: ignore[method-assign]
        bridge._find_main_window = lambda app: 2  # type: ignore[method-assign]
        bridge._is_stop_element = lambda el, role: False  # type: ignore[method-assign]
        bridge._walk = lambda root, visitor, **kwargs: (  # type: ignore[method-assign]
            visitor(10, "AXStaticText"),
            visitor(11, "AXButton"),
            False,
        )[-1]
        poll = bridge.poll_conversation(1)
        self.assertIn("PROMPT", poll["chunks"])
        self.assertIn("FULL REPLY TEXT", poll["chunks"])

    def test_submit_while_busy_reports_chat_busy(self) -> None:
        bridge = self._bridge()
        bridge.cf = types.SimpleNamespace(CFRelease=lambda _ref: None)
        bridge._app_el = lambda pid: 1  # type: ignore[method-assign]
        bridge._find_main_window = lambda app: 2  # type: ignore[method-assign]
        bridge._has_stop_button = lambda win: True  # type: ignore[method-assign]
        ok, reason = bridge.write_prompt_and_submit(1, "hello")
        self.assertFalse(ok)
        self.assertEqual(reason, "chat_busy")


class TestComposerWriteIsSingle(unittest.TestCase):
    """A double AXValue write (clear + set) spins Gemini's SwiftUI accessibility graph;
    the prompt must be written in exactly one set."""

    def test_prompt_is_written_once_without_clearing(self) -> None:
        import contextlib

        import gemini_ax

        bridge = gemini_ax.MacOSAXBridge.__new__(gemini_ax.MacOSAXBridge)
        bridge.cf = types.SimpleNamespace(CFRelease=lambda _ref: None)
        prompt = "Reply with exactly: OK"
        sets: list[tuple[int, str, str]] = []
        state = {"sent": False}

        @contextlib.contextmanager
        def app_window(_pid):
            yield 1, 2

        @contextlib.contextmanager
        def scope(ref):
            yield ref

        bridge._app_window = app_window  # type: ignore[method-assign]
        bridge._cf_scope = scope  # type: ignore[method-assign]
        bridge._has_stop_button = lambda _win: False  # type: ignore[method-assign]
        bridge._find_composer = lambda _win: 10  # type: ignore[method-assign]
        bridge._set_str_attr = lambda el, name, value: (sets.append((el, name, value)), 0)[1]  # type: ignore[method-assign]
        bridge._get_str = lambda _el, name: "" if state["sent"] else (prompt if name == "AXValue" else "")  # type: ignore[method-assign]
        bridge._press_send_button = lambda _win: (state.__setitem__("sent", True), True)[1]  # type: ignore[method-assign]

        with patch.object(gemini_ax.time, "sleep", lambda _s: None):
            ok, reason = bridge.write_prompt_and_submit(1, prompt)

        self.assertTrue(ok)
        self.assertEqual(reason, "submitted_composer_cleared")
        self.assertEqual(sets, [(10, "AXValue", prompt)])


class TestR29Architecture(_StateTestCase):
    """Coverage for the extracted gemini_protocol module and refactored internals."""

    def test_protocol_module_and_reexports_stay_consistent(self) -> None:
        import gemini_ax
        import gemini_protocol as gp

        self.assertIs(gd.extract_gemini_reply, gp.extract_gemini_reply)
        self.assertIs(gd.build_framed_prompt, gp.build_framed_prompt)
        self.assertIs(gemini_ax.classify_title_hits, gp.classify_title_hits)
        self.assertIs(gemini_ax.titles_match, gp.titles_match)
        self.assertEqual(gp.ellipsis_stem("short…", "A very long title…"), "A very long title")
        self.assertEqual(gp.ellipsis_stem("short…", "plain title"), "")
        self.assertEqual(gp.strip_search_time_suffix("Weekly Sync、今天"), "Weekly Sync")
        self.assertEqual(gp.strip_search_time_suffix("A、B、C"), "A、B、C")

    def test_diagnostic_log_watcher_returns_bool_false_when_dir_missing(self) -> None:
        import gemini_ax

        watcher = gemini_ax.DiagnosticLogWatcher(Path(self.tmp.name) / "no-such-logs")
        result = watcher.read_updates()
        self.assertIs(result, False)

    def test_task_match_context_marker_and_own_title_rules(self) -> None:
        client = self._client()
        client.setup()
        client.save_alias("Logical", "Old Alias")

        framed = self._record("20261129-120000-abc123", "Logical", titleConfirmed=False)
        cands, own, marker = client._task_match_context(framed)
        self.assertEqual(cands, ["Old Alias", "Logical"])
        self.assertEqual(own, [])
        tid = "20261129-120000-abc123"
        self.assertEqual(
            marker,
            (
                f"{gd.SENTINEL_START_PREFIX}{tid}{gd.SENTINEL_SUFFIX}",
                f"{gd.SENTINEL_DONE_PREFIX}{tid}{gd.SENTINEL_SUFFIX}",
            ),
        )

        raw_short = self._record("t1", "Logical", rawMode=True, sentMessage="hi")
        _, _, marker_short = client._task_match_context(raw_short)
        self.assertEqual(marker_short, ())

        long_msg = "Please audit the state machine carefully and report every finding."
        raw_long = self._record("t2", "Logical", rawMode=True, sentMessage=long_msg)
        _, _, marker_long = client._task_match_context(raw_long)
        self.assertEqual(marker_long, (long_msg,))


class TestR29RenameRegressions(unittest.TestCase):
    """Regression coverage for the R29 rename helper extraction in gemini_ax."""

    def _bridge(self):
        import gemini_ax

        bridge = gemini_ax.MacOSAXBridge.__new__(gemini_ax.MacOSAXBridge)
        bridge.retained = []
        bridge.released = []
        bridge.cf = types.SimpleNamespace(
            CFRetain=lambda ref: bridge.retained.append(ref) or ref,
            CFRelease=lambda ref: bridge.released.append(ref),
            CFEqual=lambda a, b: a == b,
            CFGetTypeID=lambda _ref: 7,
            CFArrayGetTypeID=lambda: 7,
            CFArrayGetCount=lambda ref: len(ref),
            CFArrayGetValueAtIndex=lambda ref, idx: ref[idx],
        )
        bridge._attrs = {}
        bridge._attr = lambda name: name  # type: ignore[method-assign]
        bridge._cfstr = lambda text: f"cf:{text}"  # type: ignore[method-assign]
        bridge._k_true = True
        return bridge

    def test_find_rename_target_button_confirms_unique_and_rejects_deep_duplicate(self) -> None:
        bridge = self._bridge()
        bridge.get_window_title = lambda _pid: "Target Chat"  # type: ignore[method-assign]

        unique_rows = [(101, {"title": "Target Chat"})] + [
            (200 + i, {"title": f"Other {i}"}) for i in range(25)
        ]
        bridge._iter_sidebar_buttons = lambda _outline, max_items=None: (  # type: ignore[method-assign]
            unique_rows[:max_items] if max_items is not None else unique_rows
        )
        btn, wanted = bridge._find_rename_target_button(1, 99, "Fallback")
        self.assertEqual(btn, 101)
        self.assertEqual(wanted, "Target Chat")

        dup_rows = list(unique_rows) + [(999, {"title": "Target Chat"})]
        bridge._iter_sidebar_buttons = lambda _outline, max_items=None: (  # type: ignore[method-assign]
            dup_rows[:max_items] if max_items is not None else dup_rows
        )
        with patch("time.sleep"):
            btn_dup, _ = bridge._find_rename_target_button(1, 99, "Fallback")
        self.assertIsNone(btn_dup)

    def test_find_rename_target_button_accepts_unique_ellipsis_row(self) -> None:
        bridge = self._bridge()
        bridge.get_window_title = lambda _pid: "A very long conversation title that continues"  # type: ignore[method-assign]
        rows = [(301, {"title": "A very long conversation title…"})]
        bridge._iter_sidebar_buttons = lambda _outline, max_items=None: rows  # type: ignore[method-assign]
        btn, _ = bridge._find_rename_target_button(1, 99, "Fallback")
        self.assertEqual(btn, 301)

    def test_open_rename_menu_and_press_handles_present_and_missing_item(self) -> None:
        bridge = self._bridge()
        actions: list[tuple[int, str]] = []
        bridge.perform_action = lambda el, action="AXPress": actions.append((el, action)) or 0  # type: ignore[method-assign]
        bridge._get_str = lambda el, name: "重命名…" if (el == 501 and name == "AXTitle") else ""  # type: ignore[method-assign]

        def fake_find_found(root, pred, **_kwargs):
            if root == 10:
                return 500
            if root == 500:
                return 501
            return None

        bridge._find_element = fake_find_found  # type: ignore[method-assign]
        self.assertTrue(bridge._open_rename_menu_and_press(2, 10))
        self.assertIn((501, "AXPress"), actions)

        actions.clear()

        def fake_find_missing(root, pred, **_kwargs):
            return 500 if root == 10 else None

        bridge._find_element = fake_find_missing  # type: ignore[method-assign]
        with patch("time.sleep"):
            # Shorten deadline inside _open_rename_menu_and_press by advancing monotonic on poll
            ticks = iter([0.0, 0.1, 2.0])
            with patch("time.monotonic", side_effect=lambda: next(ticks, 2.0)):
                self.assertFalse(bridge._open_rename_menu_and_press(2, 10))
        self.assertNotIn((501, "AXPress"), actions)

    def test_submit_rename_dialog_skips_search_fields_and_presses_confirm(self) -> None:
        bridge = self._bridge()
        set_calls: list[tuple[int, str, object]] = []
        pressed: list[int] = []
        bridge.ax = types.SimpleNamespace(
            AXUIElementSetAttributeValue=lambda el, attr, val: set_calls.append((el, attr, val)) or 0
        )
        bridge.perform_action = lambda el, action="AXPress": pressed.append(el) or 0  # type: ignore[method-assign]
        bridge._copy_attr = lambda el, name: None  # type: ignore[method-assign]

        attrs = {
            (20, "AXRole"): "AXTextField",
            (20, "AXIdentifier"): "gemini_search_text_field",
            (21, "AXRole"): "AXTextField",
            (21, "AXIdentifier"): "",
            (22, "AXRole"): "AXButton",
            (22, "AXIdentifier"): "action-button-1",
        }
        bridge._get_str = lambda el, name: attrs.get((el, name), "")  # type: ignore[method-assign]

        def fake_find(root, pred, **_kwargs):
            for el in (20, 21, 22):
                if pred(el, attrs[(el, "AXRole")]):
                    return el
            return None

        bridge._find_element = fake_find  # type: ignore[method-assign]
        self.assertTrue(bridge._submit_rename_dialog(1, 2, "New Title"))
        self.assertIn((21, "AXValue", "cf:New Title"), set_calls)
        self.assertEqual(pressed, [22])

    def test_submit_rename_dialog_stops_at_an_editor_without_confirm(self) -> None:
        bridge = self._bridge()
        bridge._rename_dialog_containers = lambda _app, _win: [3, 4]  # type: ignore[method-assign]
        visited: list[int] = []

        def fake_fill(container: int, _new_title: str) -> bool:
            visited.append(container)
            return False

        bridge._fill_and_confirm_rename = fake_fill  # type: ignore[method-assign]
        with patch("time.sleep"), patch("time.monotonic", side_effect=[0.0, 0.1, 2.0]):
            self.assertFalse(bridge._submit_rename_dialog(1, 2, "New Title"))
        self.assertEqual(visited, [3], "must not try another container's confirm button")

    def test_rename_conversation_noop_and_orchestration(self) -> None:
        bridge = self._bridge()
        self.assertEqual(bridge.rename_conversation(1, "Same", "Same"), (True, "Same"))

        bridge._app_el = lambda _pid: 1  # type: ignore[method-assign]
        bridge._find_main_window = lambda _app: 2  # type: ignore[method-assign]
        bridge._ensure_sidebar_open = lambda _pid, _win: 3  # type: ignore[method-assign]
        bridge._find_rename_target_button = lambda _pid, _out, cur: (10, cur)  # type: ignore[method-assign]
        bridge._open_rename_menu_and_press = lambda _win, _btn: True  # type: ignore[method-assign]
        bridge._submit_rename_dialog = lambda _app, _win, _new: True  # type: ignore[method-assign]
        bridge.get_window_title = lambda _pid: "Renamed Chat"  # type: ignore[method-assign]

        ok, final = bridge.rename_conversation(1, "Old Chat", "Renamed Chat")
        self.assertTrue(ok)
        self.assertEqual(final, "Renamed Chat")


if __name__ == "__main__":
    unittest.main()
