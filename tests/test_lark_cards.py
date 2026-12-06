"""Unit tests for Card 2.0 formatting, progress patching, approval cards, and standalone delivery."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.util
import itertools
import json
from pathlib import Path
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extensions" / "lark-topics"
PACKAGE = "lark_cards_test_pkg"


@dataclass
class SendResult:
    success: bool
    message_id: str | None = None
    error: str | None = None
    raw_response: object = None


class FakeLarkMessageApi:
    def __init__(self, parent: "RichFakeFeishuAdapter"):
        self.parent = parent

    def patch(self, request):
        content = getattr(getattr(request, "request_body", None), "content", "")
        message_id = getattr(request, "message_id", "")
        self.parent.patched.append((message_id, json.loads(content)))
        if self.parent.patch_results:
            outcome = self.parent.patch_results.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return SimpleNamespace(success=lambda: True, code=0, msg="ok", data=SimpleNamespace(message_id=message_id))


class RichFakeFeishuAdapter:
    MAX_MESSAGE_LENGTH = 8000
    _EA_CARD_ACTIONS = {"once": "approve_once", "session": "approve_session", "always": "approve_always", "deny": "deny"}

    def __init__(self, config):
        self.config = config
        self._app_id = "cli_demo"
        self._approval_counter = itertools.count(1)
        self._update_prompt_counter = itertools.count(1)
        self._approval_state = {}
        self._update_prompt_state = {}
        self.patched = []
        self.patch_results = []
        self.raw_sent = []
        self.raw_results = []
        self.super_sent = []
        self.super_edited = []
        self.completions = []
        self._client = SimpleNamespace(
            im=SimpleNamespace(
                v1=SimpleNamespace(
                    message=FakeLarkMessageApi(self),
                )
            )
        )

    def format_message(self, content):
        return (content or "").strip()

    @staticmethod
    def _response_succeeded(response):
        return bool(response and getattr(response, "success", lambda: False)())

    def _finalize_send_result(self, response, default_message):
        if not self._response_succeeded(response):
            code = getattr(response, "code", "unknown")
            msg = getattr(response, "msg", default_message)
            return SendResult(success=False, error=f"[{code}] {msg}", raw_response=response)
        data = getattr(response, "data", None)
        return SendResult(success=True, message_id=getattr(data, "message_id", None), raw_response=response)

    async def _run_blocking(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _feishu_send_with_retry(self, *, chat_id, msg_type, payload, reply_to, metadata):
        return await self._send_raw_message(
            chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_to, metadata=metadata,
        )

    async def _send_raw_message(self, *, chat_id, msg_type, payload, reply_to, metadata):
        self.raw_sent.append((chat_id, msg_type, json.loads(payload) if msg_type == "interactive" else payload, reply_to, metadata))
        if self.raw_results:
            item = self.raw_results.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        msg_id = f"om_raw_{len(self.raw_sent)}"
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id=msg_id, thread_id="omt_test", root_id="om_root"),
        )

    async def _send_interactive_card(self, chat_id, card, metadata, failure_message, *, state_map, state_id, session_key):
        response = await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="interactive", payload=json.dumps(card, ensure_ascii=False),
            reply_to=None, metadata=metadata,
        )
        result = self._finalize_send_result(response, failure_message)
        if result.success:
            state_map[state_id] = {"session_key": session_key, "message_id": result.message_id or "", "chat_id": chat_id}
        return result

    @staticmethod
    def _ea_deadline_line():
        return "超时（300 秒）未点击将自动拒绝。"

    @staticmethod
    def _card_response(card_data=None):
        return card_data

    def _validate_card_action(self, *, event, state, label, ident):
        return ("ou_admin", state.get("chat_id", "chat"), "Admin")

    @staticmethod
    def _write_update_prompt_response(answer):
        pass

    def _submit_on_loop(self, loop, coro):
        coro.close()
        return True

    async def _resolve_update_prompt(self, prompt_id, answer, user_name, *, open_id="", chat_id=""):
        pass

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.super_sent.append((chat_id, content, reply_to, metadata))
        return SendResult(True, f"om_super_{len(self.super_sent)}")

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None):
        self.super_edited.append((chat_id, message_id, content, finalize))
        return SendResult(True, message_id)

    async def on_processing_complete(self, event, outcome):
        self.completions.append((event, outcome))


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_bundle():
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(EXTENSION)]
    gateway = types.ModuleType("gateway")
    gateway.__path__ = []
    platforms = types.ModuleType("gateway.platforms")
    platforms.__path__ = []
    base = types.ModuleType("gateway.platforms.base")
    base.SendResult = SendResult
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: ROOT
    plugins = types.ModuleType("plugins")
    plugins.__path__ = []
    plugin_platforms = types.ModuleType("plugins.platforms")
    plugin_platforms.__path__ = []
    feishu = types.ModuleType("plugins.platforms.feishu")
    feishu.__path__ = []
    official = types.ModuleType("plugins.platforms.feishu.adapter")
    official.FeishuAdapter = RichFakeFeishuAdapter
    official._load_lark_oapi = lambda: True
    official._sdk_domain = lambda name: "lark"
    official.send_error = lambda msg: {"error": msg}

    modules = {
        PACKAGE: package,
        "gateway": gateway,
        "gateway.platforms": platforms,
        "gateway.platforms.base": base,
        "hermes_constants": constants,
        "plugins": plugins,
        "plugins.platforms": plugin_platforms,
        "plugins.platforms.feishu": feishu,
        "plugins.platforms.feishu.adapter": official,
    }
    with patch.dict(sys.modules, modules):
        cards = _load_module(f"{PACKAGE}.cards", EXTENSION / "cards.py")
        replies = _load_module(f"{PACKAGE}.replies", EXTENSION / "replies.py")
        routing = _load_module(f"{PACKAGE}.routing", EXTENSION / "routing.py")
        adapter = _load_module(f"{PACKAGE}.adapter", EXTENSION / "adapter.py")
        init_mod = _load_module(f"{PACKAGE}.__init__", EXTENSION / "__init__.py")
        return cards, replies, routing, adapter, init_mod, modules


cards, replies, routing, adapter_mod, init_mod, _fake_modules = _load_bundle()
LarkTopicAdapter = adapter_mod.LarkTopicAdapter


class CardBuilderTest(unittest.TestCase):
    def test_short_plain_reply_skips_card(self):
        self.assertFalse(cards.should_use_reply_card("收到，今天 18:00 同步一下。"))
        self.assertIsNone(cards.build_reply_card("OK，没问题！"))

    def test_code_fence_table_or_details_does_not_trigger_card(self):
        fenced = (
            "这是一个示例：\n\n"
            "```markdown\n"
            "| A | B |\n"
            "| --- | --- |\n"
            "| 1 | 2 |\n"
            "<details><summary>demo</summary>x</details>\n"
            "```"
        )
        self.assertFalse(cards.should_use_reply_card(fenced))

    def test_markdown_table_builds_fill_card_with_native_table(self):
        md = (
            "### 状态对比\n\n"
            "| 模块 | 状态 | 说明 |\n"
            "| --- | --- | --- |\n"
            "| lark-topics | 已完成 | 支持 Card 2.0 |\n"
            "| Core | 未改动 | 保持零补丁 |"
        )
        card = cards.build_reply_card(md)
        self.assertIsNotNone(card)
        self.assertEqual(card["schema"], "2.0")
        self.assertNotIn("header", card)
        self.assertEqual(card["config"]["width_mode"], "fill")
        elems = card["body"]["elements"]
        self.assertEqual(elems[0]["tag"], "markdown")
        self.assertEqual(elems[0]["content"], "**状态对比**")
        table = elems[1]
        self.assertEqual(table["tag"], "table")
        self.assertEqual(table["page_size"], 2)
        self.assertEqual([c["display_name"] for c in table["columns"]], ["模块", "状态", "说明"])
        self.assertEqual(table["rows"][0], {"c0": "lark-topics", "c1": "已完成", "c2": "支持 Card 2.0"})

    def test_details_block_converts_nested_table_to_list(self):
        md = (
            "结论如下：\n\n"
            "<details><summary>展开查看命令明细</summary>\n\n"
            "| 步骤 | 输出 |\n"
            "| --- | --- |\n"
            "| check | ok |\n"
            "</details>"
        )
        card = cards.build_reply_card(md)
        self.assertIsNotNone(card)
        self.assertEqual(card["config"]["width_mode"], "default")
        panel = [e for e in card["body"]["elements"] if e["tag"] == "collapsible_panel"][0]
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["header"]["title"]["content"], "展开查看命令明细")
        inner = panel["elements"][0]["content"]
        self.assertIn("**步骤**：check · **输出**：ok", inner)
        self.assertNotIn("| --- |", inner)

    def test_details_block_with_fenced_code_block_creates_collapsible_panel(self):
        md = (
            "结论如下：\n\n"
            "| 项 | 值 |\n"
            "| --- | --- |\n"
            "| A | 1 |\n\n"
            "<details><summary>展开查看细节</summary>\n\n"
            "```bash\n"
            "$ date\n"
            "Sun Dec 6 06:40:16 UTC 2026\n"
            "</details>\n"
            "```\n\n"
            "</details>\n\n"
            "补充说明"
        )
        card = cards.build_reply_card(md)
        self.assertIsNotNone(card)
        tags = [e["tag"] for e in card["body"]["elements"]]
        self.assertEqual(tags, ["markdown", "table", "collapsible_panel", "markdown"])
        panel = card["body"]["elements"][2]
        self.assertEqual(panel["header"]["title"]["content"], "展开查看细节")
        self.assertIn("```bash", panel["elements"][0]["content"])
        self.assertIn("</details>", panel["elements"][0]["content"])

    def test_more_than_five_tables_spills_extra_tables_to_lists(self):
        sections = []
        for idx in range(7):
            sections.append(f"## 表 {idx + 1}\n| K | V |\n| --- | --- |\n| a{idx} | b{idx} |")
        card = cards.build_reply_card("\n\n".join(sections))
        self.assertIsNotNone(card)
        tables = [e for e in card["body"]["elements"] if e["tag"] == "table"]
        self.assertEqual(len(tables), 5)
        tail_md = "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")
        self.assertIn("**K**：a5 · **V**：b5", tail_md)
        self.assertIn("**K**：a6 · **V**：b6", tail_md)

    def test_long_structured_reply_uses_card_and_softens_headings(self):
        long_text = (
            "# 总体结论\n\n"
            + ("这是正文段落，用来描述背景和当前情况，内容较多以便触发长多节结构判断。" * 8)
            + "\n\n## 详细建议\n\n"
            + ("另一段具体建议，说明验收与后续计划安排。" * 8)
        )
        self.assertTrue(cards.should_use_reply_card(long_text))
        card = cards.build_reply_card(long_text)
        self.assertIsNotNone(card)
        md_text = card["body"]["elements"][0]["content"]
        self.assertIn("**总体结论**", md_text)
        self.assertIn("**详细建议**", md_text)
        self.assertNotIn("# 总体结论", md_text)

    def test_oversized_reply_splits_under_card_byte_limit(self):
        rows = "\n".join(f"| row_{i} | " + ("中文数据内容_" * 15) + f" {i} |" for i in range(120))
        huge = "## 数据汇总\n\n| 编号 | 详情 |\n| --- | --- |\n" + rows
        chunks = cards.split_reply_for_cards(huge, max_chars=8000, max_card_bytes=8000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            card = cards.build_reply_card(chunk, force=True, max_card_bytes=8000) or cards.build_simple_markdown_card(chunk)
            self.assertLessEqual(cards.card_byte_size(card), 8000)

    def test_approval_cards_and_tag_colors_follow_card_2_spec(self):
        pending = cards.build_exec_approval_card(
            title="⚠️ 需要执行审批",
            command="rm -rf /tmp/test",
            reason="危险删除操作",
            deadline_text="超时自动拒绝",
            actions=[("批准一次", "approve_once", "primary"), ("拒绝", "deny", "danger")],
            approval_id=9,
            smart_denied=True,
        )
        self.assertEqual(pending["schema"], "2.0")
        self.assertEqual(pending["header"]["template"], "orange")
        self.assertEqual(pending["header"]["icon"]["token"], "approval_colorful")
        buttons = [col["elements"][0] for col in pending["body"]["elements"][-1]["columns"]]
        self.assertEqual(buttons[0]["type"], "primary_filled")
        self.assertEqual(buttons[0]["behaviors"][0]["type"], "callback")
        self.assertEqual(buttons[0]["behaviors"][0]["value"], {"hermes_action": "approve_once", "approval_id": 9})
        self.assertEqual(buttons[1]["type"], "danger")

        resolved = cards.build_resolved_approval_card(
            choice="once", user_name="Liu", command="rm -rf /tmp/test", reason="危险删除操作",
        )
        self.assertEqual(resolved["schema"], "2.0")
        self.assertEqual(resolved["header"]["template"], "green")
        panel = [e for e in resolved["body"]["elements"] if e["tag"] == "collapsible_panel"][0]
        self.assertFalse(panel["expanded"])
        self.assertIn("rm -rf /tmp/test", panel["elements"][0]["content"])

        expired = cards.build_expired_approval_card(command="rm -rf /tmp/test", reason="危险删除操作")
        self.assertEqual(expired["header"]["text_tag_list"][0]["color"], "neutral")
        self.assertEqual(expired["body"]["elements"][1]["tag"], "collapsible_panel")


class AdapterCardFlowTest(unittest.IsolatedAsyncioTestCase):
    def make_adapter(self):
        store = SimpleNamespace(
            plan_outbound=lambda **kwargs: SimpleNamespace(
                mode="official", thread_id=kwargs.get("metadata_thread_id"),
                reply_to=kwargs.get("reply_to"), discussion_key=None, error=None,
            )
        )
        return LarkTopicAdapter(object(), store=store)

    async def test_short_reply_without_progress_uses_post_text_not_card(self):
        adapter = self.make_adapter()
        replies.begin("ev_short")
        res = await adapter.send("oc_chat", "好的，没问题！", metadata={"notify": True})
        self.assertTrue(res.success)
        self.assertEqual(len(adapter.raw_sent), 0)
        self.assertEqual(len(adapter.super_sent), 1)

    async def test_structured_reply_without_progress_sends_card_2_and_falls_back_on_error(self):
        adapter = self.make_adapter()
        table_md = "| 项 | 值 |\n| --- | --- |\n| A | 1 |"
        replies.begin("ev_card")
        res = await adapter.send("oc_chat", table_md, metadata={"notify": True})
        self.assertTrue(res.success)
        self.assertEqual(adapter.raw_sent[0][1], "interactive")
        self.assertEqual(adapter.raw_sent[0][2]["schema"], "2.0")

        # Simulate API card rejection -> falls back cleanly to super().send
        adapter.raw_results = [SimpleNamespace(success=lambda: False, code=230001, msg="bad card", data=None)]
        replies.begin("ev_fallback")
        res2 = await adapter.send("oc_chat", table_md, metadata={"notify": True})
        self.assertTrue(res2.success)
        self.assertEqual(len(adapter.super_sent), 1)

    async def test_topic_send_refusal_never_falls_back_to_super_send(self):
        adapter = self.make_adapter()
        refusal = adapter_mod.TopicSendRefusal("missing topic anchor")
        adapter.raw_results = [refusal]
        replies.begin("ev_refuse")
        res = await adapter.send("oc_chat", "| A | B |\n| --- | --- |\n| 1 | 2 |", metadata={"notify": True})
        self.assertFalse(res.success)
        self.assertEqual(len(adapter.super_sent), 0)

    async def test_progress_creates_card_patches_progress_and_final_table_in_one_message(self):
        adapter = self.make_adapter()
        replies.begin("ev_progress")

        p1 = await adapter.send("oc_chat", "正在读取文件...")
        self.assertTrue(p1.success)
        self.assertTrue(replies.current().is_card)
        self.assertEqual(adapter.raw_sent[0][1], "interactive")
        self.assertIn("处理中", json.dumps(adapter.raw_sent[0][2], ensure_ascii=False))

        p2 = await adapter.send("oc_chat", "正在执行检查...")
        self.assertTrue(p2.success)
        self.assertEqual(len(adapter.raw_sent), 1)
        self.assertEqual(len(adapter.patched), 1)
        self.assertEqual(adapter.patched[0][0], "om_raw_1")

        final_md = "| 测试项 | 结果 |\n| --- | --- |\n| 单测 | 通过 |\n\n<details><summary>日志</summary>ok</details>"
        fin = await adapter.send("oc_chat", final_md, metadata={"notify": True})
        self.assertTrue(fin.success)
        self.assertEqual(fin.message_id, "om_raw_1")
        self.assertEqual(len(adapter.raw_sent), 1)
        self.assertEqual(len(adapter.patched), 2)
        final_card = adapter.patched[-1][1]
        self.assertEqual(final_card["schema"], "2.0")
        tags = [e["tag"] for e in final_card["body"]["elements"]]
        self.assertEqual(tags, ["table", "collapsible_panel"])
        self.assertEqual(adapter.super_edited, [])

    async def test_progress_final_patch_retries_with_simple_card_if_complex_card_fails(self):
        adapter = self.make_adapter()
        replies.begin("ev_retry_simple")
        await adapter.send("oc_chat", "正在运行...")
        adapter.patch_results = [
            SimpleNamespace(success=lambda: False, code=230099, msg="complex error", data=None),
            SimpleNamespace(success=lambda: True, code=0, msg="ok", data=SimpleNamespace(message_id="om_raw_1")),
        ]
        final_md = "| A | B |\n| --- | --- |\n| 1 | 2 |"
        fin = await adapter.send("oc_chat", final_md, metadata={"notify": True})
        self.assertTrue(fin.success)
        self.assertEqual(len(adapter.patched), 2)
        self.assertEqual(adapter.patched[1][1]["body"]["elements"][0]["tag"], "markdown")

    async def test_cancelled_and_failed_progress_cards_patch_status_without_update(self):
        for outcome, expected_tag in [("cancelled", "已停止"), ("failure", "未完成")]:
            with self.subTest(outcome=outcome):
                adapter = self.make_adapter()
                replies.begin(f"ev_{outcome}")
                await adapter.send("oc_chat", "正在处理...")
                event = SimpleNamespace(message_id=f"ev_{outcome}", source=SimpleNamespace(chat_id="oc_chat"))
                await adapter.on_processing_complete(event, outcome)
                self.assertEqual(adapter.super_edited, [])
                self.assertEqual(len(adapter.patched), 1)
                self.assertIn(expected_tag, json.dumps(adapter.patched[0][1], ensure_ascii=False))

    async def test_exec_approval_prompt_and_update_prompt_preserve_details_after_click(self):
        adapter = self.make_adapter()
        approval_mod = types.ModuleType("tools.approval")
        approval_mod.resolve_gateway_approval = lambda session_key, choice, request_id=None: 1
        tools_mod = types.ModuleType("tools")
        tools_mod.approval = approval_mod
        prompt = SimpleNamespace(
            chat_id="oc_chat",
            session_key="sess_1",
            command="cat /etc/hosts",
            description="读取系统文件",
            smart_denied=False,
            text="cat /etc/hosts",
            actions=[("批准一次", "once", "primary"), ("拒绝", "deny", "danger")],
            metadata={"exec_approval_request_id": "req_1", "thread_id": "omt_1"},
        )
        sent = await adapter._send_exec_approval_prompt(prompt)
        self.assertTrue(sent.success)
        card = adapter.raw_sent[0][2]
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(adapter._approval_state[1]["command"], "cat /etc/hosts")

        approval_event = SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_admin"),
            context=SimpleNamespace(open_chat_id="oc_chat", open_message_id=sent.message_id),
        )
        with patch.dict(sys.modules, {"tools": tools_mod, "tools.approval": approval_mod}):
            locked = adapter._handle_approval_card_action(
                event=approval_event, action_value={"approval_id": 1, "hermes_action": "approve_once"}, loop=None,
            )
        self.assertEqual(locked["schema"], "2.0")
        self.assertEqual(locked["header"]["template"], "green")
        self.assertIn("cat /etc/hosts", json.dumps(locked["body"]["elements"], ensure_ascii=False))

        up_sent = await adapter.send_update_prompt("oc_chat", "将升级至最新版本", default="y", session_key="sess_1")
        self.assertTrue(up_sent.success)
        up_card = adapter.raw_sent[1][2]
        self.assertEqual(up_card["schema"], "2.0")
        event = SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_admin"),
            context=SimpleNamespace(open_chat_id="oc_chat", open_message_id=up_sent.message_id),
        )
        resolved = adapter._handle_update_prompt_card_action(
            event=event, action_value={"update_prompt_id": 1, "hermes_update_prompt_action": "y"}, loop=None,
        )
        self.assertEqual(resolved["schema"], "2.0")
        self.assertEqual(resolved["header"]["template"], "green")
        self.assertIn("将升级至最新版本", json.dumps(resolved["body"]["elements"], ensure_ascii=False))

    async def test_card_progress_respects_eighteen_edit_budget_and_splits_long_final(self):
        adapter = self.make_adapter()
        adapter.MAX_MESSAGE_LENGTH = 80
        replies.begin("ev_budget")
        await adapter.send("oc_chat", "开始")
        for idx in range(20):
            await adapter.send("oc_chat", f"步骤 {idx}")
        self.assertEqual(len(adapter.patched), 18)

        long_final = "## 第一节\n\n" + ("这是很长的说明。" * 8) + "\n\n## 第二节\n\n" + ("这是第二段很长的说明。" * 8)
        fin = await adapter.send("oc_chat", long_final, metadata={"notify": True})
        self.assertTrue(fin.success)
        self.assertEqual(len(adapter.patched), 19)
        self.assertGreater(len(adapter.raw_sent), 1)
        for sent_item in adapter.raw_sent[1:]:
            self.assertEqual(sent_item[1], "interactive")

    async def test_standalone_send_and_pre_llm_call_hook(self):
        # Hook only applies to feishu
        self.assertEqual(init_mod._on_lark_turn(platform="feishu"), {"context": cards.LARK_STYLE_GUIDANCE})
        self.assertIsNone(init_mod._on_lark_turn(platform="telegram"))

        created_adapters = []

        class StubTopicAdapter(RichFakeFeishuAdapter):
            def __init__(self, config):
                super().__init__(config)
                created_adapters.append(self)

            def _build_lark_client(self, domain):
                return self._client

            async def send(self, chat_id, content, reply_to=None, metadata=None):
                return await LarkTopicAdapter._send_formatted(self, chat_id, content, reply_to=reply_to, metadata=metadata)

            def _supports_card_transport(self):
                return True

            def _is_topic_refusal(self, result):
                return False

            async def _send_card_message(self, chat_id, card, *, reply_to, metadata):
                return await LarkTopicAdapter._send_card_message(self, chat_id, card, reply_to=reply_to, metadata=metadata)

            async def _send_single_card_or_fallback(self, chat_id, chunk, *, reply_to, metadata):
                return await LarkTopicAdapter._send_single_card_or_fallback(
                    self, chat_id, chunk, reply_to=reply_to, metadata=metadata
                )

        with patch.dict(sys.modules, _fake_modules), patch.object(adapter_mod, "LarkTopicAdapter", StubTopicAdapter):
            result = await adapter_mod.standalone_send(
                object(), "oc_group", "| 任务 | 状态 |\n| --- | --- |\n| 日报 | 完成 |", thread_id="omt_cron",
            )
        self.assertTrue(result["success"])
        self.assertEqual(created_adapters[0].raw_sent[0][1], "interactive")
        self.assertEqual(created_adapters[0].raw_sent[0][4], {"thread_id": "omt_cron"})


if __name__ == "__main__":
    unittest.main()
