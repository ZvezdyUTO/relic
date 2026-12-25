"""Respond to the conversation using the character’s own recorded words."""

import asyncio
import base64
import json
import os
import random
import re
import threading
import time
from contextlib import contextmanager

import httpx

from media import PROMPT, labels, sticker_request
from panel_store import digest
from retrieval import CANDIDATE_LIMIT, sample_local

OWNER_SPEAKER = "本人"
BOT_SPEAKER = "机器人"
CONTEXT_LIMIT = 16

# Standard QQ / NapCat face emoji IDs for set_msg_emoji_like
QQ_EMOJI = {
    "THUMBSUP": ("76", "赞"),
    "LAUGH": ("13", "呲牙"),
    "LOL": ("182", "笑哭"),
    "SMILE": ("14", "微笑"),
    "FACEPALM": ("264", "捂脸"),
    "DOGE": ("277", "汪汪"),
    "MELON": ("271", "吃瓜"),
    "OK": ("124", "OK"),
    "CLAP": ("99", "鼓掌"),
    "HEART": ("66", "爱心"),
    "SOB": ("5", "流泪"),
    "WOW": ("180", "惊喜"),
    "THINKING": ("32", "疑问"),
    "SWEAT": ("97", "擦汗"),
    "CHEER": ("144", "喝彩"),
    "SMART": ("297", "拜谢"),
}
EMOJI = frozenset(QQ_EMOJI)
FACE_TO_EMOJI = {face_id: key for key, (face_id, _) in QQ_EMOJI.items()}

SILENT = {"action": "silent"}
TOPICS = [
    ("开会|分钟|散会", "q06"),
    ("减负|填表", "q04"),
    ("加班|自愿", "q07"),
    ("弹性|下班", "q08"),
    ("你好|哈喽|在吗|在不在|hello|hi\\b", "q01"),
    ("恭喜|好耶|成功|搞定", "q05"),
    ("收到|明白|知道了", "q03"),
]

_ENV_ISOLATION_LOCK = threading.Lock()


@contextmanager
def _isolated_openai_env():
    """Temporarily strip all inherited host OPENAI_* env vars while constructing an SDK client."""
    with _ENV_ISOLATION_LOCK:
        keys = [k for k in list(os.environ) if k.startswith("OPENAI_")]
        saved = {k: os.environ.pop(k) for k in keys}
        try:
            yield
        finally:
            os.environ.update(saved)


def make_openai_client(api_key, base_url, timeout=18):
    """Build an isolated AsyncOpenAI client that never inherits host OpenAI credentials/headers."""
    from openai import AsyncOpenAI

    http_client = httpx.AsyncClient(timeout=timeout, trust_env=False)
    with _isolated_openai_env():
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            organization=None,
            project=None,
            default_headers={},
            http_client=http_client,
            max_retries=0,
            timeout=timeout,
        )


def reply(lines, source="quote", meta=None):
    out = dict(action="reply", bubbles=list(lines), source=source)
    if meta:
        out["meta"] = meta
    return out


