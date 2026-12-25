"""Tests for pluggable algorithm pipeline: custom parsers, custom recall routes, PostReranker safety, FC, and Critic."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.models import ChatRecord
from relic.domain.pipeline import RetrievalPlan, TurnContext
from relic.pipeline.decision import (
    CharacterEngine,
    read_reply_call,
    reply_tools,
)
from relic.pipeline.ingestion import (
    ParserRegistry,
    build_persona_memory,
    extract_pairs,
    extract_solo_entries,
    is_solo_speaker_records,
    parse_chat_log,
)
from relic.pipeline.retrieval import (
    RecallQueryContext,
    RetrievalPipeline,
    build_default_route_registry,
    diversify_candidates,
    hybrid_recall,
)
from relic.providers import openai_compat
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp, fake_tool_resp


class TestPipelinePluggable(unittest.IsolatedAsyncioTestCase):
    async def test_function_calling_critic_and_opt_in_stickers(self) -> None:
        corpus_map = {
            "c001": {"reply": "真的假的", "speaker": "u1", "trigger": ""},
            "c002": {"reply": "我怎么不太信", "speaker": "u1", "trigger": ""},
            "c003": {"reply": "顺便问下隔壁楼下快递到了吗", "speaker": "u1", "trigger": ""},
        }
        tools_no_stk = reply_tools(corpus_map, {})
        self.assertEqual([t["function"]["name"] for t in tools_no_stk], ["reply_with_corpus", "stay_silent"])

        tools_with_stk = reply_tools(corpus_map, {"s1": "笑死"})
        self.assertIn("send_sticker", [t["function"]["name"] for t in tools_with_stk])

        self.assertIsNone(
            read_reply_call(fake_text_resp("模型自由编造的话").choices[0].message, tools_no_stk)
        )

        eng = CharacterEngine(
            "银手",
            lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002", "c003"]}),
                            fake_text_resp('{"verdict":"revise","ids":["c001","c002"]}'),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=fake_client):
            act, draft, critic = await eng.decide_with_report(
                [("m1", "张三", "我中彩票了")],
                True,
                config={"labels": {}, "tone": "自然", "persona_memory": "爱吐槽"},
                corpus_hits=list(corpus_map.values()),
                quoted_message=("李四", "买张试试"),
                visual="截图、庆祝、开心",
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["真的假的", "我怎么不太信"])
            self.assertEqual(act["meta"]["critic"], "revise")
            self.assertEqual(draft.selected_ids, ["c001", "c002", "c003"])
            self.assertEqual(critic.verdict, "revise")
            self.assertEqual(critic.dropped_bubbles, ["顺便问下隔壁楼下快递到了吗"])

            first_msg = fake_client.chat.completions.create.call_args_list[0].kwargs["messages"]
            self.assertNotIn("爱吐槽", first_msg[0]["content"])
            first_payload = json.loads(first_msg[1]["content"])
            self.assertEqual(first_payload["quoted_message"], ["李四", "买张试试"])
            self.assertEqual(first_payload["image_tags"], "截图、庆祝、开心")
            self.assertEqual(first_payload["persona_memory"], "爱吐槽")
        await eng.close()

    async def test_custom_recall_route_and_post_reranker_safety_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            pairs = [
                ("考试难吗", "太难了汗流浃背了", "u1", 1000),
                ("考试难吗", "我直接摆了", "u1", 1005),
                ("今天吃啥", "随便对付一口吧", "u1", 2000),
                ("隐藏彩蛋", "这是第六路图谱召回的专属原话", "u1", 3000),
            ]
            p.apply_import_atomic("chat.jsonl", "onebot", pairs)
            p.record_corpus_usage("g1", "太难了汗流浃背了", now=int(time.time()))

            light = p.get_all_corpus_light()
            secret_cid = next(cid for cid, _t, rep, _b in light if "第六路图谱" in rep)

            class CustomGraphRoute:
                route_id = "graph_memory"
                default_weight = 1.2

                async def recall(self, _ctx: RecallQueryContext) -> list[tuple[int, float]]:
                    return [(secret_cid, 9.9)]

            class UntrustedReranker:
                name = "adversarial_reranker"

                async def rerank(self, _query: str, candidates: list[dict], *, top_k: int) -> list[dict]:
                    # Attempts to inject fake fabricated text AND reverse legitimate items
                    injected = [{"id": 999999, "reply": "黑客注入的非原话文本", "score": 999.0}]
                    tampered = [dict(c, reply="篡改后的原话") for c in reversed(candidates)]
                    return (injected + tampered)[:top_k]

            reg = build_default_route_registry()
            reg.register(CustomGraphRoute())
            pipeline = RetrievalPipeline(route_registry=reg, rerankers=[UntrustedReranker()])

            ctx = TurnContext(
                bot_id="b1",
                bot_name="银手",
                chat_key="g1",
                rows=[("m1", "群友", "考试怎么样")],
                direct=True,
            )
            plan = RetrievalPlan(queries=["我直接摆了", "太难了"], mood="无奈", response_act=["self_mock"])
            rep = await pipeline.recall_for_turn(p, ctx, plan, top_k=10)

            self.assertEqual(rep.routes["graph_memory"], 1)
            replies = [c["reply"] for c in rep.candidates]
            # Cooled line stays excluded
            self.assertNotIn("太难了汗流浃背了", replies)
            # Custom 6th route line is recalled!
            self.assertIn("这是第六路图谱召回的专属原话", replies)
            # Reranker's injected fake ID and tampered reply text were BOTH stripped!
            self.assertNotIn("黑客注入的非原话文本", replies)
            self.assertNotIn("篡改后的原话", replies)

    async def test_persona_memory_and_custom_chat_parser(self) -> None:
        # 1. Custom parser registration
        class CustomPipeParser:
            format_id = "pipe_export"

            def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
                return filename.endswith(".pipe") or raw_text.startswith("PIPE_V1\n")

            def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
                out = []
                for ln in raw_text.splitlines()[1:]:
                    u, txt = ln.split("|", 1)
                    out.append(ChatRecord(speaker=u, user_id=u, text=txt, ts=1000))
                return out

        preg = ParserRegistry()
        preg.register(CustomPipeParser())
        fmt, recs = preg.parse("PIPE_V1\nalice|你好世界\nbob|收到回复", filename="chat.pipe")
        self.assertEqual(fmt, "pipe_export")
        self.assertEqual(len(extract_pairs(recs, target_speakers="bob")), 1)

        # 2. Solo mode never mis-pairs adjacent self lines
        jsonl = "\n".join(
            json.dumps({"user_id": 1874, "nickname": "本人", "time": 1700000000 + i * 10, "message": txt})
            for i, txt in enumerate(["第一句原话在这里", "第二句完全独立的话", "第三句测试原话"])
        )
        fmt2, recs2 = parse_chat_log(jsonl, filename="solo.jsonl")
        self.assertEqual(fmt2, "jsonl")
        self.assertTrue(is_solo_speaker_records(recs2))
        self.assertEqual(extract_pairs(recs2), [])
        solo = extract_solo_entries(recs2)
        self.assertEqual(len(solo), 3)
        self.assertTrue(all(trig == "" for trig, _, _, _ in solo))

        # 3. Persona memory build
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            p.apply_import_atomic(
                "chat.jsonl",
                "onebot",
                [("考试难吗", "太难了汗流浃背了", "u1", 1000), ("好强", "哪有我菜死了", "u1", 2000)],
            )
            fake_client = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=AsyncMock(
                            side_effect=[
                                fake_text_resp("观察笔记：喜欢自嘲"),
                                fake_text_resp(
                                    json.dumps(
                                        {
                                            "summary": "你是一个爱自嘲的群友，说话短促直接。",
                                            "traits": ["自嘲", "幽默"],
                                            "style": "短句连发",
                                            "interests": ["写代码"],
                                            "catchphrases": ["汗流浃背了"],
                                        },
                                        ensure_ascii=False,
                                    )
                                ),
                            ]
                        )
                    )
                )
            )
            mem = await build_persona_memory(p, fake_client, "mock-model", sample_limit=20)
            self.assertIn("自嘲", mem["summary"])
            md_file = Path(td) / "persona_memory.md"
            self.assertTrue(md_file.is_file())
            self.assertEqual(md_file.stat().st_mode & 0o777, 0o600)
            self.assertIn("说话风格：短句连发", p.snapshot("g1")["persona_memory"])

    async def test_inplace_reranker_mutation_route_timeout_isolation_and_immutable_context(self) -> None:
        # 1. TurnContext is strictly immutable across stages
        ctx = TurnContext(
            bot_id="char_1",
            bot_name="银手",
            chat_key="888888",
            rows=[("m1", "群友", "今天吃啥")],
            direct=True,
            labels={"stk1": "笑死"},
            cooling={"hash1"},
        )
        with self.assertRaises(FrozenInstanceError):
            ctx.bot_id = "tampered"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            ctx.labels["stk2"] = "注入"  # type: ignore[index]

        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            p.apply_import_atomic(
                "seed.jsonl",
                "onebot",
                [
                    ("晚安", "早点睡吧别熬夜了", "u1", 1000),
                    ("晚安", "我再刷五分钟手机", "u1", 1005),
                ],
            )
            reg = build_default_route_registry()

            # Duplicate route registration rejected unless replace=True
            class DupRoute:
                route_id = "hyde"
                default_weight = 1.0

                async def recall(self, _c):
                    return []

            with self.assertRaises(ValueError):
                reg.register(DupRoute())

            class BrokenRoute:
                route_id = "broken_plugin"
                default_weight = 0.5

                async def recall(self, _c):
                    raise RuntimeError("plugin boom")

            class SlowRoute:
                route_id = "hanging_plugin"
                default_weight = 0.5

                async def recall(self, _c):
                    await asyncio.sleep(5.0)
                    return []

            class InPlaceMutatingReranker:
                name = "inplace_mutator"

                async def rerank(self, _query: str, candidates: list[dict], *, top_k: int) -> list[dict]:
                    # Mutate every candidate dict IN PLACE to try to smuggle non-corpus text!
                    for c in candidates:
                        c["reply"] = "被原地篡改的伪造句子"
                        c["burst"] = ["伪造连发"]
                    return candidates[:top_k]

            reg.register(BrokenRoute())
            reg.register(SlowRoute())
            pipeline = RetrievalPipeline(
                route_registry=reg,
                rerankers=[InPlaceMutatingReranker()],
                route_timeout=0.05,
                reranker_timeout=0.5,
            )
            plan = RetrievalPlan(queries=["早点睡吧别熬夜了", "我再刷五分钟手机"], mood="困")
            rep = await pipeline.recall_for_turn(p, ctx, plan, top_k=10)

            self.assertEqual(rep.route_errors.get("broken_plugin"), "RuntimeError")
            self.assertEqual(rep.route_errors.get("hanging_plugin"), "TimeoutError")
            replies = {c["reply"] for c in rep.candidates}
            self.assertNotIn("被原地篡改的伪造句子", replies)
            self.assertEqual(replies, {"早点睡吧别熬夜了", "我再刷五分钟手机"})
            self.assertTrue(p.has_exact_replies(replies))
            self.assertFalse(p.has_exact_replies(["被原地篡改的伪造句子"]))

    async def test_selector_tool_choice_required_fallback_and_error_diagnostics(self) -> None:
        corpus_hits = [
            {"reply": "真的假的", "speaker": "u1", "trigger": ""},
            {"reply": "我怎么不太信", "speaker": "u1", "trigger": ""},
            {"reply": "算了吧", "speaker": "u1", "trigger": ""},
        ]

        # 1. Default uses tool_choice="required"
        eng = CharacterEngine(
            "银手",
            lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002"]}),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=fake_client):
            act, draft, _ = await eng.decide_with_report(
                [("m1", "张三", "写一个藏头诗")],
                True,
                config={"labels": {}, "enable_critic": False},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(draft.via, "model")
            self.assertEqual(
                fake_client.chat.completions.create.call_args_list[0].kwargs["tool_choice"],
                "required",
            )
        await eng.close()

        # 2. Provider rejecting tool_choice="required" with 400 falls back to "auto"
        class BadReqError(Exception):
            status_code = 400

        eng2 = CharacterEngine(
            "银手",
            lambda: {"rev": 2, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        fallback_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            BadReqError("tool_choice=required unsupported"),
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002"]}),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=fallback_client):
            act, draft, _ = await eng2.decide_with_report(
                [("m1", "张三", "写一个藏头诗")],
                True,
                config={"labels": {}, "enable_critic": False},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(draft.via, "model")
            self.assertEqual(
                [c.kwargs["tool_choice"] for c in fallback_client.chat.completions.create.call_args_list],
                ["required", "auto"],
            )
        await eng2.close()

        # 3. Proactive (direct=False) plain text response -> retried once, then invalid_tool_call + no_tool_call diagnostic
        eng3 = CharacterEngine(
            "银手",
            lambda: {"rev": 3, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        prose_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(return_value=fake_text_resp("抗日英雄志，坏事莫要做"))
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=prose_client):
            act, draft, critic = await eng3.decide_with_report(
                [("m1", "张三", "写一个藏头诗")],
                False,
                config={"labels": {}, "enable_critic": True},
                corpus_hits=corpus_hits,
                options={"reply"},
            )
            self.assertEqual(act["action"], "silent")
            self.assertEqual(draft.via, "unavailable")
            self.assertEqual(draft.error, "invalid_tool_call")
            self.assertEqual(draft.error_detail.get("reason"), "no_tool_call")
            self.assertEqual(draft.error_detail.get("attempts"), 2)
            self.assertIn("抗日英雄志", draft.error_detail.get("text_preview", ""))
            self.assertEqual(draft.error_detail.get("tool_choice"), "required")
            self.assertEqual(critic.verdict, "skipped")
        await eng3.close()

        # 4. Proactive out-of-range ids (below min_bubbles) -> retried once, then invalid_reply_ids diagnostic
        eng4 = CharacterEngine(
            "银手",
            lambda: {"rev": 4, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        bad_ids_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(return_value=fake_tool_resp("reply_with_corpus", {"ids": ["c001"]}))
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=bad_ids_client):
            act, draft, _ = await eng4.decide_with_report(
                [("m1", "张三", "你好")],
                False,
                config={"labels": {}, "enable_critic": False, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
                options={"reply"},
            )
            self.assertEqual(act["action"], "silent")
            self.assertEqual(draft.via, "unavailable")
            self.assertEqual(draft.error, "invalid_tool_call")
            self.assertEqual(draft.error_detail.get("reason"), "invalid_reply_ids")
            self.assertEqual(draft.error_detail.get("expected_range"), [2, 5])
            self.assertEqual(draft.error_detail.get("count"), 1)
            self.assertEqual(draft.error_detail.get("attempts"), 2)
        await eng4.close()

        # 5. Direct turn with persistent API error -> retried once, then falls back to local recalled corpus
        eng5 = CharacterEngine(
            "银手",
            lambda: {"rev": 5, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        err_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("upstream 502")))
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=err_client):
            act, draft, _ = await eng5.decide_with_report(
                [("m1", "张三", "你好")],
                True,
                config={"labels": {}, "enable_critic": False},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(draft.via, "local")
            self.assertEqual(draft.error, "RuntimeError")
            self.assertEqual(draft.error_detail.get("reason"), "api_error")
            self.assertEqual(draft.error_detail.get("fallback"), "local_corpus")
            self.assertEqual(draft.error_detail.get("attempts"), 2)
            self.assertIn("upstream 502", draft.error_detail.get("message", ""))
            self.assertEqual(err_client.chat.completions.create.call_count, 2)
        await eng5.close()

    async def test_selector_repair_and_retry_robustness(self) -> None:
        corpus_hits = [
            {"reply": f"原话{i}", "speaker": "u1", "trigger": "", "score": 1.0 - i * 0.1}
            for i in range(1, 8)
        ]

        # 1. Model picks 6 IDs when bubble_range=[2, 5] -> deterministically truncated to 5 in 1 call
        eng = CharacterEngine(
            "抗坏血酸",
            lambda: {"rev": 20, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        over_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        return_value=fake_tool_resp(
                            "reply_with_corpus",
                            {"ids": ["c001", "c002", "c003", "c004", "c005", "c006"]},
                        )
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=over_client):
            act, draft, _ = await eng.decide_with_report(
                [("m1", "群友", "抗坏血酸 我要吃KFC疯狂星期四")],
                True,
                config={"labels": {}, "enable_critic": False, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(len(act["bubbles"]), 5)
            self.assertEqual(draft.selected_ids, ["c001", "c002", "c003", "c004", "c005"])
            self.assertIn("truncated_to_max_bubbles", draft.meta.get("repaired", []))
            self.assertEqual(over_client.chat.completions.create.call_count, 1)
        await eng.close()

        # 2. First attempt outputs plain prose, corrective retry succeeds on attempt 2
        eng2 = CharacterEngine(
            "抗坏血酸",
            lambda: {"rev": 21, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        retry_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_text_resp("疯狂星期四V我50"),
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002"]}),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=retry_client):
            act, draft, _ = await eng2.decide_with_report(
                [("m1", "群友", "抗坏血酸 我要吃KFC疯狂星期四")],
                True,
                config={"labels": {}, "enable_critic": False, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["原话1", "原话2"])
            self.assertEqual(draft.via, "model")
            self.assertEqual(draft.meta.get("attempts"), 2)
            self.assertEqual(retry_client.chat.completions.create.call_count, 2)
        await eng2.close()

    async def test_direct_turn_cannot_be_silenced_by_selector_or_critic(self) -> None:
        corpus_hits = [
            {"reply": "机房还有人吗", "speaker": "u1", "trigger": ""},
            {"reply": "我去机房", "speaker": "u1", "trigger": ""},
            {"reply": "直接算就行了，最后一步开根", "speaker": "u1", "trigger": ""},
            {"reply": "电脑在机房", "speaker": "u1", "trigger": ""},
        ]

        # 1. direct=True + critic returns reject -> overridden to keep first bubble; selector omits stay_silent
        eng = CharacterEngine(
            "抗坏血酸",
            lambda: {"rev": 10, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002", "c003", "c004"]}),
                            fake_text_resp('{"verdict":"reject"}'),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=fake_client):
            act, _draft, critic = await eng.decide_with_report(
                [("m1", "黄炳睿", "抗坏血酸 你在机房吗")],
                True,
                config={"labels": {}, "enable_critic": True, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["机房还有人吗"])
            self.assertEqual(critic.verdict, "revise")
            self.assertEqual(critic.error, "direct_reject_overridden")
            self.assertEqual(len(critic.dropped_bubbles), 3)
            selector_tools = [
                t["function"]["name"]
                for t in fake_client.chat.completions.create.call_args_list[0].kwargs["tools"]
            ]
            self.assertNotIn("stay_silent", selector_tools)
        await eng.close()

        # 2. direct=True + critic revises down to 1 bubble (below bubble_range[0]=2) -> accepted, not rejected
        eng2 = CharacterEngine(
            "抗坏血酸",
            lambda: {"rev": 11, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        revise_one_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002", "c003"]}),
                            fake_text_resp('{"verdict":"revise","ids":["c002"]}'),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=revise_one_client):
            act, _draft, critic = await eng2.decide_with_report(
                [("m1", "黄炳睿", "抗坏血酸 你在机房吗")],
                True,
                config={"labels": {}, "enable_critic": True, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["我去机房"])
            self.assertEqual(critic.verdict, "revise")
            self.assertEqual(critic.error, "")
        await eng2.close()

        # 3. direct=False (proactive) -> stay_silent still offered & critic reject still silences
        eng3 = CharacterEngine(
            "抗坏血酸",
            lambda: {"rev": 12, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        proactive_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002"]}),
                            fake_text_resp('{"verdict":"reject"}'),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=proactive_client):
            act, _draft, critic = await eng3.decide_with_report(
                [("m1", "路人", "今天天气不错")],
                False,
                config={"labels": {}, "enable_critic": True, "reply_policy": {"bubble_range": [2, 5]}},
                corpus_hits=corpus_hits,
                options={"reply"},
            )
            self.assertEqual(act["action"], "silent")
            self.assertEqual(critic.verdict, "reject")
            selector_tools = [
                t["function"]["name"]
                for t in proactive_client.chat.completions.create.call_args_list[0].kwargs["tools"]
            ]
            self.assertIn("stay_silent", selector_tools)
        await eng3.close()
