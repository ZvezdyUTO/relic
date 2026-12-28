"""ACP simulations exercise JSON-RPC, isolated session history, routing and cancellation."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.harness import harness_from_env, validate_harness_config
from relic.domain.inference import (
    BackendTimeoutError, ContextLengthError, ImageAttachment, InferenceError, InferenceRequest, QuotaExceededError,
    RouteTarget, ToolCallRejectedError,
)
from relic.observability.bus import ModelMonitorBus
from relic.pipeline.decision import CharacterEngine, build_corpus_catalog
from relic.providers.acp_client import AcpConnection
from relic.providers.acp_pool import AcpHarnessPool
from relic.providers.gateway import OpenAICompatGateway
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp
from tests.mock_acp import entry


class TestAcpHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = validate_harness_config({
            "harnesses": [entry(self.root, hid) for hid in ("a", "b")],
            "routing": {"primary": {"backend": "acp:a", "model": "m1", "effort": "low"}},
        })
        self.bus = ModelMonitorBus()
        self.pool = AcpHarnessPool(self.cfg, on_event=self.bus.emit)
        self.addAsyncCleanup(self.pool.close)
        self.target = RouteTarget("primary", "acp:a", "acp", "m1", "low", supports_image=True)
        self.req = InferenceRequest("规则", "语料库", turn_instruction="接话", conversation_block="最近消息",
                                    avoid_lines=("避重一",), session_key="bot:room", bot_id="bot", chat_key="room",
                                    session_store_path=str(self.root / "sessions.json"))

    def records(self, method, hid="a"):
        rows = (json.loads(line) for line in (self.root / hid).read_text().splitlines())
        return [r for r in rows if r.get("method") == method]

    async def test_noisy_stdout_and_failing_callbacks_preserve_connection(self):
        def broken(_):
            raise RuntimeError("subscriber failed")

        conn = AcpConnection(entry(self.root, mode="noisy"), on_permission_rejected=broken)
        self.addAsyncCleanup(conn.close)
        await conn.start()
        await conn.discover_catalog()
        sid = (await conn.create_session(conn.cwd))["sessionId"]
        await conn.set_config_option(sid, "agent-model", "tool")
        blocks = [{"type": "text", "text": "测试"}]
        with self.assertRaises(ToolCallRejectedError):
            await conn.prompt(sid, blocks, 5, broken)
        await conn.set_config_option(sid, "agent-model", "m1")
        self.assertEqual(await conn.prompt(sid, blocks, 5, broken), "1: 今天不想上班")
        self.assertTrue(conn.alive)

    async def test_web_only_harness_requires_tool_grant_and_never_approves_permissions(self):
        base = entry(self.root, "a", mode="agent")
        with self.assertRaises(ValueError):
            validate_harness_config({"harnesses": [{**base, "web_search_only": "false"}]})
        await self.pool.refresh_harness("a")
        await self.pool.apply_config_hot({"harnesses": [{**base, "web_search_only": True}]})
        target = replace(self.target, model="web")
        with self.assertRaises(ToolCallRejectedError):
            await self.pool.infer(target, self.req)
        req = replace(self.req, allow_tools=True)
        response = await self.pool.infer(target, req)
        self.assertEqual(response.text, "1: 今天不想上班")
        self.assertEqual(len(self.records("initialize")), 2)
        for model in ("local_search", "tool_only", "ask_once"):
            with self.subTest(model=model), self.assertRaises(ToolCallRejectedError):
                await self.pool.infer(replace(target, model=model), req)
        answers = [x["result"] for x in self.records(None) if x.get("id") == "perm"]
        self.assertEqual(answers, [{"outcome": {"outcome": "cancelled"}}])

    async def test_session_notices_stay_out_of_chat_replies(self):
        response = await self.pool.infer(replace(self.target, model="notice"), self.req)
        self.assertEqual(response.text, "1: 今天不想上班")

    async def test_model_efforts_cache_probe_and_live_switch(self):
        catalog = (await self.pool.refresh_harness("a"))["catalog"]
        self.assertEqual(catalog["defaults"], {"model": "m1", "effort": "low"})
        self.assertEqual(await self.pool.model_efforts("a", "m1"), catalog["efforts"])
        self.assertEqual(len(self.records("session/new")), 1)
        for _ in range(2):
            self.assertEqual(await self.pool.model_efforts("a", "m2"), [{"id": "high", "name": "high"}])
        self.assertEqual(len(self.records("session/new")), 2)
        self.assertEqual(len(self.records("session/close")), 2)
        self.assertEqual(len(self.records("session/set_config_option")), 1)
        self.assertFalse(self.pool.runtime_snapshot()["active_sessions"])
        await self.pool.infer(replace(self.target, model="m3", effort="xhigh"), self.req)
        self.assertEqual(await self.pool.model_efforts("a", "m3"), [{"id": "xhigh", "name": "xhigh"}])
        self.assertEqual(len(self.records("session/new")), 3)

    async def test_rpc_summary_and_optional_probe_close(self):
        conn = AcpConnection(entry(self.root))
        self.addAsyncCleanup(conn.close)
        await conn.start()
        conn.stderr.append("private diagnostics")
        error = conn._error({"code": 123, "message": "x" * 130})
        self.assertIn("x" * 120, str(error))
        self.assertNotIn("x" * 121, str(error))
        self.assertNotIn("private diagnostics", str(error))
        rpc = conn._rpc

        async def optional_close(method, params):
            if method == "session/close":
                raise TimeoutError
            return await rpc(method, params)

        with patch.object(conn, "_rpc", side_effect=optional_close):
            self.assertEqual((await conn.discover_catalog())["model_config_id"], "agent-model")

    async def test_discovery_reuse_switch_image_delta_and_events(self):
        events = self.bus.subscribe()
        info = await self.pool.refresh_harness("a")
        self.assertEqual(info["agent_info"]["name"], "Mock")
        self.assertTrue(info["capabilities"]["image"])
        self.assertEqual(info["catalog"]["model_config_id"], "agent-model")
        self.assertEqual(info["catalog"]["effort_config_id"], "depth")
        self.assertEqual(info["catalog"]["efforts"][1], {"id": "high", "name": "High"})
        self.assertEqual(len(self.records("session/close")), 1)
        progress = []
        with patch("relic.providers.acp_pool.time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0
            first = await self.pool.infer(self.target, self.req, on_progress=progress.append)
        burst = [events.get_nowait() for _ in range(events.qsize())]
        self.assertEqual([e.get("state") for e in burst].count("generating"), 1)
        self.assertEqual(first.text, "1: 今天不想上班")
        self.assertIn("模型深度思考中…", progress)
        self.assertNotIn("SECRET", str(progress))
        second = await self.pool.infer(
            replace(self.target, model="m2", effort="high"),
            replace(self.req, avoid_lines=("避重一", "避重二"), images=(ImageAttachment("image/jpeg", b"abc"),)),
        )
        self.assertEqual(first.session_id, second.session_id)
        prompts = [r["params"]["prompt"] for r in self.records("session/prompt")]
        self.assertIn("语料库", prompts[0][0]["text"])
        self.assertNotIn("语料库", prompts[1][0]["text"])
        self.assertNotIn("避重一", prompts[1][0]["text"])
        self.assertIn("避重二", prompts[1][0]["text"])
        self.assertEqual(prompts[1][1], {"type": "image", "data": "YWJj", "mimeType": "image/jpeg"})
        changes = [r["params"] for r in self.records("session/set_config_option")]
        self.assertEqual([(c["configId"], c["value"]) for c in changes][-2:], [("agent-model", "m2"), ("depth", "high")])
        updates = burst + [events.get_nowait() for _ in range(events.qsize())]
        self.assertIn("generating", [e.get("state") for e in updates])
        self.assertNotIn("SECRET", str(updates))
        self.assertNotIn("避重", str(updates))
        self.bus.unsubscribe(events)

    async def test_expired_avoidance_is_replaced_and_can_be_added_again(self):
        for lines in [("旧句", "保留"), ("保留",), (), ("旧句",)]:
            await self.pool.infer(self.target, replace(self.req, avoid_lines=lines))
        prompts = [r["params"]["prompt"][0]["text"] for r in self.records("session/prompt")]
        self.assertIn("清单已失效", prompts[1])
        self.assertIn("保留", prompts[1])
        self.assertNotIn("旧句", prompts[1])
        self.assertIn("清单已失效", prompts[2])
        self.assertNotIn("保留", prompts[2])
        self.assertIn("旧句", prompts[3])
        self.assertNotIn("语料库", prompts[3])

    async def test_chat_harness_isolation_and_restart_resume(self):
        a = await self.pool.infer(self.target, self.req)
        other = await self.pool.infer(self.target, replace(self.req, session_key="bot:other"))
        self.assertNotEqual(other.session_id, a.session_id)
        b = await self.pool.infer(replace(self.target, backend="acp:b"), self.req)
        self.assertNotEqual(b.session_id, a.session_id)
        self.assertIn("最近消息", self.records("session/prompt", "b")[0]["params"]["prompt"][0]["text"])
        self.assertEqual((await self.pool.infer(self.target, self.req)).session_id, a.session_id)
        await self.pool.close()
        pool = AcpHarnessPool(self.cfg)
        self.addAsyncCleanup(pool.close)
        restored = await pool.infer(self.target, self.req)
        self.assertEqual(restored.session_id, a.session_id)
        self.assertTrue(pool.runtime_snapshot()["active_sessions"][0]["resumed"])
        last_text = self.records("session/prompt")[-1]["params"]["prompt"][0]["text"]
        self.assertNotIn("语料库", last_text)
        changed = await pool.infer(self.target, replace(self.req, corpus_block="更新语料库"))
        self.assertNotEqual(changed.session_id, a.session_id)
        self.assertIn("更新语料库", self.records("session/prompt")[-1]["params"]["prompt"][0]["text"])
        self.assertNotIn("最近消息", Path(self.req.session_store_path).read_text())

    async def test_concurrent_rooms_cancel_only_one_and_update_catalog(self):
        entered = asyncio.Event()
        task = asyncio.create_task(self.pool.infer(
            self.target, replace(self.req, conversation_block="BLOCK"), on_progress=lambda _: entered.set(),
        ))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            other = await self.pool.infer(replace(self.target, model="update"),
                                          replace(self.req, session_key="bot:second"))
            self.assertEqual(other.text, "1: 今天不想上班")
            self.assertEqual(self.records(None)[0]["error"]["code"], -32601)
            self.assertEqual(len(self.records("initialize")), 1)
            info = self.pool.runtime_snapshot()["harnesses"][0]
            self.assertEqual(info["catalog"]["efforts"], [{"id": "xhigh", "name": "xhigh"}])
            self.assertEqual(await self.pool.model_efforts("a", "update"), info["catalog"]["efforts"])
        finally:
            await self.pool.cancel_session("bot:room", "a")
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.records("session/cancel")), 1)
        self.assertNotEqual(self.records("session/cancel")[0]["params"]["sessionId"], other.session_id)

    async def test_blind_first_turn_and_oneshot_isolation(self):
        await self.pool.apply_config_hot({"harnesses": [{**entry(self.root, "a", "blind"), "session_mode": "oneshot"}]})
        req = replace(self.req, images=(ImageAttachment("image/jpeg", b"abc"),))
        first = await self.pool.infer(self.target, req)
        second = await self.pool.infer(self.target, req)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(self.pool.runtime_snapshot()["active_sessions"], [])
        for record in self.records("session/prompt"):
            prompt = record["params"]["prompt"]
            self.assertEqual(len(prompt), 1)
            self.assertNotIn("附带了本轮图片", prompt[0]["text"])
            self.assertIn("语料库", prompt[0]["text"])
        self.assertFalse(Path(req.session_store_path).exists())

    async def test_chat_override_and_hot_route_retain_pid_and_session(self):
        cfg = {"harness": self.cfg}
        engine = CharacterEngine("测试", lambda: cfg, acp_pool=self.pool)
        self.addAsyncCleanup(engine.close)
        panel = CharacterPanel(self.root / "panel")
        cat = build_corpus_catalog(["今天不想上班"])
        args = dict(bot_id="bot", chat_key="12345", panel=panel, corpus=cat)
        override = {"model_backend": "acp:b", "model_id": "m2", "model_effort": "high"}
        _, draft, _ = await engine.decide_full_corpus(
            [("1", "甲", "你好")], True, config={"group_policies": {"12345": override}}, **args,
        )
        self.assertEqual(draft.model, "m2")
        self.assertFalse((self.root / "a").exists())
        cfg["harness"]["routing"]["primary"]["backend"] = "acp:b"
        await engine.decide_full_corpus([("2", "甲", "下午好")], True, **args)
        self.assertEqual(len(self.records("initialize", "b")), 1)
        prompts = self.records("session/prompt", "b")
        self.assertEqual(prompts[0]["params"]["sessionId"], prompts[1]["params"]["sessionId"])
        self.assertNotIn("原话语料库", prompts[1]["params"]["prompt"][0]["text"])
        self.assertEqual(self.records("session/set_config_option", "b")[-1]["params"]["value"], "low")

    async def test_rpc_errors_and_permission_rejection(self):
        for model, error in (("tool", ToolCallRejectedError), ("quota", QuotaExceededError), ("context", ContextLengthError)):
            with self.assertRaises(error):
                await self.pool.infer(replace(self.target, model=model), self.req)
        self.assertEqual(self.records(None)[0]["result"], {"outcome": {"outcome": "cancelled"}})
        self.assertEqual(len(self.records("session/cancel")), 1)
        self.assertEqual(self.pool.runtime_snapshot()["harnesses"][0]["stats"]["tool_rejections"], 1)
        for count, model in enumerate(("tool_only", "tool_both"), start=2):
            with self.assertRaises(ToolCallRejectedError):
                await self.pool.infer(replace(self.target, model=model), self.req)
            self.assertEqual(self.pool.runtime_snapshot()["harnesses"][0]["stats"]["tool_rejections"], count)

    async def test_timeout_cancel_and_external_cancellation_keep_process(self):
        info = await self.pool.refresh_harness("a")
        entered = asyncio.Event()
        blocked = replace(self.req, conversation_block="BLOCK")

        async def expire(tasks, **kwargs):
            await entered.wait()
            return set(), set(tasks)

        with patch("relic.providers.acp_client.asyncio.wait", side_effect=expire):
            with self.assertRaises(BackendTimeoutError):
                await self.pool.infer(self.target, blocked, on_progress=lambda _: entered.set())
        for manual in (True, False):
            entered.clear()
            task = asyncio.create_task(self.pool.infer(self.target, blocked, on_progress=lambda _: entered.set()))
            await asyncio.wait_for(entered.wait(), 5)
            if manual:
                self.assertTrue(await self.pool.cancel_session("bot:room", "a"))
            else:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await self.pool.infer(self.target, self.req)
        self.assertEqual(len(self.records("session/cancel")), 3)
        self.assertEqual(self.pool.runtime_snapshot()["harnesses"][0]["pid"], info["pid"])

    async def test_hot_config_max_turns_disabled_and_legacy_model_rpc(self):
        await self.pool.apply_config_hot({"harnesses": [{**entry(self.root), "session_max_turns": 1}]})
        first = await self.pool.infer(self.target, self.req)
        second = await self.pool.infer(self.target, self.req)
        self.assertNotEqual(first.session_id, second.session_id)
        await self.pool.apply_config_hot({"harnesses": [entry(self.root, "old", "legacy")]})
        self.assertEqual(self.pool.runtime_snapshot()["active_sessions"], [])
        snap = await self.pool.refresh_harness("old")
        self.assertEqual(snap["catalog"]["models"], [{"id": "old", "name": "Old"}])
        await self.pool.infer(replace(self.target, backend="acp:old", model="old", effort="high"), self.req)
        await self.pool.infer(replace(self.target, backend="acp:old", model="", effort=""), self.req)
        self.assertEqual([r["params"]["configId"] for r in self.records("session/set_config_option", "old")], ["model"])
        self.assertEqual(self.records("session/set_model", "old")[0]["params"]["modelId"], "old")

    async def test_acp_fallback_gate_and_offline(self):
        cfg = {**self.cfg, "routing": {
            "primary": {"backend": "acp:a", "model": "tool"},
            "backup": {"backend": "acp:b", "model": "quota"},
            "proactive_gate": {"backend": "acp:a", "model": "gate"},
        }}
        api = {"base_url": "https://example.org/v1", "api_key": "k", "chat_model": "relay", "harness": cfg}
        self.assertEqual(OpenAICompatGateway(lambda: api, allow_models=False).tier_specs(), [])
        client = SimpleNamespace(close=AsyncMock(), chat=SimpleNamespace(completions=SimpleNamespace(
            create=AsyncMock(return_value=fake_text_resp("1: 今天不想上班")))))
        engine = CharacterEngine("测试", lambda: api, acp_pool=self.pool)
        self.addAsyncCleanup(engine.close)
        cat = build_corpus_catalog(["今天不想上班"])
        with patch("relic.providers.openai_compat.make_openai_client", return_value=client):
            _, draft, _ = await engine.decide_full_corpus([("1", "人", "随便聊聊")], False, options={"reply"}, corpus=cat)
            self.assertEqual(draft.tier, "proactive_gate")
            _, draft, _ = await engine.decide_full_corpus([("2", "人", "值得接话")], False, options={"reply"}, corpus=cat,
                                                        config={"reply_policy": {"bubble_range": [1, 1]}})
            self.assertEqual([a["status"] for a in draft.attempts], ["pass", "tool_call_rejected", "quota_exhausted", "ok"])
            action, draft, _ = await engine.decide_full_corpus([("3", "人", "回复我")], True, corpus=cat)
            self.assertEqual(draft.attempts[0]["tier"], "primary")
            self.assertEqual(action["bubbles"], ["今天不想上班"])

    async def test_bound_native_session_reapplies_persona_and_images_after_eviction(self):
        path = Path(self.req.session_store_path)
        bindings = {"a:bot:room": {"pinned": True, "acp_session_id": "prior-id"},
                    "a:bot:other": {"pinned": True, "acp_session_id": "second-id"}}
        path.write_text(json.dumps(bindings))
        await self.pool.apply_config_hot({"harnesses": [{**entry(self.root), "session_max_turns": 1}]})
        req = replace(self.req, resume_only=True, images=(ImageAttachment("image/jpeg", b"pic"),))
        for turn in (req, req, replace(req, session_key="bot:other"), req):
            result = await self.pool.infer(self.target, turn)
            self.assertEqual(result.session_id, "prior-id" if turn is req else "second-id")
        await self.pool.close_all_sessions()
        self.assertEqual((await self.pool.infer(self.target, req)).session_id, "prior-id")
        self.assertEqual(len(self.records("session/new")), 1)  # catalog probe only
        self.assertEqual(len(self.records("session/resume")), 5)
        for item in self.records("session/prompt"):
            blocks = item["params"]["prompt"]
            self.assertIn("规则", blocks[0]["text"])
            self.assertEqual(blocks[1]["type"], "image")
            self.assertNotIn("_meta", item["params"])
        self.assertEqual(json.loads(path.read_text()), bindings)

    async def test_bound_native_session_fails_closed_and_isolates_simulation(self):
        from relic.domain.pipeline import TurnContext
        from relic.pipeline.decision.catalog import build_sticker_catalog
        from relic.pipeline.decision.direct_ai import build_ai_inference_request

        override = {"model_backend": "acp:a", "model_fallback": "none", "model_session": "resume"}
        ctx = TurnContext("bot", "角色", "room", [("1", "群友", "在吗")], True,
                          reply_mode="ai", chat_model_override=override)
        for changes in ({"sandbox": True}, {"dry_run": True}):
            ephemeral = build_ai_inference_request(replace(ctx, **changes), build_sticker_catalog(()))
            self.assertFalse(ephemeral.resume_only)
        req = build_ai_inference_request(ctx, build_sticker_catalog(()), session_key="bot:room",
                                         session_store_path=self.req.session_store_path)
        self.assertTrue(req.resume_only)
        path = Path(self.req.session_store_path)
        item = {"pinned": True, "acp_session_id": "x"}
        for bad in ({}, {"a:bot:room": item, "a:bot:other": item}, {"b:bot:room": item},
                    {"a:bot:room": dict(item, allow_tools=True)}):
            path.write_text(json.dumps(bad))
            with self.assertRaises(InferenceError):
                await self.pool.infer(self.target, req)
        path.write_text(json.dumps({"a:bot:room": item}))
        with patch.object(AcpConnection, "resume_session", side_effect=InferenceError("failed")):
            with self.assertRaises(InferenceError):
                await self.pool.infer(self.target, req)
        with patch.object(AcpConnection, "resume_session", return_value={"sessionId": "other"}):
            with self.assertRaises(InferenceError):
                await self.pool.infer(self.target, req)
        with self.assertRaises(InferenceError):
            await self.pool.infer(self.target, replace(req, allow_tools=True))
        self.assertEqual(len(self.records("session/new")), 1)
        self.assertFalse(self.records("session/prompt"))
        self.assertEqual((await self.pool.infer(self.target, req)).session_id, "x")

    async def test_group_without_fallback_never_uses_global_routes(self):
        panel = CharacterPanel(self.root / "panel")
        rev, data = panel.state()
        room = {"model_backend": "acp:b", "model_id": "m2", "model_fallback": "none", "gate_model_id": "gate",
                "model_session": "resume"}
        data["group_policies"] = {"12345": room}
        panel.save(rev, data)
        self.assertEqual(panel.snapshot("12345")["chat_model_override"], room)
        self.cfg["routing"]["proactive_gate"].update(backend="acp:a", model="global")
        gateway = OpenAICompatGateway(lambda: {"harness": self.cfg}, acp_pool=self.pool)
        self.addAsyncCleanup(gateway.close)
        self.assertEqual([t.backend for t in gateway.tier_specs(chat_override=room)], ["acp:b"])
        self.assertEqual(gateway.proactive_gate_spec(chat_override=room).backend, "acp:b")
        self.cfg["harnesses"][1]["enabled"] = False
        self.assertEqual(gateway.tier_specs(chat_override=room), [])
        self.assertIsNone(gateway.proactive_gate_spec(chat_override=room))
        for invalid in ({"model_fallback": "none"}, {**room, "model_fallback": "oops"},
                        {"model_backend": "acp:b", "model_session": "resume"}):
            rev, data = panel.state()
            data["group_policies"] = {"12345": invalid}
            with self.assertRaises(ValueError):
                panel.save(rev, data)

    async def test_group_policy_roundtrip_and_override(self):
        panel = CharacterPanel(self.root / "panel")
        rev, data = panel.state()
        override = {"model_backend": "acp:b", "model_id": "m2", "model_effort": "high"}
        data["group_policies"] = {"12345": override, "22222": {"model_id": "", "model_effort": None, "model_backend": None}}
        panel.save(rev, data)
        self.assertEqual(panel.snapshot("12345")["chat_model_override"], override)
        self.assertIsNone(panel.snapshot("22222")["chat_model_override"])
        gateway = OpenAICompatGateway(lambda: {"harness": self.cfg}, acp_pool=self.pool)
        self.addAsyncCleanup(gateway.close)
        targets = gateway.tier_specs(chat_override=override)
        self.assertEqual([(t.backend, t.model, t.effort) for t in targets],
                         [("acp:b", "m2", "high"), ("acp:a", "m1", "low")])
        self.assertEqual(gateway.tier_specs(chat_override={"model_id": "m1"}), gateway.tier_specs())
        for bad in ({"model_backend": "acp:UPPER"}, {"model_id": "bad\nmodel"}, {"model_effort": 1}):
            rev, data = panel.state()
            data["group_policies"] = {"12345": bad}
            with self.assertRaises(ValueError):
                panel.save(rev, data)

    async def test_legacy_routes_do_not_supply_models_to_another_instance(self):
        self.cfg["routing"]["backup"].update(backend="acp:b", model="fallback-only")
        gateway = OpenAICompatGateway(lambda: {"harness": self.cfg}, acp_pool=self.pool)
        self.addAsyncCleanup(gateway.close)
        room = {"model_backend": "acp:b"}
        self.assertIsNone(gateway.proactive_gate_spec(chat_override=room))
        self.cfg["routing"]["proactive_gate"].update(backend="acp:a", model="only-on-a")
        spec = gateway.proactive_gate_spec(chat_override=room)
        self.assertEqual((spec.backend, spec.model), ("acp:b", ""))
        self.assertEqual(gateway.tier_specs(chat_override=room)[0].model, "")

    async def test_shared_instance_follows_only_unpinned_defaults(self):
        self.cfg["routing"]["proactive_gate"].update(backend="acp:a", model="global")
        self.cfg["defaults"]["b"] = {"reply": "m2", "reply_effort": "high", "gate": "gate"}
        api = {"harness": self.cfg}
        gateway = OpenAICompatGateway(lambda: api, acp_pool=self.pool)
        self.addAsyncCleanup(gateway.close)
        room = {"model_backend": "acp:b"}
        spec = gateway.proactive_gate_spec(chat_override=room)
        self.assertEqual((spec.backend, spec.model), ("acp:b", "gate"))
        reply = gateway.tier_specs(chat_override=room)[0]
        self.assertEqual((reply.backend, reply.model, reply.effort), ("acp:b", "m2", "high"))
        room.update(gate_model_id="gate", gate_model_effort="low")
        self.assertEqual(gateway.proactive_gate_spec(chat_override=room).effort, "low")
        self.assertEqual(gateway.tier_specs(chat_override=room)[0].effort, "high")
        self.cfg["defaults"]["b"].update(gate="changed", reply="m1", reply_effort="low")
        self.assertEqual(gateway.proactive_gate_spec(chat_override=room).model, "gate")
        self.assertEqual(gateway.tier_specs(chat_override=room)[0].model, "m1")
        self.assertEqual(gateway.proactive_gate_spec().model, "global")
        room = {"model_backend": "acp:b", "model_id": "m2"}
        self.assertEqual(gateway.proactive_gate_spec(chat_override=room).model, "changed")
        self.assertEqual(gateway.tier_specs(chat_override=room)[0].effort, "")
        room["gate_model_id"] = "gate"
        engine = CharacterEngine("测试", lambda: api, acp_pool=self.pool)
        self.addAsyncCleanup(engine.close)
        _, draft, _ = await engine.decide_full_corpus(
            [("1", "人", "随便聊聊")], False, options={"reply"}, corpus=build_corpus_catalog(["今天不想上班"]),
            config={"chat_model_override": room},
        )
        self.assertEqual((draft.tier, draft.model), ("proactive_gate", "gate"))
        self.assertEqual(len(self.records("session/prompt", "b")), 1)
        self.assertFalse((self.root / "a").exists())

    def test_config_validation_and_env(self):
        self.assertEqual(harness_from_env({})["harnesses"], [])
        env = harness_from_env({"RELIC_ACP_COMMAND": "x", "RELIC_ACP_MODEL": "m"})
        self.assertEqual(env["routing"]["primary"]["model"], "m")
        for bad in ({"harnesses": [entry(self.root)] * 2}, {"routing": {"vision": {"backend": "acp:absent"}}},
                    {"routing": {"fast": {"timeout": 601}}}, {"harnesses": [{**entry(self.root), "args": "'"}]}):
            with self.assertRaises(ValueError):
                validate_harness_config(bad)