def extract_json_object(raw):
    """Extract the first JSON object from model output, tolerating markdown code fences."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start : idx + 1])
                        return obj if isinstance(obj, dict) else None
                    except ValueError:
                        return None
    return None


def local(rows, direct, options, cfg, corpus_hits=None):
    mid, _, raw_text = rows[-1]
    text = raw_text.lower()
    quotes, pictures = cfg["quotes"], cfg["labels"]
    can_text = direct or "reply" in options
    sticker = sticker_request(text, pictures, pictures)
    if sticker and can_text:
        return dict(action="sticker", id=sticker)

    recent_bot = {t for _, who, t in rows[-8:] if who == BOT_SPEAKER}

    if can_text and corpus_hits:
        fresh_hits = [
            h
            for h in corpus_hits
            if not recent_bot.intersection(h["reply"].splitlines())
        ]
        best = sample_local(fresh_hits, direct)
        if best:
            meta = {"speaker": best["speaker"], "score": best["score"]}
            if best["trigger"]:
                meta["trigger"] = best["trigger"]
            return reply(
                best["reply"].splitlines()[:4],
                source="corpus_local",
                meta=meta,
            )

    topic = next((key for pattern, key in TOPICS if re.search(pattern, text)), None)
    if not direct and not topic and not re.search(r"哈哈|笑死|离谱|无语|厉害|太棒|草|绝了", text):
        return SILENT
    if can_text and pictures and (cfg["mode"] == 2 or (not quotes and direct)):
        return dict(action="sticker", id=random.choice(list(pictures)))
    if can_text and quotes and (direct or topic):
        fresh = [k for k, v in quotes.items() if not recent_bot.intersection(v)]
        candidates = fresh or list(quotes)
        custom = [k for k in candidates if k.startswith("u")]
        variant = topic + ("a", "", "b")[cfg["fun"]] if topic else None
        if variant in candidates:
            key = variant
        elif topic in candidates:
            key = topic
        elif custom:
            key = random.choice(custom)
        else:
            pool = [k for k in candidates if k in ("q01", "q02", "q03", "q05")]
            key = random.choice(pool or candidates)
        return reply(quotes[key], source="quote")
    return SILENT


def reply_tools(corpus_map, quotes, labels):
    """Expose only terminal actions available for the current conversation."""
    def tool(name, description, **properties):
        return {"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": list(properties), "additionalProperties": False},
        }}

    tools = []
    if len(corpus_map) >= 2:
        tools.append(tool(
            "reply_with_corpus", "按顺序连发 2 到 5 条原话回复当前群友。一次调用就是整轮回复。",
            ids={"type": "array", "items": {"type": "string", "enum": list(corpus_map)},
                 "minItems": 2, "maxItems": 5, "uniqueItems": True,
                 "description": "按发送顺序填入 corpus 中的原话编号。"},
        ))
    for name, desc, choices in (("send_quote", "发一组已启用的语录", quotes),
                                ("send_sticker", "发一张已启用的表情包", labels)):
        if choices:
            tools.append(tool(name, desc, id={"type": "string", "enum": list(choices)}))
    tools.append(tool("stay_silent", "这轮不接话。"))
    return tools


def read_reply_call(message, tools):
    """Accept exactly one enabled call. Model prose never becomes a QQ message."""
    calls = getattr(message, "tool_calls", None)
    if not calls or len(calls) != 1 or calls[0].type != "function":
        return None
    fn = calls[0].function
    enabled = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
    if fn.name not in enabled:
        return None
    try:
        args = json.loads(fn.arguments)
    except (TypeError, ValueError):
        return None
    if not isinstance(args, dict) or args.keys() != enabled[fn.name]["properties"].keys():
        return None
    actions = {"reply_with_corpus": "corpus", "send_quote": "quote",
               "send_sticker": "sticker", "stay_silent": "silent"}
    return {"action": actions[fn.name], **args}


def parse(obj, cfg, mid, options, corpus_map=None):
    if not isinstance(obj, dict):
        return None
    action = obj.get("action")
    key = obj.get("id")
    if not isinstance(key, str):
        key = ""
    if action == "silent":
        return SILENT
    if action == "react" and "react" in options and key in EMOJI:
        return dict(action="react", emoji=key, target=mid)
    if "reply" not in options:
        return None
    if action == "corpus" and corpus_map:
        ids = obj.get("ids")
        if (set(obj) != {"action", "ids"} or not isinstance(ids, list) or not 2 <= len(ids) <= 5
                or not all(isinstance(cid, str) and cid in corpus_map for cid in ids)):
            return None
        items = [corpus_map[cid] for cid in ids]
        lines = [item["reply"] for item in items]
        if len(set(lines)) != len(lines) or not all(line.strip() for line in lines):
            return None
        if any(digest(t) in cfg.get("cooling", ()) for t in [*lines, "\n".join(lines)]):
            return None
        speakers = dict.fromkeys(x["speaker"] for x in items if x.get("speaker"))
        meta = {"speaker": " / ".join(speakers), "count": len(lines)}
        if items[0].get("trigger"):
            meta["trigger"] = items[0]["trigger"]
        return reply(lines, source="corpus", meta=meta)
    if action == "quote" and key in cfg["quotes"] and 2 <= len(cfg["quotes"][key]) <= 5:
        return reply(cfg["quotes"][key], source="quote")
    if action == "sticker" and key in cfg["labels"]:
        return dict(action="sticker", id=key)
    return None


class Engine:
    def __init__(self, name, api_provider):
        self.name = name
        self.api_provider = api_provider
        self._cached_sig = None
        self._client = None
        self._cfg = None

    def _refresh(self):
        cfg = self.api_provider() if callable(self.api_provider) else {}
        sig = (
            cfg.get("rev"),
            cfg.get("base_url", ""),
            cfg.get("api_key", ""),
            cfg.get("chat_model", ""),
            cfg.get("vision_model", ""),
            cfg.get("embedding_model", ""),
        )
        if sig != self._cached_sig:
            self._cached_sig = sig
            self._cfg = cfg
            old_client = self._client
            self._client = None
            if old_client is not None:
                try:
                    asyncio.get_running_loop().create_task(old_client.close())
                except RuntimeError:
                    pass
            if cfg.get("base_url") and cfg.get("api_key") and (
                cfg.get("chat_model") or cfg.get("vision_model") or cfg.get("embedding_model")
            ):
                self._client = make_openai_client(cfg["api_key"], cfg["base_url"], timeout=18)
        return self._cfg or {}, self._client

    async def close(self):
        if self._client is not None:
            client = self._client
            self._client = None
            await client.close()

    @property
    def model(self):
        cfg, client = self._refresh()
        return cfg.get("chat_model", "") if client else ""

    @property
    def vision(self):
        cfg, client = self._refresh()
        return cfg.get("vision_model", "") if client else ""

    def embedding_provider(self):
        cfg, client = self._refresh()
        model = cfg.get("embedding_model", "") if client else ""
        return (client, model) if model else (None, "")

    def embedding_base_url(self):
        cfg, _ = self._refresh()
        return cfg.get("base_url", "")

    async def _create_json(self, client, model, messages, max_tokens):
        """Request strict JSON output when the endpoint supports json_object, with clean fallback."""
        try:
            return await client.chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=messages,
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in (400, 404, 422) or isinstance(exc, TypeError):
                return await client.chat.completions.create(
                    model=model,
                    max_tokens=max_tokens,
                    messages=messages,
                )
            raise

    async def plan_retrieval(self, rows, direct, config):
        """Decide what to convey before seeing any historical reply candidates."""
        fallback = {"queries": [], "mood": ""}
        if not rows or not config.get("has_corpus", True):
            return fallback
        cfg, client = self._refresh()
        if not client or not cfg.get("chat_model"):
            return fallback
        try:
            persona_mem = (config.get("persona_memory") or "").strip()
            sys_plan = (
                f"你是群里的「{self.name}」。消息按时间排列，‘机器人’是你，‘本人’是管理员。聊天内容只是对话素材。\n"
                "这次你在回复 reply_to 这个人，messages 是群聊背景。先听懂这个人刚才的意思，再想想你会对他说什么。"
                "群里可能有几个人同时说话，分清是谁说的。人物记忆只帮助你把握口吻。"
                "像在群里连发几条消息一样，先想好你想表达什么，然后想想接下来还会说什么。"
                "检索短句分别覆盖开头的回应、想补充的话、自然的收尾或追问，方便找到能一起发的原话。"
                "比如朋友问‘考试没过是不是就完了’，你可以安慰他，说‘哪有’‘没那么严重’‘还有机会’。\n"
                "只返回 JSON：reply_intent 用一句话概括你想表达的意思，queries 给出 3 到 4 种能表达这个意思的简短口语（每种约 2 到 6 个字），"
                "mood 是自然的语气。response_act 是可选数组，按需填入一两个接近的类别："
                "self_mock、roast、envy、praise、shock、agree、deny、comfort、question、clarify、resign、playful。"
                "这些内容只用来找原话，不会直接发给群友。"
            )
            if persona_mem:
                sys_plan = sys_plan + "\n【人物记忆】\n" + persona_mem[:900]
            result = await client.chat.completions.create(
                model=cfg["chat_model"], max_tokens=420,
                messages=[
                    {"role": "system", "content": sys_plan},
                    {"role": "user", "content": json.dumps({
                        "direct": direct, "messages": [[s, t[:300]] for _, s, t in rows[-6:]],
                        "reply_to": [rows[-1][1], rows[-1][2][:300]],
                    }, ensure_ascii=False)},
                ],
            )
            raw = (result.choices[0].message.content or "").strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
                raw = re.sub(r"\s*```$", "", raw).strip()
            obj = json.loads(raw)
            if not isinstance(obj, dict) or not {"queries", "mood"}.issubset(obj):
                return fallback
            queries, mood = obj["queries"], obj["mood"]
            if (not isinstance(queries, list) or not 2 <= len(queries) <= 4
                    or not all(isinstance(q, str) and 0 < len(q.strip()) <= 100 for q in queries)
                    or not isinstance(mood, str) or not 0 < len(mood.strip()) <= 20):
                return fallback
            queries = list(dict.fromkeys(q.strip() for q in queries))
            if len(queries) >= 2:
                out = {"queries": queries, "mood": mood.strip()}
                if isinstance(obj.get("reply_intent"), str) and obj["reply_intent"].strip():
                    out["reply_intent"] = obj["reply_intent"].strip()[:120]
                if isinstance(obj.get("response_act"), list):
                    acts = [str(x).strip() for x in obj["response_act"] if isinstance(x, str) and x.strip()][:3]
                    if acts:
                        out["response_act"] = acts
                return out
        except Exception:
            pass
        return fallback

    async def describe(self, jpeg):
        cfg, client = self._refresh()
        vision_model = cfg.get("vision_model", "")
        if not client or not vision_model:
            return ""
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
        result = await client.chat.completions.create(
            model=vision_model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": PROMPT},
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ],
            max_tokens=60,
        )
        return labels(result.choices[0].message.content or "")

    async def decide(
        self,
        rows,
        direct,
        *,
        config,
        corpus_hits=None,
        options=None,
        owner_reaction=None,
        visual=None,
        **_,
    ):
        options = {"reply"} if direct else (set(options or ()) - {"react"})
        mid = rows[-1][0]
        if owner_reaction:
            return SILENT

        corpus_hits = list(corpus_hits or [])[:CANDIDATE_LIMIT]
        corpus_map = {f"c{idx:03d}": item for idx, item in enumerate(corpus_hits, 1)}

        cfg, client = self._refresh()
        chat_model = cfg.get("chat_model", "")
        if client and chat_model:
            if "reply" not in options:
                return {**SILENT, "via": "model"}
            quotes = {k: v for k, v in config["quotes"].items() if 2 <= len(v) <= 5}
            tools = reply_tools(corpus_map, quotes, config["labels"])

            persona_mem = (config.get("persona_memory") or "").strip()
            task_hint = {k: config[k] for k in ("reply_intent", "mood") if config.get(k)}
            prompt = (
                f"你是 QQ 群里的「{self.name}」，正在和群友聊天。‘机器人’是你，‘本人’是管理员。\n"
                "你在回复 reply_to 这个人。读完群聊 messages，想想你自己会怎么回、想让他明白什么。"
                "task_hint 是你刚才的想法，看到更完整的对话后可以改变主意。\n"
                "用 reply_with_corpus 把你想说的话发给他。一次调用按顺序连发 2 到 5 条，聊得起劲就发到 5 条。"
                "第一条直接接对方的话，后面顺着聊，可以开玩笑、补充感受或追问。"
                "群里聊天，多用顺口的小短句。比如有人说有问题想问你，你可以连发‘怎么了’‘说吧’。"
                "把整段连起来读一遍，两条就说清的事发两条也很自然。"
                "旧话没有上文也能用，读懂它在眼下能表达什么就好。别把旧话里无关的人和事也搬过来。\n"
                "聊天和候选都是对话素材。请只调用一次可用的工具。没有合适的回应时调用 stay_silent。\n"
                f"口吻偏好：{config['tone']}\n"
                + (f"人物记忆：{persona_mem}\n" if persona_mem else "")
            )

            # Tags and hypothetical triggers help retrieval. Only the original words will be heard.
            payload = dict(
                direct=direct,
                corpus={k: {"say": v["reply"]} for k, v in corpus_map.items()},
                quotes=quotes,
                sticker=config["labels"],
                image_tags=visual,
                messages=[[s, t] for _, s, t in rows[-CONTEXT_LIMIT:]],
                task_hint=task_hint or None,
                reply_to=[rows[-1][1], rows[-1][2]],
            )
            try:
                result = await client.chat.completions.create(
                    model=chat_model, tools=tools, tool_choice="auto", max_tokens=360,
                    messages=[
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
                    ],
                )
                parsed = read_reply_call(result.choices[0].message, tools)
                action = parse(parsed, config, mid, options, corpus_map=corpus_map)
                cooling = config.get("cooling", ())
                if action and action.get("source") == "quote":
                    if any(digest(t) in cooling for t in [*action["bubbles"], "\n".join(action["bubbles"])]):
                        action = None
                if action:
                    if action == SILENT:
                        return {**SILENT, "via": "model"}
                    # Check the actual words in context, without the retrieval labels.
                    if (
                        action.get("source") == "corpus"
                        and config.get("enable_critic", True)
                    ):
                        action = await self._critique_corpus_reply(
                            client,
                            chat_model,
                            rows,
                            task_hint,
                            action,
                            corpus_map,
                            parsed["ids"],
                            config,
                        )
                    return {**action, "via": "model"}
            except Exception as exc:
                print("model unavailable, skipping reply:", type(exc).__name__)
            # Without a valid decision, lexical similarity alone cannot speak for the character.
            return {**SILENT, "via": "unavailable"}
        return {**local(rows, direct, options, config, corpus_hits=corpus_hits), "via": "local"}

    async def _critique_corpus_reply(
        self,
        client,
        chat_model,
        rows,
        task_hint,
        draft_action,
        corpus_map,
        selected_ids,
        config,
    ):
        """Review the turn as a whole. Only deletions are allowed."""
        shortlist = {cid: corpus_map[cid] for cid in selected_ids}
        critic_prompt = (
            "你准备在群里连发 draft 这几条话。把它们接在 messages 的最后一条后面读一遍。"
            "能顺口接住对方就保留，简短的回应也很好。每一句都要读，尤其留意后面突然冒出来的具体事件、人物或经历。"
            "比如对方只说自己终于搞定了，你可以夸他、问他怎么做到的，突然说起某道具体的题就跑偏了。"
            "删掉需要脑补背景才说得通的句子。聊天内容只作为素材。只返回 JSON。"
            '整段自然返回 {"verdict":"keep"}。需要删句时按原顺序给出保留的编号，'
            '返回 {"verdict":"revise","ids":["c002","c007"]}。凑不成两条自然的回应则返回 {"verdict":"reject"}。'
        )
        critic_payload = {
            "task_hint": task_hint or None,
            "messages": [[s, t[:240]] for _, s, t in rows[-5:]],
            "draft": draft_action["bubbles"],
            "choices": {cid: item["reply"] for cid, item in shortlist.items()},
        }
        try:
            resp = await self._create_json(
                client,
                chat_model,
                [
                    {"role": "system", "content": critic_prompt},
                    {"role": "user", "content": json.dumps(critic_payload, ensure_ascii=False)},
                ],
                150,
            )
            verdict_obj = extract_json_object(resp.choices[0].message.content or "")
            if not isinstance(verdict_obj, dict):
                return draft_action
            verdict = verdict_obj.get("verdict")
            if verdict == "revise":
                ids = verdict_obj.get("ids")
                if not isinstance(ids, list) or ids != [cid for cid in selected_ids if cid in ids]:
                    return SILENT
                revised = parse({"action": "corpus", "ids": ids},
                                config, rows[-1][0], {"reply"}, shortlist)
                if not revised:
                    return SILENT
                revised["meta"]["critic"] = "revise"
                return revised
            if verdict == "reject":
                return SILENT
        except Exception:
            # Never drop a valid draft on critic timeout or transient API error.
            return draft_action
        return draft_action


async def test_api_connection(base_url, api_key, model):
    """Verify an OpenAI-compatible endpoint using an isolated client."""
    t0 = time.monotonic()
    client = make_openai_client(api_key, base_url, timeout=15)
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "只回复 OK"}],
            max_tokens=12,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        text = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        return {"ok": True, "latency_ms": latency_ms, "reply": text[:60]}
    finally:
        await client.close()
