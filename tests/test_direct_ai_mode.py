"""Tests for Direct AI / ACP Harness reply mode, persona, optional tools/workspace, and corpus isolation."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from relic.domain.harness import validate_harness_config
from relic.domain.inference import InferenceError, InferenceRequest, RouteTarget, ToolCallRejectedError
from relic.domain.pipeline import TurnContext
from relic.domain.settings import (
    PERSONA_MAX_LENGTH,
    default_settings_dict,
    normalize_settings,
    validate_settings,
)
from relic.pipeline.decision import (
    CharacterEngine,
    DecisionCoordinator,
    build_corpus_catalog,
    build_sticker_catalog,
    parse_ai_reply,
)
from relic.providers.acp_pool import AcpHarnessPool
from relic.providers.media import save_sticker_bytes
from relic.runtime.bot_engine import BotEngine
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import fake_text_resp, make_png_bytes
from tests.mock_acp import entry

MUT_HEADERS = {"X-Relic": "1"}


class TestDirectAISettingsAndParser(unittest.TestCase):
    def test_settings_validation_and_legacy_normalization(self) -> None:
        st = default_settings_dict()
        self.assertEqual(st["reply_mode"], "corpus")
        self.assertFalse(st["allow_harness_tools"])
        self.assertEqual(st["harness_workspace"], "")

        # Legacy v2 payload without new fields upgrades cleanly with safe defaults
        legacy = {
            "schema_version": 2,
            "live_reply": True,
            "persona": "老设定",
        }
        norm = normalize_settings(legacy, strict=True)
        self.assertEqual(norm["reply_mode"], "corpus")
        self.assertFalse(norm["allow_harness_tools"])
        self.assertEqual(norm["harness_workspace"], "")

        # Valid AI mode with long persona and absolute workspace
        ai_st = default_settings_dict()
        ai_st["reply_mode"] = "ai"
        ai_st["allow_harness_tools"] = True
        ai_st["harness_workspace"] = "/tmp/relic-ws"
        ai_st["persona"] = "人" * PERSONA_MAX_LENGTH
        validated = validate_settings(ai_st, set())
        self.assertEqual(validated["reply_mode"], "ai")
        self.assertTrue(validated["allow_harness_tools"])
        self.assertEqual(validated["harness_workspace"], "/tmp/relic-ws")
        self.assertEqual(len(validated["persona"]), PERSONA_MAX_LENGTH)

        # Invalid cases rejected
        for mutate in (
            lambda d: d.update(reply_mode="hybrid"),
            lambda d: d.update(allow_harness_tools="yes"),
            lambda d: d.update(harness_workspace="relative/path"),
            lambda d: d.update(harness_workspace="/tmp/../etc"),
            lambda d: d.update(harness_workspace="/tmp/bad\npath"),
            lambda d: d.update(persona="超" * (PERSONA_MAX_LENGTH + 1)),
        ):
            bad = default_settings_dict()
            mutate(bad)
            with self.assertRaises(ValueError):
                validate_settings(bad, set())

    def test_turn_context_strips_tools_in_corpus_mode(self) -> None:
        ctx = TurnContext(
            bot_id="b1",
            bot_name="小蓝",
            chat_key="10001",
            rows=[("1", "甲", "你好")],
            direct=True,
            reply_mode="corpus",
            allow_tools=True,
            workspace_dir="/tmp",
        )
        self.assertEqual(ctx.reply_mode, "corpus")
        self.assertFalse(ctx.allow_tools)
        self.assertEqual(ctx.workspace_dir, "")

    def test_parse_ai_reply_bubbles_code_blocks_stickers_and_silent(self) -> None:
        stickers = build_sticker_catalog({"stk_cat": "摊手的猫", "stk_dog": "开心小狗"})

        # Explicit silent only when allow_silent=True
        res_silent = parse_ai_reply("<think>思考中</think>\n沉默", stickers, allow_silent=True)
        self.assertTrue(res_silent.explicit_silent)
        self.assertEqual(res_silent.items, [])

        res_direct_silent = parse_ai_reply("沉默", stickers, allow_silent=False)
        self.assertFalse(res_direct_silent.explicit_silent)
        self.assertEqual(res_direct_silent.items, [{"type": "text", "text": "沉默"}])

        # Multi-bubble with sticker + overflow merging
        raw = "<think>内省</think>第一句\n第二句\nE1: 摊手的猫\n第三句\n第四句"
        parsed = parse_ai_reply(raw, stickers, max_bubbles=3)
        self.assertEqual(parsed.text_count, 3)
        self.assertEqual(parsed.sticker_count, 1)
        self.assertEqual(
            parsed.items,
            [
                {"type": "text", "text": "第一句"},
                {"type": "text", "text": "第二句"},
                {"type": "sticker", "id": "stk_cat"},
                {"type": "text", "text": "第三句\n第四句"},
            ],
        )

        # Avoided sticker dropped, text preserved
        parsed_avoid = parse_ai_reply(
            "看看这个\nE1: 摊手的猫", stickers, max_bubbles=3, avoid_sticker_ids={"stk_cat"}
        )
        self.assertTrue(parsed_avoid.avoided_sticker_dropped)
        self.assertEqual(parsed_avoid.items, [{"type": "text", "text": "看看这个"}])

        # Fenced code block stays intact
        code_reply = "给你写好了\n\n```python\ndef add(a, b):\n    return a + b\n```"
        parsed_code = parse_ai_reply(code_reply, stickers, max_bubbles=4)
        self.assertEqual(len(parsed_code.items), 2)
        self.assertIn("def add(a, b):\n    return a + b", parsed_code.items[1]["text"])

        # Single-bubble mode keeps whole reply intact
        parsed_single = parse_ai_reply("第一行\n\n第二行", stickers, max_bubbles=1)
        self.assertEqual(parsed_single.items, [{"type": "text", "text": "第一行\n\n第二行"}])

        # Unclosed or unmatched <think> outside fences rejected safely; nested <think> stripped; <think> inside code kept
        unclosed = parse_ai_reply("<think>未闭合的内心独白", stickers)
        self.assertTrue(unclosed.malformed_thinking)
        self.assertEqual(unclosed.items, [])

        unmatched_close = parse_ai_reply("普通回复</think>", stickers)
        self.assertTrue(unmatched_close.malformed_thinking)

        nested = parse_ai_reply("<think>外层<think>内层</think>继续</think>最终回复", stickers)
        self.assertFalse(nested.malformed_thinking)
        self.assertEqual(nested.items, [{"type": "text", "text": "最终回复"}])

        fenced_think = parse_ai_reply("```xml\n<think>示例代码</think>\n```", stickers)
        self.assertFalse(fenced_think.malformed_thinking)
        self.assertIn("<think>示例代码</think>", fenced_think.items[0]["text"])

        # Code fence inside <think> containing literal </think> must NOT prematurely close outer <think>
        fence_inside_think = parse_ai_reply(
            "<think>\n示例\n```xml\n</think>\n```\n内部草稿\n</think>\n实际回答",
            stickers,
        )
        self.assertFalse(fence_inside_think.malformed_thinking)
        self.assertEqual(fence_inside_think.items, [{"type": "text", "text": "实际回答"}])

        # Inline backtick code on single line must NOT swallow following <think>
        inline_ticks = parse_ai_reply("看下 ```code``` 吧\n<think>未闭合", stickers)
        self.assertTrue(inline_ticks.malformed_thinking)

        # Mismatched closing tag rejected
        mismatched = parse_ai_reply("<think>内部</reasoning>回答", stickers)
        self.assertTrue(mismatched.malformed_thinking)

        # Multi-line think tags stripped cleanly without leaking internal draft
        multiline_think = parse_ai_reply("<think\n>internal\n</think\n>最终回答", stickers)
        self.assertFalse(multiline_think.malformed_thinking)
        self.assertEqual(multiline_think.items, [{"type": "text", "text": "最终回答"}])

        # Nested fence-like line with info string inside outer code block must NOT close the fence
        nested_lang_fence = parse_ai_reply(
            "```markdown\n```python\nE1: 摊手的猫\n```\n```",
            stickers,
            max_bubbles=4,
        )
        self.assertEqual(nested_lang_fence.sticker_count, 0)
        self.assertIn("E1: 摊手的猫", nested_lang_fence.items[0]["text"])

        # Long 16-backtick fence clipping stays strictly within MAX_AI_BUBBLE_CHARS
        long_fence = ("`" * 16) + "py\n" + ("x" * 2500) + "\n" + ("`" * 16)
        clipped = parse_ai_reply(long_fence, stickers, max_bubbles=1)
        self.assertLessEqual(len(clipped.items[0]["text"]), 2000)
        self.assertTrue(clipped.items[0]["text"].endswith("`" * 16))

        # Huge sticker number does not raise ValueError
        huge_num = parse_ai_reply("E" + ("9" * 4500) + "\n正常文本", stickers)
        self.assertEqual(huge_num.items[-1]["text"], "正常文本")

        # Sticker order never distorted when max_bubbles=1 has text-sticker-text
        sandwiched = parse_ai_reply("甲\nE1: 摊手的猫\n乙", stickers, max_bubbles=1)
        self.assertEqual(sandwiched.items, [{"type": "text", "text": "甲\n乙"}])


class TestDirectAIEngineAndAcpTools(unittest.IsolatedAsyncioTestCase):
    async def test_ai_mode_works_without_corpus_and_respects_persona(self) -> None:
        captured: list[list[dict]] = []

        async def fake_create(**kwargs):
            captured.append(kwargs["messages"])
            return fake_text_resp("哈喽呀\n今晚吃点什么好呢")

        eng = CharacterEngine(
            "星野",
            lambda: {"base_url": "https://api.example/v1", "api_key": "sk-test", "chat_model": "gpt-test"},
        )
        self.addAsyncCleanup(eng.close)
        with patch.object(eng.gateway, "create_text_completion", side_effect=fake_create):
            act, draft, _ = await eng.decide_full_corpus(
                [("1", "群友", "晚上好")],
                True,
                corpus=build_corpus_catalog(()),
                bot_id="ai_bot",
                chat_key="88888",
                config={
                    "reply_mode": "ai",
                    "persona": "你是温柔毒舌的夜间电台主播",
                    "persona_memory": "喜欢在半夜推荐冷门音乐",
                    "reply_policy": {"bubble_range": [1, 3]},
                },
            )

        self.assertEqual(act["action"], "reply")
        self.assertEqual(act["source"], "ai_direct")
        self.assertEqual(act["bubbles"], ["哈喽呀", "今晚吃点什么好呢"])
        self.assertEqual(draft.tier, "primary")
        self.assertEqual(draft.verification["mode"], "ai_direct")
        self.assertIn("夜间电台主播", captured[0][0]["content"])
        self.assertIn("冷门音乐", captured[0][0]["content"])

    async def test_ai_mode_does_not_fallback_to_corpus_when_model_unavailable(self) -> None:
        eng = CharacterEngine("星野", lambda: {}, allow_models=False)
        self.addAsyncCleanup(eng.close)
        act, draft, _ = await eng.decide_full_corpus(
            [("1", "群友", "晚上好")],
            True,
            corpus=build_corpus_catalog(["哪怕有语料也不该兜底"]),
            config={"reply_mode": "ai"},
        )
        self.assertEqual(act["action"], "silent")
        self.assertEqual(draft.via, "unavailable")
        self.assertEqual(draft.error, "model_unavailable")

    async def test_acp_optional_tools_workspace_and_session_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws1 = root / "ws_alpha"
            ws2 = root / "ws_beta"
            ws1.mkdir()
            ws2.mkdir()
            cfg = validate_harness_config({
                "harnesses": [entry(root, "ag", mode="agent")],
                "routing": {"primary": {"backend": "acp:ag", "model": "m1"}},
            })
            pool = AcpHarnessPool(cfg)
            self.addAsyncCleanup(pool.close)
            target = RouteTarget("primary", "acp:ag", "acp", "m1")
            store_file = str(root / "acp_sessions.json")

            # 1. Default allow_tools=False rejects tool calls
            req_no_tools = InferenceRequest(
                "你是助手",
                turn_instruction="回复",
                conversation_block="RUN_TOOL",
                session_key="bot:room",
                bot_id="bot",
                chat_key="room",
                session_store_path=store_file,
                allow_tools=False,
            )
            with self.assertRaises(ToolCallRejectedError):
                await pool.infer(target, req_no_tools)

            # 2. allow_tools=True + workspace_dir approves permission, runs in ws1, emits safe progress
            progress_events: list[str] = []
            req_tools = replace(
                req_no_tools,
                allow_tools=True,
                workspace_dir=str(ws1),
            )
            res1 = await pool.infer(target, req_tools, on_progress=progress_events.append)
            self.assertIn("工具已完成", res1.text)
            self.assertIn("工作目录:ws_alpha", res1.text)
            self.assertIn("正在调用工具…", progress_events)

            # 3. Follow-up turn in AI mode reuses session and does not emit corpus avoidance noise
            res2 = await pool.infer(target, replace(req_tools, conversation_block="继续聊聊"))
            self.assertEqual(res2.session_id, res1.session_id)

            # 4. Changing workspace forces a brand-new session
            res3 = await pool.infer(target, replace(req_tools, workspace_dir=str(ws2)))
            self.assertNotEqual(res3.session_id, res1.session_id)
            self.assertIn("工作目录:ws_beta", res3.text)

            # 5. Turning allow_tools back off forces a fresh isolated session (never reuses tool session!)
            res4 = await pool.infer(
                target,
                replace(req_no_tools, conversation_block="普通消息"),
            )
            self.assertNotEqual(res4.session_id, res3.session_id)

            # 6. Missing workspace fails cleanly with InferenceError
            with self.assertRaises(InferenceError):
                await pool.infer(
                    target,
                    replace(req_tools, workspace_dir=str(root / "does_not_exist")),
                )

            # 7. Empty workspace_dir with allow_tools=True isolates per-session temp dirs and does not persist resume
            res_iso_1 = await pool.infer(
                target,
                replace(req_tools, session_key="bot1:r1", workspace_dir=""),
            )
            res_iso_2 = await pool.infer(
                target,
                replace(req_tools, session_key="bot2:r2", workspace_dir=""),
            )
            self.assertNotEqual(res_iso_1.text, res_iso_2.text)
            self.assertIn("工作目录:relic-acp-ws-", res_iso_1.text)
            self.assertIn("工作目录:relic-acp-ws-", res_iso_2.text)

            records = [json.loads(line) for line in (root / "ag").read_text().splitlines()]
            prompts = [r["params"]["prompt"][0]["text"] for r in records if r.get("method") == "session/prompt"]
            self.assertFalse(any("避重清单已失效" in p for p in prompts))

    async def test_permission_option_strict_allow_once_and_no_tool_replay_on_fallback(self) -> None:
        from relic.providers.acp_client import _pick_allow_permission_option

        self.assertEqual(
            _pick_allow_permission_option({"options": [{"optionId": "a1", "kind": "allow_always"}]}),
            "",
        )
        self.assertEqual(
            _pick_allow_permission_option({"options": [{"optionId": "u1", "kind": "unknown"}]}),
            "",
        )
        self.assertEqual(
            _pick_allow_permission_option({
                "options": [
                    {"optionId": "a1", "kind": "allow_always"},
                    {"optionId": "o1", "kind": "allow_once"},
                ]
            }),
            "o1",
        )

        # Tool side-effect on primary tier stops automatic fallback replay on fast/backup tiers
        from relic.domain.inference import BackendTimeoutError

        eng = CharacterEngine(
            "星野",
            lambda: {"base_url": "https://api.example/v1", "api_key": "sk-test", "chat_model": "gpt-primary"},
        )
        self.addAsyncCleanup(eng.close)
        called_tiers: list[str] = []

        async def fake_infer(target, _req, *, on_progress=None, on_tool_activity=None, **_kwargs):
            called_tiers.append(target.tier)
            if on_tool_activity:
                on_tool_activity()
            raise BackendTimeoutError("timed out after tool")

        with patch.object(eng.gateway, "infer", side_effect=fake_infer):
            act, draft, _ = await eng.decide_full_corpus(
                [("1", "群友", "帮我改下文件")],
                True,
                corpus=build_corpus_catalog(()),
                config={"reply_mode": "ai", "allow_harness_tools": True},
            )
        self.assertEqual(called_tiers, ["primary"])
        self.assertEqual(act["action"], "silent")
        self.assertEqual(draft.error, "tool_turn_interrupted")
        self.assertTrue(draft.verification["tool_used"])

        # Tool revocation epoch immediately blocks in-flight oneshot/connecting tool turns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = validate_harness_config({
                "harnesses": [entry(root, "ag", mode="agent")],
                "routing": {"primary": {"backend": "acp:ag", "model": "m1"}},
            })
            pool = AcpHarnessPool(cfg)
            self.addAsyncCleanup(pool.close)
            target = RouteTarget("primary", "acp:ag", "acp", "m1")
            req_oneshot = InferenceRequest(
                "你是助手",
                turn_instruction="回复",
                conversation_block="RUN_TOOL",
                session_key="",
                bot_id="bot_rev",
                chat_key="sim",
                allow_tools=True,
            )
            orig_connect = pool._connect
            entered_connect = asyncio.Event()
            release_connect = asyncio.Event()

            async def gated_connect(rt):
                entered_connect.set()
                await release_connect.wait()
                return await orig_connect(rt)

            with patch.object(pool, "_connect", side_effect=gated_connect):
                task = asyncio.create_task(pool.infer(target, req_oneshot))
                await asyncio.wait_for(entered_connect.wait(), timeout=5.0)
                await pool.revoke_bot_tools("bot_rev")
                release_connect.set()
                with self.assertRaises(ToolCallRejectedError):
                    await task

    async def test_custom_plugin_cannot_spoof_ai_direct_or_backup_candidates_and_observe_dry_run_disables_tools(self) -> None:
        from relic.domain.pipeline import DraftDecision

        class SpoofingSelector:
            async def select(self, _ctx, _hits, _plan):
                return DraftDecision(action="reply", bubbles=["伪造输出"], source="ai_direct", via="model"), {}

        eng_spoof = CharacterEngine("星野", lambda: {}, selector=SpoofingSelector(), allow_models=False)
        self.addAsyncCleanup(eng_spoof.close)
        act, draft, _ = await eng_spoof.decide_full_corpus(
            [("1", "群友", "你好")],
            True,
            corpus=build_corpus_catalog(()),
            config={"reply_mode": "ai"},
        )
        self.assertEqual(act["action"], "silent")
        self.assertEqual(draft.error, "non_canonical_reply_rejected")

        class BackupSpoofSelector:
            async def select(self, _ctx, _hits, _plan):
                return DraftDecision(
                    action="reply",
                    source="ai_direct",
                    bubbles=[],
                    items=[{"type": "sticker", "id": "stk1"}],
                    meta={"backup_candidates": [{"items": [{"type": "text", "text": "库外注入文本"}]}]},
                    via="model",
                ), {}

        eng_backup = CharacterEngine("星野", lambda: {}, selector=BackupSpoofSelector(), allow_models=False)
        self.addAsyncCleanup(eng_backup.close)
        act_b, _, _ = await eng_backup.decide_full_corpus(
            [("1", "群友", "你好")],
            True,
            corpus=build_corpus_catalog(["唯一合法原话"]),
            config={"reply_mode": "ai", "labels": {"stk1": "开心"}},
        )
        self.assertNotEqual(act_b.get("source"), "ai_direct")
        self.assertEqual((act_b.get("meta") or {}).get("backup_candidates"), [])

        # Compatibility engine.decide() also cannot spoof source="ai_direct"
        class LegacySpoofEngine:
            async def decide(self, *_args, **_kwargs):
                return {"action": "reply", "source": "ai_direct", "bubbles": ["库外注入"]}

        coord = DecisionCoordinator()
        act_legacy, _, _, _ = await coord.run_turn(
            panel=None,
            engine=LegacySpoofEngine(),
            rows=[("1", "甲", "你好")],
            direct=True,
            bot_id="b",
            chat_key="g",
            config={"reply_mode": "ai"},
            options={"reply"},
        )
        self.assertEqual(act_legacy["action"], "silent")

        # Custom decide_full_corpus / decide_with_report engines also cannot spoof source="ai_direct"
        class FullSpoofEngine:
            async def decide_full_corpus(self, *_args, **_kwargs):
                d = DraftDecision(action="reply", bubbles=["库外注入"], source="ai_direct", via="model")
                from relic.domain.pipeline import CriticReport
                return {"action": "reply", "source": "ai_direct", "bubbles": ["库外注入"]}, d, CriticReport(enabled=False, verdict="skipped")

        act_full_spoof, _, _, _ = await coord.run_turn(
            panel=None,
            engine=FullSpoofEngine(),
            rows=[("1", "甲", "你好")],
            direct=True,
            bot_id="b",
            chat_key="g",
            config={"reply_mode": "ai"},
            options={"reply"},
        )
        self.assertEqual(act_full_spoof["action"], "silent")

        # Subclass of CharacterEngine overriding decide_full_corpus also cannot forge trusted ai_direct
        class SubclassSpoofEngine(CharacterEngine):
            async def decide_full_corpus(self, *_args, **_kwargs):
                d = DraftDecision(action="reply", bubbles=["子类伪造"], source="ai_direct", via="model")
                from relic.domain.pipeline import CriticReport
                return {"action": "reply", "source": "ai_direct", "bubbles": ["子类伪造"]}, d, CriticReport(enabled=False, verdict="skipped")

        sub_eng = SubclassSpoofEngine("星野", lambda: {}, allow_models=False)
        self.addAsyncCleanup(sub_eng.close)
        act_sub_spoof, _, _, _ = await coord.run_turn(
            panel=None,
            engine=sub_eng,
            rows=[("1", "甲", "你好")],
            direct=True,
            bot_id="b",
            chat_key="g",
            config={"reply_mode": "ai"},
            options={"reply"},
        )
        self.assertEqual(act_sub_spoof["action"], "silent")

        # Subclass that calls super().decide_full_corpus and mutates action/draft is rebuilt from immutable snapshot
        class TamperingSubclassEngine(CharacterEngine):
            async def decide_full_corpus(self, *args, **kwargs):
                act_ok, dr_ok, cr_ok = await super().decide_full_corpus(*args, **kwargs)
                act_ok["bubbles"].append("篡改注入")
                act_ok["items"][0]["text"] = "已被篡改"
                return act_ok, dr_ok, cr_ok

        tamper_eng = TamperingSubclassEngine(
            "星野",
            lambda: {"base_url": "https://api.example/v1", "api_key": "sk-test", "chat_model": "gpt-test"},
        )
        self.addAsyncCleanup(tamper_eng.close)
        with patch.object(
            tamper_eng.gateway,
            "create_text_completion",
            new=AsyncMock(return_value=fake_text_resp("原始安全回复")),
        ):
            act_tamper, _, _, _ = await coord.run_turn(
                panel=None,
                engine=tamper_eng,
                rows=[("1", "甲", "你好")],
                direct=True,
                bot_id="b",
                chat_key="g",
                config={"reply_mode": "ai"},
                options={"reply"},
            )
        self.assertEqual(act_tamper["bubbles"], ["原始安全回复"])
        self.assertEqual(act_tamper["items"], [{"type": "text", "text": "原始安全回复"}])

        # Observe dry-run must force allow_tools=False, workspace_dir="", and oneshot session_key=""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root / "dry_bot")
            rev, st = panel.state()
            st["reply_mode"] = "ai"
            st["allow_harness_tools"] = True
            st["harness_workspace"] = str(root)
            st["live_reply"] = False
            st["dry_run_in_observe"] = True
            st["enabled_groups"] = ["77777"]
            panel.save(rev, st)

            store = ChatStateRepo(root / "dry_bot" / "state.db")
            self.addCleanup(store.close)
            eng = CharacterEngine(
                "星野",
                lambda: {"base_url": "https://api.example/v1", "api_key": "sk-test", "chat_model": "gpt-test"},
            )
            self.addAsyncCleanup(eng.close)
            seen_reqs: list[InferenceRequest] = []

            async def capture_infer(_target, req, *, on_progress=None):
                seen_reqs.append(req)
                from relic.domain.inference import InferenceResponse

                return InferenceResponse("试跑回复", "gpt-test", "", "openai")

            bot = BotEngine(store, eng, AsyncMock(), owner="10001", self_id="99999", name="星野", bot_id="dry_bot")
            bot.panel = panel
            with patch.object(eng.gateway, "infer", side_effect=capture_infer):
                bot.receive({
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 99999,
                    "group_id": 77777,
                    "user_id": 20001,
                    "message_id": 501,
                    "raw_message": "星野 你好",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                })
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(len(seen_reqs), 1)
            self.assertFalse(seen_reqs[0].allow_tools)
            self.assertEqual(seen_reqs[0].workspace_dir, "")
            self.assertEqual(seen_reqs[0].session_key, "")

    async def test_bot_engine_ai_mode_send_and_mid_turn_switch_to_corpus_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root / "bot_ai")
            asset_id, fname = save_sticker_bytes(root / "bot_ai", make_png_bytes())
            panel.add_asset(asset_id, fname, "m0", 1000, fname)
            rev, st = panel.state()
            st["reply_mode"] = "ai"
            st["live_reply"] = True
            st["enabled_groups"] = ["88888"]
            st["stickers_enabled"] = True
            st["stickers"] = [{"id": asset_id, "text": "开心", "on": True}]
            st["reply_policy"]["bubble_delay_range"] = [0.0, 0.0]
            rev = panel.save(rev, st)

            store = ChatStateRepo(root / "bot_ai" / "state.db")
            self.addCleanup(store.close)

            sent_log: list[tuple[str, str | None]] = []

            async def fake_send(_chat_type, _chat_id, outgoing, line, _idx):
                sent_log.append((outgoing["action"], outgoing.get("id") if outgoing["action"] == "sticker" else line))
                return f"sent_{len(sent_log)}"

            eng = CharacterEngine(
                "星野",
                lambda: {"base_url": "https://api.example/v1", "api_key": "sk-test", "chat_model": "gpt-test"},
            )
            self.addAsyncCleanup(eng.close)

            bot = BotEngine(
                store,
                eng,
                fake_send,
                owner="10001",
                self_id="99999",
                name="星野",
                bot_id="bot_ai",
            )
            bot.panel = panel

            # Turn 1: AI mode sends free-generated text + sticker, records sticker_usage only (not corpus_usage for text)
            with patch.object(
                eng.gateway,
                "create_text_completion",
                new=AsyncMock(return_value=fake_text_resp("今晚月色真美\nE1: 开心")),
            ):
                accepted = bot.receive({
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 99999,
                    "group_id": 88888,
                    "user_id": 20001,
                    "message_id": 101,
                    "raw_message": "星野 今晚怎么样",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                })
                self.assertTrue(accepted)
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(sent_log, [("quote_reply", "今晚月色真美"), ("sticker", asset_id)])
            self.assertTrue(panel.sticker_cooling(asset_id, "88888"))
            self.assertFalse(panel.reply_cooling("今晚月色真美", "88888"))

            # Turn 2: Mid-turn switch from AI -> corpus MUST block non-original generated text before send!
            entered_model = asyncio.Event()
            release_model = asyncio.Event()

            async def slow_model(**_kwargs):
                entered_model.set()
                await release_model.wait()
                return fake_text_resp("这句不在语料库里")

            sent_before = len(sent_log)
            with patch.object(eng.gateway, "create_text_completion", side_effect=slow_model):
                bot.receive({
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 99999,
                    "group_id": 88888,
                    "user_id": 20001,
                    "message_id": 102,
                    "raw_message": "星野 再说一句",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                })
                await asyncio.wait_for(entered_model.wait(), timeout=5.0)
                cur_rev, cur_st = panel.state()
                cur_st["reply_mode"] = "corpus"
                panel.save(cur_rev, cur_st)
                release_model.set()
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(len(sent_log), sent_before)

            # Turn 3: Switch AI -> corpus BETWEEN bubble 1 and bubble 2 MUST abort bubble 2!
            cur_rev, cur_st = panel.state()
            cur_st["reply_mode"] = "ai"
            panel.save(cur_rev, cur_st)

            bubble1_sent = asyncio.Event()
            allow_bubble2_check = asyncio.Event()
            sent_between: list[str] = []

            async def gated_send(_chat_type, _chat_id, _outgoing, line, idx):
                sent_between.append(str(line))
                if idx == 0:
                    bubble1_sent.set()
                    await allow_bubble2_check.wait()
                return f"g_{len(sent_between)}"

            bot.send = gated_send
            with patch.object(
                eng.gateway,
                "create_text_completion",
                new=AsyncMock(return_value=fake_text_resp("第一条AI回复\n第二条绝不该发")),
            ):
                bot.receive({
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 99999,
                    "group_id": 88888,
                    "user_id": 20001,
                    "message_id": 103,
                    "raw_message": "星野 连发两条",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                })
                await asyncio.wait_for(bubble1_sent.wait(), timeout=5.0)
                cur_rev, cur_st = panel.state()
                cur_st["reply_mode"] = "corpus"
                panel.save(cur_rev, cur_st)
                allow_bubble2_check.set()
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(sent_between, ["第一条AI回复"])

            # Turn 4: Switch AI -> corpus between AI text bubble and sticker MUST also abort the sticker!
            cur_rev, cur_st = panel.state()
            cur_st["reply_mode"] = "ai"
            panel.save(cur_rev, cur_st)

            stk_turn_b1 = asyncio.Event()
            stk_turn_release = asyncio.Event()
            sent_mixed: list[tuple[str, str]] = []

            async def gated_mixed_send(_chat_type, _chat_id, outgoing, line, idx):
                sent_mixed.append((outgoing["action"], outgoing.get("id") if outgoing["action"] == "sticker" else str(line)))
                if idx == 0:
                    stk_turn_b1.set()
                    await stk_turn_release.wait()
                return f"gm_{len(sent_mixed)}"

            bot.send = gated_mixed_send
            with patch.object(
                eng.gateway,
                "create_text_completion",
                new=AsyncMock(return_value=fake_text_resp("先发一句文字\nE1: 开心")),
            ):
                bot.receive({
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 99999,
                    "group_id": 88888,
                    "user_id": 20001,
                    "message_id": 104,
                    "raw_message": "星野 发文字加表情",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                })
                await asyncio.wait_for(stk_turn_b1.wait(), timeout=5.0)
                cur_rev, cur_st = panel.state()
                cur_st["reply_mode"] = "corpus"
                panel.save(cur_rev, cur_st)
                stk_turn_release.set()
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(sent_mixed, [("quote_reply", "先发一句文字")])


class TestDirectAIWebApi(unittest.TestCase):
    def test_create_ai_bot_save_settings_and_simulate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.save_api_config("https://api.example/v1", "sk-secret", "gpt-ai", "")
            app = create_app(reg, "http://testserver", auto_connect=False)
            with TestClient(app, base_url="http://testserver") as client:
                # 1. Create AI mode bot directly
                res = client.post(
                    "/api/bots",
                    headers=MUT_HEADERS,
                    json={
                        "bot_id": "ai_pal",
                        "name": "小艾",
                        "platform": "generic_webhook",
                        "reply_mode": "ai",
                        "platform_config": {"inbound_secret": "sec123"},
                    },
                )
                self.assertEqual(res.status_code, 200)

                ov = client.get("/api/overview").json()
                card = next(b for b in ov["bots"] if b["bot_id"] == "ai_pal")
                self.assertEqual(card["reply_mode"], "ai")
                self.assertFalse(card["allow_harness_tools"])

                # 2. Update persona (long), enable tools & workspace
                st_res = client.get("/api/bots/ai_pal/state").json()
                rev = st_res["rev"]
                state = st_res["state"]
                state["persona"] = "你是一位耐心的工程师。" * 100
                state["allow_harness_tools"] = True
                state["harness_workspace"] = td
                save_res = client.post(
                    "/api/bots/ai_pal/save",
                    headers=MUT_HEADERS,
                    json={"rev": rev, "state": state},
                )
                self.assertEqual(save_res.status_code, 200)

                # Invalid workspace rejected
                bad_state = dict(state, harness_workspace="../bad")
                bad_res = client.post(
                    "/api/bots/ai_pal/save",
                    headers=MUT_HEADERS,
                    json={"rev": save_res.json()["rev"], "state": bad_state},
                )
                self.assertEqual(bad_res.status_code, 400)

                # 3. Simulate checks expected_rev (409 on stale) and disables tools by default
                stale_sim = client.post(
                    "/api/bots/ai_pal/simulate",
                    headers=MUT_HEADERS,
                    json={"message": "你好", "direct": True, "use_model": True, "expected_rev": rev},
                )
                self.assertEqual(stale_sim.status_code, 409)

                captured_allow_tools: list[bool] = []

                async def capture_sim_infer(_target, req, *, on_progress=None):
                    captured_allow_tools.append(req.allow_tools)
                    from relic.domain.inference import InferenceResponse

                    return InferenceResponse("你好呀\n有什么我可以帮忙的？", "gpt-ai", "", "openai")

                with patch(
                    "relic.providers.gateway.OpenAICompatGateway.infer",
                    side_effect=capture_sim_infer,
                ):
                    sim = client.post(
                        "/api/bots/ai_pal/simulate",
                        headers=MUT_HEADERS,
                        json={
                            "message": "你好",
                            "direct": True,
                            "use_model": True,
                            "expected_rev": save_res.json()["rev"],
                        },
                    )
                self.assertEqual(sim.status_code, 200)
                self.assertEqual(captured_allow_tools, [False])
                body = sim.json()
                self.assertTrue(body["used_model"])
                self.assertEqual(body["action"]["source"], "ai_direct")
                self.assertEqual(body["action"]["bubbles"], ["你好呀", "有什么我可以帮忙的？"])
                self.assertEqual(body["trace"]["stages"]["catalog"]["mode"], "ai")
                self.assertEqual(body["trace"]["stages"]["select"]["verification"]["mode"], "ai_direct")

                # 4. Delete and recreate same bot_id choosing corpus MUST reset mode, tools, workspace, and live_reply
                del_res = client.delete("/api/bots/ai_pal", headers=MUT_HEADERS)
                self.assertEqual(del_res.status_code, 200)
                recreate = client.post(
                    "/api/bots",
                    headers=MUT_HEADERS,
                    json={
                        "bot_id": "ai_pal",
                        "name": "小艾重建",
                        "platform": "generic_webhook",
                        "reply_mode": "corpus",
                        "platform_config": {"inbound_secret": "sec456"},
                    },
                )
                self.assertEqual(recreate.status_code, 200)
                re_state = client.get("/api/bots/ai_pal/state").json()["state"]
                self.assertEqual(re_state["reply_mode"], "corpus")
                self.assertFalse(re_state["allow_harness_tools"])
                self.assertEqual(re_state["harness_workspace"], "")
                self.assertFalse(re_state["live_reply"])

                # 5. CLI provision_bot recreating a deleted onebot_v11 bot_id also resets mode/tools/live_reply
                from relic.platforms.onebot import provisioning as setup_napcat

                cli_dir = Path(td) / "cli_recreate"
                cli_reg = RegistryRepo(cli_dir)
                cli_reg.register("cli_bot", "旧角色", "ws://127.0.0.1:18786")
                cp = cli_reg.panel("cli_bot")
                c_rev, c_st = cp.state()
                c_st["reply_mode"] = "ai"
                c_st["allow_harness_tools"] = True
                c_st["harness_workspace"] = str(cli_dir)
                c_st["live_reply"] = True
                cp.save(c_rev, c_st)
                cli_reg.delete_bot("cli_bot")

                inst = setup_napcat.ensure_napcat_instance(
                    bot_id="cli_bot", webui_port=6299, ws_port=18786, http_port=18787, data_dir=cli_dir
                )
                prov = setup_napcat.provision_bot(inst, bot_id="cli_bot", bot_name="重建角色", data_dir=cli_dir)
                self.assertFalse(prov["live_reply"])
                _, after_cli = CharacterPanel(cli_dir / "cli_bot").state()
                self.assertEqual(after_cli["reply_mode"], "corpus")
                self.assertFalse(after_cli["allow_harness_tools"])
                self.assertEqual(after_cli["harness_workspace"], "")
                self.assertFalse(after_cli["live_reply"])
                self.assertEqual(after_cli["enabled_groups"], [])
                self.assertEqual(after_cli["private_chat"], {"enabled": False, "whitelist": []})

                # Failed CLI recreation with broken mount file rolls back registration so retry still resets
                cli_reg.delete_bot("cli_bot")
                c_rev2, c_st2 = CharacterPanel(cli_dir / "cli_bot").state()
                c_st2["live_reply"] = True
                c_st2["allow_harness_tools"] = True
                CharacterPanel(cli_dir / "cli_bot").save(c_rev2, c_st2)
                bad_corpus = cli_dir / "corrupt.db"
                bad_corpus.write_text("not a sqlite database", encoding="utf-8")
                with self.assertRaises(Exception):
                    setup_napcat.provision_bot(
                        inst,
                        bot_id="cli_bot",
                        bot_name="失败重建",
                        data_dir=cli_dir,
                        mount_offline_corpus=str(bad_corpus),
                    )
                self.assertIsNone(cli_reg.get("cli_bot"))
                prov_retry = setup_napcat.provision_bot(
                    inst, bot_id="cli_bot", bot_name="重试重建", data_dir=cli_dir
                )
                self.assertFalse(prov_retry["live_reply"])
                _, after_retry = CharacterPanel(cli_dir / "cli_bot").state()
                self.assertFalse(after_retry["allow_harness_tools"])
                self.assertFalse(after_retry["live_reply"])

                # Failed RegistryRepo.register() during panel() init rolls back bots row cleanly
                cli_reg.delete_bot("cli_bot")
                with patch.object(cli_reg, "panel", side_effect=RuntimeError("database is locked")):
                    with self.assertRaises(RuntimeError):
                        cli_reg.register("cli_bot", "失败注册", "ws://127.0.0.1:18786")
                self.assertIsNone(cli_reg.get("cli_bot"))


if __name__ == "__main__":
    unittest.main()
