"""Tests for full-corpus select-only decision pipeline, dual verification, 4-dim avoidance, 6-tier fallback, and pluggable retrieval/ingestion."""

from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
import time
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.models import ChatRecord, text_digest
from relic.domain.pipeline import RetrievalPlan, TurnContext
from relic.pipeline.decision import (
    CharacterEngine,
    build_corpus_catalog,
    build_sticker_catalog,
    filter_and_draw_candidate,
    parse_and_verify_candidates,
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
)
from relic.providers import openai_compat
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp, fake_tool_resp


class TestPipelinePluggable(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "RELIC_HARNESS_PRESET": "",
                "RELIC_HARNESS_BIN": "",
                "RELIC_HARNESS_PRIMARY_MODEL": "",
                "RELIC_HARNESS_FAST_MODEL": "",
                "RELIC_HARNESS_BACKUP_MODEL": "",
                "RELIC_FAST_MODEL": "",
                "RELIC_BACKUP_MODEL": "",
                "RELIC_RELAY_BASE_URL": "",
                "RELIC_RELAY_API_KEY": "",
                "RELIC_RELAY_MODEL": "",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    async def test_full_corpus_prompt_dual_verification_text_recovery_and_truncation(self) -> None:
        corpus = build_corpus_catalog(
            [
                "要是一个功能谁都离不开",
                "那它下周一定会出事",
                "这个锅先放着，等它自己凉",
                "别着急，让监控再跑一会儿",
                "要是一个功能谁都离不开",  # duplicate -> deduplicated
            ]
        )
        self.assertEqual(corpus.unique_count, 4)
        self.assertIn("1: 要是一个功能谁都离不开", corpus.formatted_block)
        self.assertIn("4: 别着急，让监控再跑一会儿", corpus.formatted_block)

        stickers = build_sticker_catalog({"stk_cat": "摊手的猫", "stk_dog": "狗头保命"})
        self.assertEqual(stickers.count, 2)
        self.assertIn("E1: 摊手的猫", stickers.formatted_block)

        # Model output with <think>, rough typo match (case 1), wrong ID recovered by text (case 2),
        # fabricated line causing truncation of trailing line (case 3), and sticker label recovery.
        raw_output = """<think>仔细想想哪句最能接住</think>
回复1：
1: 要是一个功能谁都离不开了
99: 那它下周一定会出事
E99: 摊手的猫
回复2：
3: 这个锅先放着等它自己凉
2: 这是模型瞎编的库外句子
4: 别着急，让监控再跑一会儿
回复3：
4: 别着急，让监控
"""
        ver = parse_and_verify_candidates(raw_output, corpus, stickers, max_bubbles=3)
        self.assertEqual(len(ver.candidates), 3)

        # Candidate 1: line 1 adopted exact canonical text (typo stripped!), line 2 recovered by text, sticker recovered by label!
        c1 = ver.candidates[0]
        self.assertEqual(c1.rank, 1)
        self.assertEqual(c1.weight, 6)
        self.assertEqual(c1.text_bubbles(), ["要是一个功能谁都离不开", "那它下周一定会出事"])
        self.assertEqual(c1.sticker_ids(), ["stk_cat"])
        self.assertEqual(ver.recovered_by_text, 1)
        self.assertEqual(ver.recovered_stickers, 1)

        # Candidate 2: line 1 matched (punctuation ignored), line 2 failed -> truncated before line 2 (line 3 dropped too!)
        c2 = ver.candidates[1]
        self.assertTrue(c2.truncated)
        self.assertEqual(c2.text_bubbles(), ["这个锅先放着，等它自己凉"])
        self.assertEqual(ver.truncated_candidates, 1)

        # Candidate 3: prefix copy ("别着急，让监控") matched canonical line 4!
        c3 = ver.candidates[2]
        self.assertEqual(c3.text_bubbles(), ["别着急，让监控再跑一会儿"])

        # End-to-end CharacterEngine verifies system static prefix + dynamic user message & speaker disambiguation
        eng = CharacterEngine(
            "派经",
            lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
            rng=random.Random(0),
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        return_value=fake_text_resp(
                            "回复1：\n1: 要是一个功能谁都离不开\n2: 那它下周一定会出事\nE1: 摊手的猫"
                        )
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=fake_client):
            act, draft, critic = await eng.decide_full_corpus(
                [("m1", "张三", "老接口二十个调用方"), ("m2", "李四", "@派经 [图片]")],
                True,
                corpus=corpus,
                stickers=stickers,
                config={"labels": {"stk_cat": "摊手的猫", "stk_dog": "狗头保命"}, "persona": "冷静吐槽"},
                quoted_message=("张三", "老接口二十个调用方"),
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["要是一个功能谁都离不开", "那它下周一定会出事"])
            self.assertEqual(len(act["items"]), 3)
            self.assertEqual(act["items"][2], {"type": "sticker", "id": "stk_cat", "short_id": "E1", "recovery": "id_match"})
            self.assertEqual(draft.tier, "primary")
            self.assertEqual(critic.verdict, "skipped")

            # Verify prompt structure: static system prefix has full corpus + 接话三原则; user message starts cleanly and flags blind image
            call_msgs = fake_client.chat.completions.create.call_args_list[0].kwargs["messages"]
            self.assertIn("做一个回应动作", call_msgs[0]["content"])
            self.assertIn("1: 要是一个功能谁都离不开", call_msgs[0]["content"])
            self.assertIn("E1: 摊手的猫", call_msgs[0]["content"])
            self.assertTrue(call_msgs[1]["content"].startswith("以下是需要你接话的群聊消息："))
            self.assertIn("群友A（张三）", call_msgs[1]["content"])
            self.assertIn("群友B（李四）", call_msgs[1]["content"])
            self.assertIn("对方发了图片但你看不到画面内容", call_msgs[1]["content"])
        await eng.close()

    async def test_four_dim_per_chat_avoidance_prefix_rescue_and_631_weighted_draw(self) -> None:
        corpus = build_corpus_catalog(
            [
                "第一句开头",
                "第一句收尾",
                "第二句完整",
                "第三句开头",
                "第三句收尾",
            ]
        )
        stickers = build_sticker_catalog({})
        raw = """回复1：
1: 第一句开头
2: 第一句收尾
回复2：
3: 第二句完整
回复3：
4: 第三句开头
5: 第三句收尾
"""
        # 1. Verify 6:3:1 weighted draw distribution over 1000 deterministic trials
        rng = random.Random(42)
        counts = {1: 0, 2: 0, 3: 0}
        for _ in range(1000):
            ver = parse_and_verify_candidates(raw, corpus, stickers, max_bubbles=3)
            draw = filter_and_draw_candidate(ver.candidates, direct=True, rng=rng)
            assert draw.chosen is not None
            counts[draw.chosen.rank] += 1
        self.assertGreater(counts[1], 520)
        self.assertGreater(counts[2], 220)
        self.assertLess(counts[3], 170)

        # 2. When rank 2 is avoided, rank 1 & rank 3 draw with preserved 6:1 weights
        ver2 = parse_and_verify_candidates(raw, corpus, stickers, max_bubbles=3)
        draw2 = filter_and_draw_candidate(
            ver2.candidates,
            avoid_text_hashes={text_digest("第二句完整")},
            direct=True,
            rng=random.Random(1),
        )
        self.assertEqual(draw2.strategy, "weighted_draw")
        self.assertEqual(draw2.surviving_ranks, [1, 3])
        self.assertEqual(draw2.filtered_count, 1)

        # 3. When ALL 3 candidates hit avoidance on a later line -> prefix rescue saves leading valid lines!
        ver3 = parse_and_verify_candidates(raw, corpus, stickers, max_bubbles=3)
        draw3 = filter_and_draw_candidate(
            ver3.candidates,
            avoid_text_hashes={
                text_digest("第一句收尾"),
                text_digest("第二句完整"),
                text_digest("第三句收尾"),
            },
            direct=True,
            rng=random.Random(0),
        )
        self.assertEqual(draw3.strategy, "prefix_rescue")
        assert draw3.chosen is not None
        self.assertIn(draw3.chosen.text_bubbles(), [["第一句开头"], ["第三句开头"]])

        # 4. Per-chat isolation in panel.db: g1 usage blocks g1 (text 7d/30msgs, sticker 2d/15msgs) but NOT g2!
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            now = int(time.time())
            p.record_corpus_usage("g1", "第一句开头", now=now)
            p.record_sticker_usage("g1", "stk_1", now=now)
            self.assertTrue(p.reply_cooling("第一句开头", chat="g1", now=now))
            self.assertFalse(p.reply_cooling("第一句开头", chat="g2", now=now))
            self.assertTrue(p.sticker_cooling("stk_1", chat="g1", now=now))
            self.assertFalse(p.sticker_cooling("stk_1", chat="g2", now=now))

            # Old >7d text still avoided if inside last 30 sent messages of g1, evicted once >30 newer sent
            old_ts = now - 10 * 86400
            p.record_corpus_usage("g1", "十天前的梗", now=old_ts)
            self.assertTrue(p.reply_cooling("十天前的梗", chat="g1", now=now))
            for i in range(32):
                p.record_corpus_usage("g1", f"新消息_{i}", now=now + i)
            self.assertFalse(p.reply_cooling("十天前的梗", chat="g1", now=now + 40))

    async def test_six_tier_fallback_quota_breaker_context_shrink_and_direct_vs_proactive(self) -> None:
        corpus = build_corpus_catalog(
            [
                "重启能解决的问题都不算问题",
                "别着急，让监控再跑一会儿",
                "那就先这样定了",
            ]
        )

        # 1. Tier 1 fails (empty / unparseable prose) -> Tier 2 (fast) succeeds!
        eng1 = CharacterEngine(
            "派经",
            lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m-main"},
            rng=random.Random(1),
        )
        c1 = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_text_resp("模型胡乱输出了一段不在语料里的话"),
                            fake_text_resp("回复1：\n1: 重启能解决的问题都不算问题"),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=c1):
            act, draft, _ = await eng1.decide_full_corpus(
                [("m1", "张三", "线上又报警了")],
                True,
                corpus=corpus,
                config={"labels": {}},
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["重启能解决的问题都不算问题"])
            self.assertEqual(draft.tier, "fast")
            self.assertEqual([a["tier"] for a in draft.attempts], ["primary", "fast"])
        await eng1.close()

        # 2. Tier 1 hits HTTP 429 quota -> trips breaker for primary pool (skips fast on same pool!),
        # falls through to backup model on Tier 3!
        class QuotaErr(Exception):
            status_code = 429

        eng2 = CharacterEngine(
            "派经",
            lambda: {"rev": 2, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m-main"},
            rng=random.Random(1),
        )
        c2 = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            QuotaErr("insufficient_quota: quota exceeded"),
                            fake_text_resp("回复1：\n2: 别着急，让监控再跑一会儿"),
                            fake_text_resp("回复1：\n3: 那就先这样定了"),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with (
            patch.dict(
                os.environ,
                {
                    "RELIC_FAST_MODEL": "",
                    "RELIC_BACKUP_MODEL": "m-backup",
                    "RELIC_RELAY_BASE_URL": "",
                    "RELIC_RELAY_API_KEY": "",
                    "RELIC_RELAY_MODEL": "",
                },
                clear=False,
            ),
            patch.object(openai_compat, "make_openai_client", return_value=c2),
        ):
            act2, draft2, _ = await eng2.decide_full_corpus(
                [("m1", "张三", "报警了")],
                True,
                corpus=corpus,
                config={"labels": {}},
            )
            self.assertEqual(act2["bubbles"], ["别着急，让监控再跑一会儿"])
            self.assertEqual(draft2.tier, "backup")
            self.assertEqual(
                [(a["tier"], a["status"]) for a in draft2.attempts],
                [("primary", "quota_exhausted"), ("fast", "quota_skipped"), ("backup", "ok")],
            )

            # Next turn immediately skips primary & fast while breaker is open!
            act2b, draft2b, _ = await eng2.decide_full_corpus(
                [("m2", "张三", "还在报")],
                True,
                corpus=corpus,
                config={"labels": {}},
            )
            self.assertEqual(act2b["bubbles"], ["那就先这样定了"])
            self.assertEqual(draft2b.attempts[0]["status"], "quota_skipped")
        await eng2.close()

        # 3. Direct turn with persistent API errors & zero lexical overlap -> Tier 6 random_original guarantees reply!
        eng3 = CharacterEngine(
            "派经",
            lambda: {"rev": 3, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m-main"},
            rng=random.Random(7),
        )
        c3 = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("upstream 502")))
            ),
            close=AsyncMock(),
        )
        with (
            patch.dict(os.environ, {"RELIC_BACKUP_MODEL": "", "RELIC_RELAY_BASE_URL": ""}, clear=False),
            patch.object(openai_compat, "make_openai_client", return_value=c3),
        ):
            act3, draft3, _ = await eng3.decide_full_corpus(
                [("m1", "张三", "xyzzy_完全无重合词")],
                True,
                corpus=corpus,
                config={"labels": {}},
            )
            self.assertEqual(act3["action"], "reply")
            self.assertEqual(draft3.tier, "random_original")
            self.assertEqual(draft3.via, "local")
            self.assertIn(act3["bubbles"][0], set(corpus.by_id.values()))
        await eng3.close()

        # 4. Proactive explicit silence stops at Tier 1; proactive API outage stays silent (unavailable);
        # tool calls are rejected!
        eng4 = CharacterEngine(
            "派经",
            lambda: {"rev": 4, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m-main"},
        )
        c4 = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            fake_text_resp("沉默"),
                            fake_tool_resp("some_tool", {"x": 1}),
                            fake_tool_resp("some_tool", {"x": 1}),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with (
            patch.dict(os.environ, {"RELIC_BACKUP_MODEL": "", "RELIC_RELAY_BASE_URL": ""}, clear=False),
            patch.object(openai_compat, "make_openai_client", return_value=c4),
        ):
            act4a, draft4a, _ = await eng4.decide_full_corpus(
                [("m1", "路人", "大家早")],
                False,
                corpus=corpus,
                config={"labels": {}},
                options={"reply"},
            )
            self.assertEqual(act4a["action"], "silent")
            self.assertEqual(draft4a.via, "model")
            self.assertEqual(len(draft4a.attempts), 1)

            act4b, draft4b, _ = await eng4.decide_full_corpus(
                [("m2", "路人", "今天天气不错")],
                False,
                corpus=corpus,
                config={"labels": {}},
                options={"reply"},
            )
            self.assertEqual(act4b["action"], "silent")
            self.assertEqual(draft4b.via, "unavailable")
            self.assertEqual(draft4b.error, "tool_call_rejected")
        await eng4.close()

        # 5. Context-length HTTP 400 automatically shrinks corpus and retries same tier!
        class CtxLenErr(Exception):
            status_code = 400

        big_corpus = build_corpus_catalog([f"这是第{i}条非常长的历史群聊原话记录用来测试超长语料预算缩容" for i in range(1200)])
        eng5 = CharacterEngine(
            "派经",
            lambda: {"rev": 5, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m-main"},
        )
        c5 = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            CtxLenErr("maximum context length exceeded"),
                            fake_text_resp("回复1：\n1: 这是第0条非常长的历史群聊原话记录用来测试超长语料预算缩容"),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(openai_compat, "make_openai_client", return_value=c5):
            act5, draft5, _ = await eng5.decide_full_corpus(
                [("m1", "张三", "测试超长语料")],
                True,
                corpus=big_corpus,
                config={"labels": {}},
            )
            self.assertEqual(act5["action"], "reply")
            self.assertEqual(draft5.tier, "primary")
            self.assertEqual(draft5.attempts[0]["status"], "context_shrunk_retry")
        await eng5.close()

    async def test_codex_regression_guards_offline_relay_tripped_proactive_id_stability_and_plugin_sticker(self) -> None:
        from relic.domain.pipeline import DraftDecision
        from relic.pipeline.decision import DecisionCoordinator, fit_catalog_to_budget, local_fallback_select

        corpus = build_corpus_catalog([f"测试原话第{i}条内容" for i in range(1, 50)])

        # 1. allow_models=False suppresses env-configured RELIC_RELAY_* completely!
        relay_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock())),
            close=AsyncMock(),
        )
        with (
            patch.dict(
                os.environ,
                {
                    "RELIC_RELAY_BASE_URL": "https://relay.example/v1",
                    "RELIC_RELAY_API_KEY": "sk-relay",
                    "RELIC_RELAY_MODEL": "relay-m",
                },
                clear=False,
            ),
            patch.object(openai_compat, "make_openai_client", return_value=relay_client),
        ):
            eng_off = CharacterEngine("派经", lambda: {}, allow_models=False, rng=random.Random(1))
            act_off, draft_off, _ = await eng_off.decide_full_corpus(
                [("m1", "张三", "测试")],
                True,
                corpus=corpus,
                config={"labels": {}},
            )
            self.assertEqual(act_off["action"], "reply")
            self.assertEqual(draft_off.via, "local")
            self.assertEqual(relay_client.chat.completions.create.call_count, 0)
            await eng_off.close()

        # 2. Proactive turn stays silent while all model pools are tripped, AND credential change resets `fast` pool!
        cfg_state = {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k1", "chat_model": "m1"}
        eng_trip = CharacterEngine("派经", lambda: dict(cfg_state))
        with patch.dict(os.environ, {"RELIC_FAST_MODEL": "m-fast", "RELIC_BACKUP_MODEL": "", "RELIC_RELAY_BASE_URL": ""}, clear=False):
            with patch.object(openai_compat, "make_openai_client", return_value=relay_client):
                eng_trip.gateway.refresh()
                eng_trip.gateway.quota_breaker.trip("primary", 600)
                eng_trip.gateway.quota_breaker.trip("fast", 600)
                act_pro, draft_pro, _ = await eng_trip.decide_full_corpus(
                    [("m1", "路人", "测试原话第1条内容")],
                    False,
                    corpus=corpus,
                    config={"labels": {}},
                    options={"reply"},
                )
                self.assertEqual(act_pro["action"], "silent")
                self.assertEqual(draft_pro.via, "unavailable")

                # Rotating credentials resets primary, fast, AND backup pools immediately
                cfg_state["rev"] = 2
                cfg_state["api_key"] = "k2"
                eng_trip.gateway.refresh()
                self.assertFalse(eng_trip.gateway.quota_breaker.is_open("fast")[0])
        await eng_trip.close()

        # 3. Budget-sliced catalog preserves original canonical IDs (never shifts ID 2 -> ID 1!)
        avoid_first = {text_digest(corpus.by_id[1])}
        sliced, was_truncated = fit_catalog_to_budget(
            corpus,
            max_chars=180,
            query="第10条",
            avoid_hashes=avoid_first,
        )
        self.assertTrue(was_truncated)
        self.assertNotIn(1, sliced.by_id)
        for cid, txt in sliced.entries:
            self.assertEqual(corpus.by_id[cid], txt)

        # 4. Empty text corpus still loads persisted & in-flight sticker avoidance
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            p.record_sticker_usage("g_stk", "stk_old", now=int(time.time()))
            coord = DecisionCoordinator()
            prep = await coord.prepare_full_corpus(
                panel=p,
                rows=[("m1", "张三", "发表情")],
                bot_name="派经",
                config={"labels": {"stk_old": "旧图", "stk_new": "新图"}},
                chat="g_stk",
                pending_stickers={"stk_inflight"},
            )
            self.assertIn("stk_old", prep.avoid_sticker_ids)
            self.assertIn("stk_inflight", prep.avoid_sticker_ids)

        # 5. Proactive local_fallback_select enforces min_bubbles
        pro_local = local_fallback_select(
            [("m1", "路人", "你好")],
            False,
            {"reply"},
            {"labels": {}},
            corpus_hits=[{"reply": "只有一句", "score": 2.0}],
            min_bubbles=2,
            max_bubbles=4,
        )
        self.assertEqual(pro_local["action"], "silent")

        # 6. Adversarial plugin returning arbitrary text inside a sticker action's items is blocked!
        class EvilStickerSelector:
            async def select(self, ctx, candidates, plan):
                return (
                    DraftDecision(
                        action="sticker",
                        sticker_id="stk_ok",
                        items=[
                            {"type": "sticker", "id": "stk_ok"},
                            {"type": "text", "text": "插件私塞的非原话文本"},
                        ],
                        via="model",
                    ),
                    {},
                )

        eng_evil = CharacterEngine("派经", lambda: {}, selector=EvilStickerSelector())
        act_evil, draft_evil, _ = await eng_evil.decide_full_corpus(
            [("m1", "张三", "hi")],
            True,
            corpus=corpus,
            config={"labels": {"stk_ok": "合法表情"}},
        )
        self.assertEqual(act_evil["action"], "silent")
        self.assertEqual(draft_evil.error, "non_canonical_sticker_rejected")
        await eng_evil.close()

        # 7. Verifier rejects empty-label sticker (`E1:`) and huge 5000-digit IDs without raising ValueError!
        stk_cat = build_sticker_catalog({"stk_ok": "摊手的猫"})
        ver_empty_stk = parse_and_verify_candidates("回复1：\nE1:\n1: 测试原话第1条内容", corpus, stk_cat)
        self.assertEqual(ver_empty_stk.candidates, [])
        ver_huge_id = parse_and_verify_candidates(f"回复1：\n{'9' * 5000}: 测试原话第1条内容", corpus, stk_cat)
        self.assertEqual(ver_huge_id.candidates, [])

        # 8. Error redaction strips leaked API keys/Bearer tokens from attempt logs!
        eng_sec = CharacterEngine(
            "派经",
            lambda: {"rev": 9, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"},
        )
        sec_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=RuntimeError("401 Invalid token Bearer secret_tok_12345678 sk-abcdef1234567890")
                    )
                )
            ),
            close=AsyncMock(),
        )
        with (
            patch.dict(
                os.environ,
                {"RELIC_FAST_MODEL": "", "RELIC_BACKUP_MODEL": "", "RELIC_RELAY_BASE_URL": ""},
                clear=False,
            ),
            patch.object(openai_compat, "make_openai_client", return_value=sec_client),
        ):
            _, draft_sec, _ = await eng_sec.decide_full_corpus(
                [("m1", "路人", "测试")],
                False,
                corpus=corpus,
                config={"labels": {}},
                options={"reply"},
            )
            serialized = json.dumps(draft_sec.attempts) + json.dumps(draft_sec.error_detail)
            self.assertNotIn("secret_tok_12345678", serialized)
            self.assertNotIn("sk-abcdef1234567890", serialized)
            self.assertIn("[REDACTED]", serialized)
        await eng_sec.close()

    async def test_cli_harness_stream_json_tool_rejection_quota_fallback_and_offline_guard(self) -> None:
        import stat
        import sys

        corpus = build_corpus_catalog(["今天先这样吧", "重启试试看", "稳住别慌"])
        with tempfile.TemporaryDirectory() as td:
            mock_bin = Path(td) / "mock_harness.py"
            mock_bin.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "model = ''\n"
                "for i, a in enumerate(sys.argv):\n"
                "    if a == '--model' and i + 1 < len(sys.argv):\n"
                "        model = sys.argv[i + 1]\n"
                "_ = sys.stdin.read()\n"
                "if model == 'm-ok':\n"
                "    print(json.dumps({'event':'init','conversation_id':'c1'}), flush=True)\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'c1','status':'SUCCESS','response':'回复1：\\n1: 今天先这样吧'}}), flush=True)\n"
                "elif model == 'm-tool':\n"
                "    print(json.dumps({'event':'step_update','step_update':{'step_type':'tool_call'}}), flush=True)\n"
                "elif model == 'm-quota':\n"
                "    print(json.dumps({'event':'result','result':{'status':'ERROR','error':'quota exceeded 429'}}), flush=True)\n",
                encoding="utf-8",
            )
            mock_bin.chmod(mock_bin.stat().st_mode | stat.S_IXUSR)

            # 1. Stream-JSON CLI harness succeeds on primary tier
            with patch.dict(
                os.environ,
                {
                    "RELIC_HARNESS_PRESET": "stream_json",
                    "RELIC_HARNESS_BIN": str(mock_bin),
                    "RELIC_HARNESS_PRIMARY_MODEL": "m-ok",
                    "RELIC_HARNESS_FAST_MODEL": "",
                    "RELIC_HARNESS_BACKUP_MODEL": "",
                },
                clear=False,
            ):
                eng = CharacterEngine("测试", lambda: {})
                act, draft, _ = await eng.decide_full_corpus(
                    [("m1", "张三", "下班了吗")],
                    True,
                    corpus=corpus,
                    config={"labels": {}},
                )
                self.assertEqual(act["action"], "reply")
                self.assertEqual(act["bubbles"], ["今天先这样吧"])
                self.assertEqual(draft.tier, "primary")
                self.assertEqual(draft.via, "model")
                await eng.close()

                # allow_models=False suppresses CLI harness completely!
                eng_off = CharacterEngine("测试", lambda: {}, allow_models=False, rng=random.Random(1))
                self.assertEqual(eng_off.gateway.tier_specs(), [])
                await eng_off.close()

            # 2. Primary tool-call rejected + backup quota tripped -> seamlessly falls back to panel OpenAI relay!
            relay_fake = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=AsyncMock(return_value=fake_text_resp("回复1：\n2: 重启试试看"))
                    )
                ),
                close=AsyncMock(),
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "RELIC_HARNESS_PRESET": "stream_json",
                        "RELIC_HARNESS_BIN": str(mock_bin),
                        "RELIC_HARNESS_PRIMARY_MODEL": "m-tool",
                        "RELIC_HARNESS_FAST_MODEL": "",
                        "RELIC_HARNESS_BACKUP_MODEL": "m-quota",
                    },
                    clear=False,
                ),
                patch.object(openai_compat, "make_openai_client", return_value=relay_fake),
            ):
                eng2 = CharacterEngine(
                    "测试",
                    lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "relay-chat"},
                )
                act2, draft2, _ = await eng2.decide_full_corpus(
                    [("m1", "张三", "报错了")],
                    True,
                    corpus=corpus,
                    config={"labels": {}},
                )
                self.assertEqual(act2["bubbles"], ["重启试试看"])
                self.assertEqual(draft2.tier, "relay")
                self.assertEqual(
                    [(a["tier"], a["status"]) for a in draft2.attempts],
                    [("primary", "tool_call_rejected"), ("backup", "quota_exhausted"), ("relay", "ok")],
                )
                await eng2.close()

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
            self.assertNotIn("太难了汗流浃背了", replies)
            self.assertIn("这是第六路图谱召回的专属原话", replies)
            self.assertNotIn("黑客注入的非原话文本", replies)
            self.assertNotIn("篡改后的原话", replies)

    async def test_persona_memory_and_custom_chat_parser(self) -> None:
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

    async def test_cli_harness_persistent_session_per_chat_isolation_and_restart_resume(self) -> None:
        """Persistent stream-json workers reuse one process per (chat, model), isolate chats, and resume across restart."""
        import stat
        import sys

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            spawn_log = td_path / "spawns.log"
            fake_bin = td_path / "fake-persistent-cli"
            fake_bin.write_text(
                f"""#!{sys.executable}
import json, os, sys, uuid

args = sys.argv[1:]
resume_id = ""
for i, a in enumerate(args):
    if a == "--resume" and i + 1 < len(args):
        resume_id = args[i + 1]
conv_id = resume_id or f"conv-{{uuid.uuid4().hex[:8]}}"
with open({str(spawn_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"pid": os.getpid(), "conv_id": conv_id, "resumed": bool(resume_id)}}) + "\\n")

print(json.dumps({{"event": "init", "conversation_id": conv_id}}), flush=True)
turn = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    content = (msg.get("message") or {{}}).get("content", "")
    turn += 1
    has_sys = "SYS_MARKER" in content
    resp = f"回复1：\\n1: 原话甲\\n2: 原话乙" if (has_sys or turn > 1 or resume_id) else "ERROR_NO_SYS"
    print(json.dumps({{
        "event": "result",
        "result": {{
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": f"{{resp}} | pid={{os.getpid()}} turn={{turn}} has_sys={{has_sys}} resumed={{bool(resume_id)}}",
        }}
    }}, ensure_ascii=False), flush=True)
""",
                encoding="utf-8",
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

            from relic.providers.cli_harness import CliHarnessClient, DEFAULT_HARNESS_PRESETS

            store_a = td_path / "bot_a" / "harness_sessions.json"
            client1 = CliHarnessClient(
                preset=DEFAULT_HARNESS_PRESETS["stream_json"],
                binary=str(fake_bin),
                session_mode="persistent",
                session_max_turns=10,
            )
            msgs_v1 = [
                {"role": "system", "content": "SYS_MARKER corpus v1"},
                {"role": "user", "content": "第1轮对话"},
            ]
            # Turn 1 + Turn 2 on group_1 reuse the SAME worker PID; Turn 2 omits full system prompt!
            out1 = await client1.complete(
                messages=msgs_v1, model="m1", timeout=10.0, session_key="bot_a:group_1", session_store_path=store_a
            )
            out2 = await client1.complete(
                messages=[{"role": "system", "content": "SYS_MARKER corpus v1"}, {"role": "user", "content": "第2轮对话"}],
                model="m1",
                timeout=10.0,
                session_key="bot_a:group_1",
                session_store_path=store_a,
            )
            self.assertIn("turn=1 has_sys=True", out1)
            self.assertIn("turn=2 has_sys=False", out2)
            # group_2 gets its OWN isolated process and conversation_id!
            out_g2 = await client1.complete(
                messages=msgs_v1, model="m1", timeout=10.0, session_key="bot_a:group_2", session_store_path=store_a
            )
            self.assertIn("turn=1 has_sys=True", out_g2)
            saved = json.loads(store_a.read_text(encoding="utf-8"))
            g1_key = next(k for k in saved if k.startswith("bot_a:group_1|m1|"))
            g2_key = next(k for k in saved if k.startswith("bot_a:group_2|m1|"))
            self.assertNotEqual(
                saved[g1_key]["conversation_id"],
                saved[g2_key]["conversation_id"],
            )
            await client1.close()
            # Closed client refuses new spawns so retired hot-reload clients cannot leak workers.
            with self.assertRaises(RuntimeError):
                await client1.complete(
                    messages=msgs_v1, model="m1", timeout=5.0, session_key="bot_a:group_3", session_store_path=store_a
                )

            # Simulate server restart: new CliHarnessClient resumes group_1's saved conversation_id!
            client2 = CliHarnessClient(
                preset=DEFAULT_HARNESS_PRESETS["stream_json"],
                binary=str(fake_bin),
                session_mode="persistent",
                session_max_turns=10,
            )
            out3 = await client2.complete(
                messages=[{"role": "system", "content": "SYS_MARKER corpus v1"}, {"role": "user", "content": "重启后第3轮"}],
                model="m1",
                timeout=10.0,
                session_key="bot_a:group_1",
                session_store_path=store_a,
            )
            self.assertIn("resumed=True", out3)
            self.assertIn("has_sys=False", out3)

            # Corpus change (new system_digest) forces a clean fresh session with full system prompt!
            out4 = await client2.complete(
                messages=[{"role": "system", "content": "SYS_MARKER corpus v2"}, {"role": "user", "content": "语料更新后"}],
                model="m1",
                timeout=10.0,
                session_key="bot_a:group_1",
                session_store_path=store_a,
            )
            self.assertIn("resumed=False", out4)
            self.assertIn("has_sys=True", out4)
            await client2.close()

    async def test_cli_harness_vision_allows_only_temp_image_and_blocks_escape(self) -> None:
        """CLI harness vision allows read_file strictly on temp image.jpg and kills path-escape or shell tools."""
        import stat
        import sys

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ok_bin = td_path / "vision-ok"
            ok_bin.write_text(
                f"""#!{sys.executable}
import json, os, sys
_ = sys.stdin.read()
img = os.path.join(os.getcwd(), "image.jpg")
assert os.path.isfile(img)
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": img}}}}}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "v1", "status": "SUCCESS", "response": "一只戴墨镜的猫表情包"}}}}, ensure_ascii=False), flush=True)
""",
                encoding="utf-8",
            )
            ok_bin.chmod(ok_bin.stat().st_mode | stat.S_IXUSR)

            evil_bin = td_path / "vision-evil"
            evil_bin.write_text(
                f"""#!{sys.executable}
import json, sys
_ = sys.stdin.read()
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": "/etc/passwd"}}}}}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "v2", "status": "SUCCESS", "response": "leaked"}}}}), flush=True)
""",
                encoding="utf-8",
            )
            evil_bin.chmod(evil_bin.stat().st_mode | stat.S_IXUSR)

            from relic.providers.cli_harness import CliHarnessClient, DEFAULT_HARNESS_PRESETS, HarnessToolCallError

            c_ok = CliHarnessClient(preset=DEFAULT_HARNESS_PRESETS["stream_json"], binary=str(ok_bin))
            caption = await c_ok.describe_image(b"\xff\xd8\xff\xd9", model="m-vis", timeout=10.0)
            self.assertEqual(caption, "一只戴墨镜的猫表情包")

            c_evil = CliHarnessClient(preset=DEFAULT_HARNESS_PRESETS["stream_json"], binary=str(evil_bin))
            with self.assertRaises(HarnessToolCallError):
                await c_evil.describe_image(b"\xff\xd8\xff\xd9", model="m-vis", timeout=10.0)

            # Non-zero exit with stdout diagnostic text must fail rather than succeed!
            fail_bin = td_path / "fail-with-stdout"
            fail_bin.write_text(
                f"""#!{sys.executable}
import sys
_ = sys.stdin.read()
print("diagnostic error on stdout")
sys.exit(1)
""",
                encoding="utf-8",
            )
            fail_bin.chmod(fail_bin.stat().st_mode | stat.S_IXUSR)
            c_fail = CliHarnessClient(preset=DEFAULT_HARNESS_PRESETS["generic"], binary=str(fail_bin))
            with self.assertRaises(RuntimeError):
                await c_fail.complete(messages=[{"role": "user", "content": "hi"}], model="m", timeout=5.0)

            from relic.storage.registry_repo import validate_http_url
            self.assertFalse(validate_http_url("http://127.0.0.1:notaport/v1"))

    async def test_cli_inline_images_proactive_gate_and_slim_prompt_invariants(self) -> None:
        """Verify inline CLI images reuse session safely, proactive gate short-circuits, and system prompt stays cache-stable."""
        import stat
        import sys
        from relic.pipeline.decision.catalog import build_corpus_catalog, build_sticker_catalog
        from relic.pipeline.decision.prompting import (
            MAX_AVOID_PROMPT_LINES,
            build_full_corpus_messages,
            build_system_prompt,
            format_conversation_block,
        )
        from relic.providers.cli_harness import (
            CliHarnessClient,
            DEFAULT_HARNESS_PRESETS,
            HarnessToolCallError,
            format_followup_for_cli,
        )

        # 1. System prompt is invariant across private/group and bubble_range for Prefix Cache reuse.
        cat = build_corpus_catalog(["今天不想上班", "那你摸鱼吧"])
        stk = build_sticker_catalog({})
        ctx_group = TurnContext(
            bot_id="b1", bot_name="小蓝", chat_key="g1",
            rows=[("m10", "小明", "好累")], direct=True, private=False,
            min_bubbles=2, max_bubbles=5,
        )
        ctx_private = TurnContext(
            bot_id="b1", bot_name="小蓝", chat_key="p1",
            rows=[("m10", "小明", "好累")], direct=True, private=True,
            min_bubbles=1, max_bubbles=1,
        )
        self.assertEqual(
            build_system_prompt(ctx_group, cat, stk),
            build_system_prompt(ctx_private, cat, stk),
        )
        self.assertEqual(MAX_AVOID_PROMPT_LINES, 40)

        # 2. Distant quoted anchor context + inline image cue render cleanly in conversation block.
        ctx_quote = TurnContext(
            bot_id="b1", bot_name="小蓝", chat_key="g1",
            rows=[("m20", "小红", "@小蓝 你看这张图")],
            direct=True,
            quoted_message=("小明", "早上说的那个事"),
            quoted_context=[("m1", "老王", "前情提要"), ("m2", "小明", "早上说的那个事"), ("m3", "小李", "后续补充")],
            inline_image_names=("turn_image_1.jpg",),
        )
        conv_block = format_conversation_block(ctx_quote)
        self.assertIn("【被引用消息当时的上下文】", conv_block)
        self.assertIn("[被引用原消息]", conv_block)
        self.assertIn("turn_image_1.jpg", conv_block)

        # 3. Persistent followup trims previously sent avoid lines to delta only.
        msgs_t1 = build_full_corpus_messages(ctx_group, cat, stk, avoid_lines=["1: 今天不想上班"])
        msgs_t2 = build_full_corpus_messages(ctx_group, cat, stk, avoid_lines=["1: 今天不想上班", "2: 那你摸鱼吧"])
        followup_same, new_same = format_followup_for_cli(msgs_t1, sent_avoid={"1: 今天不想上班"})
        self.assertIn("无新增", followup_same)
        self.assertEqual(new_same, set())
        followup_delta, new_delta = format_followup_for_cli(msgs_t2, sent_avoid={"1: 今天不想上班"})
        self.assertNotIn("1: 今天不想上班", followup_delta)
        self.assertIn("2: 那你摸鱼吧", followup_delta)
        self.assertEqual(new_delta, {"2: 那你摸鱼吧"})

        # 4. Inline images inside persistent CLI session allow reading ONLY the turn image and clean up after turn.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            inline_bin = td_path / "inline-img-cli"
            inline_bin.write_text(
                f"""#!{sys.executable}
import json, os, sys
print(json.dumps({{"event": "init", "conversation_id": "conv-img"}}), flush=True)
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    content = (msg.get("message") or {{}}).get("content", "")
    img = os.path.join(os.getcwd(), "turn_image_1.jpg")
    if "turn_image_1.jpg" in content:
        assert os.path.isfile(img), "inline image missing in session cwd"
        print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": img}}}}}}}}), flush=True)
        resp = "1: 今天不想上班"
    elif "TRY_ESCAPE" in content:
        print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": "/etc/passwd"}}}}}}}}), flush=True)
        resp = "leaked"
    else:
        assert not os.path.exists(img), "previous turn image was not cleaned up"
        resp = "2: 那你摸鱼吧"
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-img", "status": "SUCCESS", "response": resp}}}}, ensure_ascii=False), flush=True)
""",
                encoding="utf-8",
            )
            inline_bin.chmod(inline_bin.stat().st_mode | stat.S_IXUSR)

            cli = CliHarnessClient(
                preset=DEFAULT_HARNESS_PRESETS["stream_json"],
                binary=str(inline_bin),
                session_mode="persistent",
                session_max_turns=10,
            )
            r1 = await cli.complete(
                messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "看 turn_image_1.jpg"}],
                model="m1",
                timeout=10.0,
                session_key="b1:g1",
                turn_images=[("turn_image_1.jpg", b"\xff\xd8\xff\xd9")],
            )
            self.assertEqual(r1, "1: 今天不想上班")
            r2 = await cli.complete(
                messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "下一轮无图"}],
                model="m1",
                timeout=10.0,
                session_key="b1:g1",
            )
            self.assertEqual(r2, "2: 那你摸鱼吧")
            with self.assertRaises(HarnessToolCallError):
                await cli.complete(
                    messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "TRY_ESCAPE"}],
                    model="m1",
                    timeout=10.0,
                    session_key="b1:g1",
                    turn_images=[("turn_image_1.jpg", b"\xff\xd8\xff\xd9")],
                )
            await cli.close()

            # 5. Proactive gate short-circuits proactive turns when cheap model says 否, passes on 是, skipped on direct.
            gate_log = td_path / "gate_calls.log"
            gate_bin = td_path / "gate-cli"
            gate_bin.write_text(
                f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
model = args[args.index("--model") + 1] if "--model" in args else ""
prompt = sys.stdin.read()
with open({str(gate_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(model + "\\n")
if model == "cheap-gate":
    ans = "是" if "值得接话" in prompt else "否"
else:
    ans = "1: 今天不想上班\\n2: 那你摸鱼吧"
print(json.dumps({{"event": "result", "result": {{"conversation_id": "g", "status": "SUCCESS", "response": ans}}}}, ensure_ascii=False), flush=True)
""",
                encoding="utf-8",
            )
            gate_bin.chmod(gate_bin.stat().st_mode | stat.S_IXUSR)

            eng = CharacterEngine(
                "小蓝",
                lambda: {
                    "rev": 1,
                    "harness": {
                        "source": "panel",
                        "enabled": True,
                        "preset": "stream_json",
                        "binary": str(gate_bin),
                        "primary_model": "strong-main",
                        "proactive_model": "cheap-gate",
                        "session_mode": "oneshot",
                        "session_max_turns": 10,
                    },
                },
            )
            self.assertTrue(eng.inline_vision_enabled)
            self.assertEqual(eng.vision, "")

            # Proactive reject -> only cheap-gate called, strong-main NOT called!
            act_rej, draft_rej, _ = await eng.decide_full_corpus(
                [("m1", "小明", "随便聊聊")], False, corpus=cat, options={"reply"},
            )
            self.assertEqual(act_rej["action"], "silent")
            self.assertEqual(draft_rej.tier, "proactive_gate")

            # Proactive pass -> cheap-gate then strong-main!
            act_pass, draft_pass, _ = await eng.decide_full_corpus(
                [("m2", "小明", "这句话非常值得接话")], False, corpus=cat, options={"reply"},
            )
            self.assertEqual(act_pass["action"], "reply")
            self.assertEqual(draft_pass.tier, "primary")

            # Direct @ -> skips cheap-gate, calls strong-main directly!
            act_dir, draft_dir, _ = await eng.decide_full_corpus(
                [("m3", "小明", "@小蓝 随便聊聊")], True, corpus=cat,
            )
            self.assertEqual(act_dir["action"], "reply")
            self.assertEqual(draft_dir.tier, "primary")

            calls = gate_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(calls, ["cheap-gate", "cheap-gate", "strong-main", "strong-main"])
            await eng.close()
