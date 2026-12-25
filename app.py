"""Local QQ Bot Tuner console: NapCat/OneBot v11 worker manager, API config, and chat-log importer."""

import argparse
import asyncio
import base64
import fcntl
import os
import re
import signal
import subprocess
import sys
import threading
import time
import webbrowser
import engine
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request, send_file
from waitress import create_server

from bot import Store, search_corpus_for_rows
from engine import OWNER_SPEAKER, Engine, test_api_connection
from importer import (
    extract_pairs,
    extract_quote_candidates,
    extract_solo_entries,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
    parse_chat_log,
)
from media import poster, save_sticker_bytes
from napcat_webui import NapCatWebUIClient
from panel_store import Panel
from registry import ROOT, Registry, digest, url_origin
from retrieval import build_persona_memory, enrich_corpus, vector_model_key

MAX_API_JSON_BYTES = 524_288
MAX_IMPORT_TEXT_BYTES = 10 * 1024 * 1024
MAX_IMPORT_BYTES = 24 * 1024 * 1024
WEB_IMPORT_MAX_PAIRS = 20_000

WORKER_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "TUNER_BASE_URL",
    "TUNER_API_KEY",
    "TUNER_MODEL",
    "TUNER_VISION_MODEL",
    "TUNER_EMBEDDING_MODEL",
    "TUNER_MEDIA_HOSTS",
)


def _worker_env():
    """Build an explicit allowlisted environment for worker subprocesses (no inherited host secrets)."""
    return {k: os.environ[k] for k in WORKER_ENV_ALLOWLIST if k in os.environ}


def _run_coro(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class Workers:
    def __init__(self, registry):
        self.registry = registry
        self.jobs = {}
        self.lock = threading.RLock()
        self.closing = False

    def _stop(self, bot_id):
        job = self.jobs.pop(bot_id, None)
        if job:
            if job.stdin:
                try:
                    job.stdin.close()
                except Exception:
                    pass
            if job.poll() is None:
                job.terminate()
                try:
                    job.wait(5)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.wait()

    def switch(self, bot_id, enabled):
        with self.lock:
            if self.closing:
                return
            self._stop(bot_id)
            with self.registry.db() as db:
                db.execute(
                    "UPDATE bots SET active=?, status=?, code=NULL WHERE bot_id=?",
                    (int(bool(enabled)), "连接中" if enabled else "已暂停", bot_id),
                )
            if enabled:
                job = subprocess.Popen(
                    [sys.executable, "-u", str(ROOT / "worker.py"), str(self.registry.folder), bot_id],
                    stdin=subprocess.PIPE,
                    env=_worker_env(),
                )
                self.jobs[bot_id] = job
                threading.Thread(target=self._watch, args=(bot_id, job), daemon=True).start()

    def remove(self, bot_id):
        with self.lock:
            self._stop(bot_id)

    def _watch(self, bot_id, job):
        job.wait()
        with self.lock:
            if self.jobs.get(bot_id) is job:
                self.registry.status(bot_id, "已断开，请重连")

    def stop(self):
        with self.lock:
            self.closing = True
            for bot_id in list(self.jobs):
                self._stop(bot_id)


class EnrichmentJob:
    """One manual batch or one automatic card, using a fixed API configuration."""

    def __init__(self, auto_id=None):
        self.auto_id = auto_id
        self.stop = threading.Event()
        self.done = threading.Event()
        self.last_error = ""
        self.task = None

    def cancel(self):
        self.stop.set()
        task = self.task
        if task is not None:
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # Loop already closed.

    def run(self, store, cfg, options):
        async def process():
            self.task = asyncio.current_task()
            if self.stop.is_set():
                return
            client = engine.make_openai_client(cfg["api_key"], cfg["base_url"])
            try:
                await enrich_corpus(store, client, cfg, stop=self.stop, auto_id=self.auto_id, **options)
            finally:
                self.task = None
                await client.close()
        try:
            asyncio.run(process())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            # SDK response bodies can contain private corpus text or request credentials.
            self.last_error = type(exc).__name__
            if self.auto_id is not None:
                store.defer_card(self.auto_id)
        finally:
            if self.auto_id is not None:
                print("auto card", self.auto_id, self.last_error or ("cancelled" if self.stop.is_set() else "done"))
            self.done.set()


def create_app(reg, workers, origin, api_tester=test_api_connection, napcat_client=None):
    web = Flask(__name__, static_folder=None)
    web.config["MAX_CONTENT_LENGTH"] = MAX_IMPORT_BYTES
    secure = origin.startswith("https://")
    cookie = "qqtuner_" + digest(origin)[:12]
    enrichment_jobs = {}
    enrichment_lock = threading.Lock()
    napcat = napcat_client or NapCatWebUIClient()

    def auto_card_tick():
        # Share the manual job slot. Never run model requests on the QQ receive loop.
        for bot_id, after in reg.auto_card_bots():
            try:
                store = reg.panel(bot_id)
                cid = store.next_auto_card(after)
                if cid is None:
                    continue
                with enrichment_lock:
                    entry = reg.get(bot_id)
                    if not entry or not entry["active"] or entry["auto_cards_after"] != after:
                        continue
                    job = enrichment_jobs.get(bot_id)
                    if job and not job.done.is_set():
                        continue
                    cfg = reg.get_api_config()
                    if not (cfg["api_key"] and cfg["base_url"] and cfg["chat_model"]):
                        continue
                    job = enrichment_jobs[bot_id] = EnrichmentJob(auto_id=cid)
                    opts = dict(do_cards=True, do_vectors=False)
                    threading.Thread(target=job.run, args=(store, cfg, opts), daemon=True).start()
            except Exception as exc:
                print("auto card scan failed", type(exc).__name__)

    def run_auto_cards(stop):
        while not stop.is_set():
            try:
                auto_card_tick()
            except Exception as exc:
                print("auto card scheduler failed", type(exc).__name__)
            stop.wait(10)

    web.extensions["auto_card_tick"] = auto_card_tick
    web.extensions["run_auto_cards"] = run_auto_cards

    @web.before_request
    def gate():
        if request.host != urlsplit(origin).netloc:
            abort(403)
        is_large_endpoint = request.endpoint in ("import_preview", "import_apply", "upload_sticker")
        if (
            request.method == "POST"
            and not is_large_endpoint
            and (request.content_length or 0) > MAX_API_JSON_BYTES
        ):
            abort(413)
        if request.method == "POST":
            if request.headers.get("Origin") != origin or request.headers.get("X-Tuner") != "1":
                abort(403)
            if not request.is_json or not isinstance(request.get_json(silent=True), dict):
                abort(403)
        if request.endpoint not in ("index", "script", "login") and not reg.authorized(
            request.cookies.get(cookie, "")
        ):
            abort(401)

    @web.after_request
    def protect(r):
        r.headers["Cache-Control"] = "no-store"
        r.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'"
        )
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "no-referrer"
        return r

    @web.get("/")
    def index():
        return send_file(ROOT / "panel.html")

    @web.get("/ui.js")
    def script():
        return send_file(ROOT / "panel.js", mimetype="text/javascript")

    @web.post("/login")
    def login():
        key = request.json.get("key")
        token = reg.exchange(key) if isinstance(key, str) else None
        if not token:
            abort(401)
        r = jsonify(ok=True)
        r.set_cookie(
            cookie, token, secure=secure, httponly=True, samesite="Strict", max_age=30 * 86400
        )
        return r

    @web.post("/logout")
    def logout():
        sid = request.cookies.get(cookie, "")
        if sid:
            with reg.db() as db:
                db.execute("DELETE FROM sessions WHERE token=?", (digest(sid),))
        r = jsonify(ok=True)
        r.delete_cookie(cookie, secure=secure, httponly=True, samesite="Strict")
        return r

    @web.get("/bots")
    def bots():
        api_pub = reg.api_config_public()
        return jsonify(
            bots=reg.cards(),
            model=api_pub["ready"],
            vision=api_pub["vision_ready"],
            api=api_pub,
        )

    @web.get("/api-config")
    def get_api_config():
        return jsonify(reg.api_config_public())

    @web.post("/api-config")
    def save_api_config():
        body = request.json
        try:
            pub = reg.save_api_config(
                body.get("base_url", ""),
                body.get("api_key"),
                body.get("chat_model", ""),
                body.get("vision_model", ""),
                embedding_model=body.get("embedding_model"),
                clear_key=bool(body.get("clear_key")),
            )
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(api=pub)

    @web.post("/api-config/test")
    def test_api_config():
        body = request.json
        current = reg.get_api_config()
        provided_key = (body.get("api_key") or "").strip()
        provided_base = str(body.get("base_url") or "").strip()
        model = (body.get("chat_model") or current["chat_model"]).strip()
        if provided_key:
            if not provided_base:
                return jsonify(error="测试新 API Key 时必须明确填写 API Base URL"), 400
            base_url = provided_base
            api_key = provided_key
        else:
            base_url = provided_base if "base_url" in body else current["base_url"]
            if current["api_key"] and base_url and (
                not current["base_url"] or url_origin(base_url) != url_origin(current["base_url"])
            ):
                return jsonify(error="更换或首次指定 API 域名/端口时不能复用旧 Key，请先填写新的 API Key"), 400
            api_key = current["api_key"]
        if not (base_url and api_key and model):
            return jsonify(error="请先填写 Base URL、API Key 和对话模型名称"), 400
        if not re.match(r"^https?://", base_url, re.IGNORECASE):
            return jsonify(error="Base URL 需以 http:// 或 https:// 开头"), 400
        try:
            res = _run_coro(api_tester(base_url, api_key, model))
            return jsonify(res)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__
            return jsonify(error=f"接口测试失败：{detail}"), 502

    @web.post("/connect")
    def connect():
        body = request.json
        bot_id = (body.get("bot_id") or "").strip()
        name = (body.get("name") or "").strip()
        mode = (body.get("mode") or "ws_client").strip()
        ws_url = (body.get("ws_url") or "").strip()
        http_url = (body.get("http_url") or "").strip()
        access_token = body.get("access_token") or ""
        webui_url = (body.get("webui_url") or "").strip()
        webui_token = body.get("webui_token") or ""
        self_id = (body.get("self_id") or "").strip()
        owner = (body.get("owner") or "").strip() or None
        if not isinstance(access_token, str) or len(access_token) > 256:
            return jsonify(error="Access Token 长度超出限制"), 400
        if not isinstance(webui_token, str) or len(webui_token) > 256:
            return jsonify(error="WebUI Token 长度超出限制"), 400
        if not bot_id:
            if self_id and re.fullmatch(r"[1-9][0-9]{4,14}", self_id):
                bot_id = "qq_" + self_id
            else:
                return jsonify(error="请填写机器人 ID 或机器人 QQ 号"), 400
        try:
            bot_id = reg.register(
                bot_id,
                name or bot_id,
                mode,
                ws_url,
                http_url=http_url,
                access_token=access_token,
                webui_url=webui_url,
                webui_token=webui_token,
                self_id=self_id,
                owner=owner,
            )
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        workers.switch(bot_id, True)
        return jsonify(bot_id=bot_id)

    @web.post("/b/<bot_id>/switch")
    def switch(bot_id):
        enabled = request.json.get("enabled")
        if not reg.get(bot_id) or type(enabled) is not bool:
            abort(400)
        with enrichment_lock:
            workers.switch(bot_id, enabled)
            job = enrichment_jobs.get(bot_id)
            if not enabled and job and job.auto_id is not None:
                job.cancel()
        return jsonify(ok=True)

    @web.post("/b/<bot_id>/delete")
    def delete_bot(bot_id):
        with enrichment_lock:
            if not reg.get(bot_id):
                abort(404)
            workers.remove(bot_id)
            if job := enrichment_jobs.get(bot_id):
                job.cancel()
            reg.delete_bot(bot_id)
        return jsonify(ok=True)

    @web.post("/b/<bot_id>/pair")
    def pair(bot_id):
        try:
            return jsonify(code=reg.issue(bot_id))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @web.get("/b/<bot_id>/napcat/status")
    def napcat_status(bot_id):
        if bot_id == "demo":
            return jsonify(configured=False, has_webui=False, state="unconfigured", online=False)
        entry = reg.get(bot_id)
        if not entry:
            abort(404)
        res = _run_coro(
            napcat.probe_status(
                webui_url=entry["webui_url"],
                webui_token=entry["webui_token"],
                http_url=entry["http_url"],
                access_token=entry["access_token"],
                cached_self_id=entry["self_id"],
            )
        )
        return jsonify(res)

    @web.post("/b/<bot_id>/napcat/refresh-qr")
    def napcat_refresh_qr(bot_id):
        entry = reg.get(bot_id)
        if not entry:
            abort(404)
        try:
            res = _run_coro(
                napcat.refresh_qrcode(
                    webui_url=entry["webui_url"],
                    webui_token=entry["webui_token"],
                    http_url=entry["http_url"],
                    access_token=entry["access_token"],
                    cached_self_id=entry["self_id"],
                )
            )
            return jsonify(res)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @web.post("/b/<bot_id>/napcat/quick-login")
    def napcat_quick_login(bot_id):
        entry = reg.get(bot_id)
        if not entry:
            abort(404)
        try:
            res = _run_coro(
                napcat.quick_login(
                    webui_url=entry["webui_url"],
                    webui_token=entry["webui_token"],
                    uin=request.json.get("uin", ""),
                )
            )
            return jsonify(res)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            return jsonify(error=f"快速登录失败：{type(exc).__name__}"), 502

    @web.post("/b/<bot_id>/napcat/config")
    def napcat_config(bot_id):
        body = request.json
        try:
            res = reg.update_webui(
                bot_id,
                body.get("webui_url", ""),
                body.get("webui_token"),
                clear_token=bool(body.get("clear_token")),
            )
            return jsonify(ok=True, **res)
        except KeyError:
            abort(404)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    def panel(bot_id):
        try:
            return reg.panel(bot_id)
        except KeyError:
            abort(404)

    @web.get("/b/<bot_id>/state")
    def state(bot_id):
        store = panel(bot_id)
        recent = store.recent()
        rev, data = store.state()
        with store.db() as db:
            groups = dict(db.execute("SELECT chat, name FROM rooms ORDER BY name"))
            assets = [
                dict(id=k, time=ts)
                for k, ts in db.execute("SELECT id, ts FROM assets ORDER BY ts DESC")
            ]
        return jsonify(
            rev=rev,
            state=data,
            groups=groups,
            recent=recent,
            assets=assets,
            corpus=store.list_batches(),
            persona_memory=store.get_persona_memory(),
        )

    @web.get("/b/<bot_id>/persona-memory")
    def get_persona_memory(bot_id):
        return jsonify(panel(bot_id).get_persona_memory())

    @web.post("/b/<bot_id>/persona-memory/build")
    def build_persona_memory_api(bot_id):
        body = request.json
        if bot_id == "demo" and body.get("allow_external_for_demo") is not True:
            return jsonify(error="离线示例需要明确同意将抽样语料发送到模型接口"), 403
        store = panel(bot_id)
        cfg = reg.get_api_config()
        if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
            return jsonify(error="请先配置 API 地址、密钥和对话模型"), 400
        sample_limit = min(max(int(body.get("sample_limit") or 480), 40), 800)

        async def _build():
            client = engine.make_openai_client(cfg["api_key"], cfg["base_url"], timeout=45)
            try:
                return await build_persona_memory(
                    store, client, cfg["chat_model"], sample_limit=sample_limit
                )
            finally:
                await client.close()

        try:
            mem = _run_coro(_build())
            return jsonify(ok=True, persona_memory=mem)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            return jsonify(error=f"生成人物记忆失败：{type(exc).__name__}"), 502

    @web.get("/b/<bot_id>/asset/<key>")
    def asset(bot_id, key):
        store = panel(bot_id)
        rec = store.get_asset(key)
        if not rec:
            abort(404)
        file_path = rec[4] or ""
        if not file_path:
            abort(404)
        stickers_root = (store.folder / "stickers").resolve()
        full_path = (stickers_root / file_path).resolve()
        if stickers_root not in full_path.parents or not full_path.is_file():
            abort(404)
        try:
            jpeg = poster(full_path.read_bytes())
        except Exception:
            abort(404)
        return send_file(BytesIO(jpeg), mimetype="image/jpeg")

    @web.post("/b/<bot_id>/sticker/upload")
    def upload_sticker(bot_id):
        store = panel(bot_id)
        data_b64 = request.json.get("data_base64")
        if not isinstance(data_b64, str) or not data_b64:
            return jsonify(error="缺少图片数据"), 400
        if "," in data_b64 and data_b64.startswith("data:"):
            data_b64 = data_b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(data_b64, validate=True)
            asset_id, filename = save_sticker_bytes(store.folder, raw)
        except Exception:
            return jsonify(error="图片格式无效或体积超过限制"), 400
        store.add_asset(asset_id, filename, "upload", int(time.time()), filename)
        return jsonify(id=asset_id)

    @web.post("/b/<bot_id>/save")
    def save(bot_id):
        try:
            rev = panel(bot_id).save(request.json.get("rev"), request.json.get("state"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(rev=rev)

    @web.post("/b/<bot_id>/import/preview")
    def import_preview(bot_id):
        panel(bot_id)
        body = request.json
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        filename = str(body.get("filename") or "")
        target_speaker = str(body.get("target_speaker") or "")
        if not isinstance(content, str) or not content.strip():
            return jsonify(error="请先粘贴聊天记录或选择文件"), 400
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return jsonify(error="网页单次导入文本上限 10MB，更大文件请使用 ./start import"), 413
        detected, records = parse_chat_log(content, fmt=fmt, filename=filename)
        if not records:
            return jsonify(error="未能识别到有效聊天记录，请确认格式为 QQ 导出 TXT / JSON / JSONL / CSV"), 400
        speaker_counts = Counter((r.speaker, r.user_id) for r in records)
        top_speakers = [
            {
                "label": f"{name} ({uid})" if uid else name,
                "name": name,
                "user_id": uid,
                "count": cnt,
            }
            for (name, uid), cnt in speaker_counts.most_common(15)
        ]
        pairs_all = extract_pairs(records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1)
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        quotes = extract_quote_candidates(records, target_speakers=target_speaker, limit=30)
        return jsonify(
            format=detected,
            corpus_mode=corpus_mode,
            record_count=len(records),
            pair_count=len(pairs),
            truncated=truncated,
            max_web_pairs=WEB_IMPORT_MAX_PAIRS,
            quote_count=len(quotes),
            speakers=top_speakers,
            sample_pairs=[
                {"trigger": t, "reply": r, "speaker": sp} for t, r, sp, _ in pairs[:12]
            ],
            sample_quotes=quotes[:12],
        )

    @web.post("/b/<bot_id>/import/apply")
    def import_apply(bot_id):
        store = panel(bot_id)
        body = request.json
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        filename = str(body.get("filename") or "聊天记录")
        target_speaker = str(body.get("target_speaker") or "").strip()
        import_corpus = bool(body.get("import_corpus", True))
        import_quotes = bool(body.get("import_quotes", False))
        seed_group = str(body.get("seed_group") or "").strip()
        quote_limit = min(max(int(body.get("quote_limit") or 30), 1), 200)

        if not isinstance(content, str) or not content.strip():
            return jsonify(error="请先粘贴聊天记录或选择文件"), 400
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return jsonify(error="网页单次导入文本上限 10MB，更大文件请使用 ./start import"), 413
        detected, records = parse_chat_log(content, fmt=fmt, filename=filename)
        if not records:
            return jsonify(error="未解析出有效聊天记录"), 400

        # Validate all optional targets before committing any data.
        if seed_group:
            with store.db() as db:
                known_group = db.execute(
                    "SELECT 1 FROM rooms WHERE chat=?", (seed_group,)
                ).fetchone()
            if not known_group:
                return jsonify(error="指定的目标群不存在"), 400

        pairs_all = (
            extract_pairs(records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1)
            if import_corpus
            else []
        )
        corpus_mode = "pairs"
        if import_corpus and not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        quotes = (
            extract_quote_candidates(records, target_speakers=target_speaker, limit=quote_limit)
            if import_quotes
            else []
        )

        if not (pairs or quotes or seed_group):
            return jsonify(error="筛选后没有可导入的有效内容（可清空模仿对象过滤或检查内容）"), 400

        batch_name = Path(filename).name[:60] if filename else "手动粘贴"
        try:
            batch_id, pairs_added, quotes_added = store.apply_import_atomic(
                batch_name, detected, pairs, quotes, target_speaker=target_speaker
            )
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

        seeded = 0
        if seed_group:
            msg_store = Store(store.folder / "state.db")
            try:
                now = int(time.time())
                recent_slice = records[-16:]
                for idx, rec in enumerate(recent_slice):
                    mid = f"imp_{digest(f'{seed_group}:{idx}:{rec.speaker}:{rec.text}')[:16]}"
                    seeded += msg_store.add(
                        mid,
                        seed_group,
                        rec.speaker[:16] or "群友",
                        rec.text[:500],
                        ts=now - (len(recent_slice) - idx) * 5,
                        uid=rec.user_id,
                    )
            finally:
                msg_store.db.close()

        if not (pairs_added or quotes_added or seeded):
            return jsonify(error="筛选后没有可导入的有效内容（可能已全部存在）"), 400

        return jsonify(
            ok=True,
            format=detected,
            batch_id=batch_id,
            pairs_added=pairs_added,
            truncated=truncated,
            max_web_pairs=WEB_IMPORT_MAX_PAIRS,
            quotes_added=quotes_added,
            seeded=seeded,
            corpus=store.list_batches(),
        )

    @web.post("/b/<bot_id>/corpus/delete")
    def delete_corpus_batch(bot_id):
        store = panel(bot_id)
        batch_id = request.json.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            return jsonify(error="缺少批次 ID"), 400
        if not store.delete_batch(batch_id):
            return jsonify(error="未找到该导入批次"), 404
        return jsonify(ok=True, corpus=store.list_batches())

    def enrichment_status(store, cfg, job):
        vkey = vector_model_key(cfg.get("base_url", ""), cfg.get("embedding_model", ""))
        entry = reg.get(store.folder.name)
        return dict(
            store.enrichment_status(vkey),
            auto_cards=bool(entry and entry["auto_cards_after"] is not None),
            auto_running=bool(job and job.auto_id is not None and not job.done.is_set()),
            running=bool(job and not job.done.is_set()),
            last_error=job.last_error if job else "",
        )

    @web.get("/b/<bot_id>/corpus/enrich")
    def get_enrichment(bot_id):
        store = panel(bot_id)
        with enrichment_lock:
            return jsonify(enrichment_status(store, reg.get_api_config(), enrichment_jobs.get(bot_id)))

    @web.post("/b/<bot_id>/corpus/enrich/auto")
    def set_auto_cards(bot_id):
        enabled = request.json.get("enabled")
        if bot_id == "demo":
            return jsonify(error="离线示例不支持自动调用模型"), 403
        if type(enabled) is not bool:
            return jsonify(error="自动标注设置无效"), 400
        with enrichment_lock:
            store = panel(bot_id)
            reg.set_auto_cards(bot_id, enabled)
            job = enrichment_jobs.get(bot_id)
            if not enabled and job and job.auto_id is not None:
                job.cancel()
            return jsonify(ok=True, **enrichment_status(store, reg.get_api_config(), job))

    @web.post("/b/<bot_id>/corpus/enrich")
    def start_enrichment(bot_id):
        body = request.json
        if bot_id == "demo" and body.get("allow_external_for_demo") is not True:
            return jsonify(error="离线示例需要明确同意将所选语料发送到模型接口"), 403
        cards, vectors = body.get("do_cards", False), body.get("do_vectors", False)
        batch_id, limit = body.get("batch_id", ""), body.get("limit", 200)
        if type(cards) is not bool or type(vectors) is not bool or not (cards or vectors):
            return jsonify(error="请选择语义卡片或向量增强"), 400
        if type(limit) is not int or not 1 <= limit <= WEB_IMPORT_MAX_PAIRS:
            return jsonify(error="单次增强条数需为 1–20000 的整数"), 400
        if not isinstance(batch_id, str):
            return jsonify(error="批次 ID 格式有误"), 400
        cfg = reg.get_api_config()
        if not (cfg["base_url"] and cfg["api_key"]) or (cards and not cfg["chat_model"]) or (
            vectors and not cfg["embedding_model"]
        ):
            return jsonify(error="请先配置 API 地址、密钥和所需的对话或向量模型"), 400
        options = dict(do_cards=cards, do_vectors=vectors, batch_id=batch_id, limit=limit)
        with enrichment_lock:
            store = panel(bot_id)
            if batch_id and not any(b["id"] == batch_id for b in store.list_batches()["batches"]):
                return jsonify(error="未找到该导入批次"), 404
            job = enrichment_jobs.get(bot_id)
            if job and not job.done.is_set():
                return jsonify(error="该机器人正在增强语料"), 409
            job = enrichment_jobs[bot_id] = EnrichmentJob()
            threading.Thread(target=job.run, args=(store, cfg, options), daemon=True).start()
            return jsonify(ok=True, **enrichment_status(store, cfg, job))

    @web.post("/b/<bot_id>/corpus/enrich/stop")
    def stop_enrichment(bot_id):
        # Always cancel the in-memory job first without requiring a SQLite write lock.
        with enrichment_lock:
            job = enrichment_jobs.get(bot_id)
            if job and not job.done.is_set():
                job.cancel()
        if bot_id != "demo" and not reg.get(bot_id):
            return jsonify(ok=True, running=False, total=0, cards_done=0, vectors_done=0, last_error="")
        try:
            store = panel(bot_id)
            return jsonify(ok=True, **enrichment_status(store, reg.get_api_config(), job))
        except Exception:
            return jsonify(ok=True, running=False, last_error=job.last_error if job else "")

    @web.post("/b/<bot_id>/simulate")
    def simulate(bot_id):
        store = panel(bot_id)
        body = request.json
        message = str(body.get("message") or "").strip()
        if not message or len(message) > 500:
            return jsonify(error="请输入 1-500 字的模拟消息"), 400
        chat = str(body.get("scope") or "0")
        direct = bool(body.get("direct", True))
        # Offline demo stays strictly local unless the user explicitly opts in to external model calls.
        if bot_id == "demo":
            use_model = body.get("allow_external_for_demo") is True and body.get("use_model") is True
        else:
            use_model = body.get("use_model", True) is True
        history = body.get("history")
        rows = []
        if isinstance(history, list):
            for idx, item in enumerate(history[-12:]):
                if isinstance(item, list) and len(item) == 2:
                    rows.append((f"sim_h{idx}", str(item[0])[:20], str(item[1])[:300]))
        rows.append(("sim_cur", OWNER_SPEAKER, message))

        cfg = store.snapshot(chat)
        bot_card = reg.get(bot_id)
        bot_name = bot_card["name"] if bot_card else "离线示例"
        provider = reg.get_api_config if use_model else (lambda: {})
        eng = Engine(bot_name, provider)

        async def _sim_decide():
            attempted = bool(eng.model)
            try:
                corpus_hits, meta = await search_corpus_for_rows(store, rows, eng, direct, cfg, chat)
                act = await eng.decide(
                    rows,
                    direct,
                    config=cfg,
                    corpus_hits=corpus_hits,
                    options={"reply"},
                )
                return act, attempted, corpus_hits, meta
            finally:
                await eng.close()

        action, attempted_model, corpus_hits, meta = _run_coro(_sim_decide())
        via = action.get("via", "local")
        used_model = via == "model"
        return jsonify(
            action=action,
            used_model=used_model,
            fallback=bool(attempted_model and not used_model),
            corpus_hits=corpus_hits[:5],
            retrieval_meta=meta,
        )

    return web


def cli_import(reg, bot_id, file_path, speaker="", also_quotes=False, mode="auto", offline_dir=""):
    path = Path(file_path)
    if not path.is_file():
        sys.exit(f"找不到文件：{path}")
    store = Panel(Path(offline_dir)) if offline_dir else reg.panel(bot_id)
    raw = path.read_text(encoding="utf-8", errors="replace")
    detected, records = parse_chat_log(raw, fmt="auto", filename=path.name)
    if not records:
        sys.exit("未解析到有效聊天记录")
    if mode == "solo" or (mode == "auto" and is_solo_speaker_records(records)):
        pairs, stats = extract_solo_entries_with_stats(records, target_speakers=speaker, max_entries=None)
        used_mode = "solo"
    else:
        pairs = extract_pairs(records, target_speakers=speaker, max_pairs=None)
        stats = None
        used_mode = "pairs"
    quotes = extract_quote_candidates(records, target_speakers=speaker, limit=80) if also_quotes else []
    batch_id, pairs_added, quotes_added = store.apply_import_atomic(
        path.name, detected, pairs, quotes, target_speaker=speaker
    )
    extra = (
        f"，过滤={stats['filtered_total']}({stats['filtered_reasons']})，批内去重={stats['duplicate_count']}"
        if stats
        else ""
    )
    print(
        f"导入完成（模式={used_mode}，全量无截断）：格式={detected}，原始消息={len(records)}，入库样本={pairs_added}"
        f"{extra}，新增语录={quotes_added}，批次={batch_id or '-'}"
    )


def prune_all_message_stores(data_folder):
    """Enforce 14-day message retention across all bots, including paused or idle ones."""
    root = Path(data_folder)
    if not root.is_dir():
        return
    for state_db in root.glob("*/state.db"):
        try:
            store = Store(state_db)
            store.db.close()
        except Exception:
            pass


def main():
    os.umask(0o077)
    load_dotenv(ROOT / ".env", interpolate=False)
    parser = argparse.ArgumentParser(description="QQ Bot Tuner · NapCat 机器人调教台")
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="启动管理台与已启用的 QQ 机器人")
    p_run.add_argument("--no-open", action="store_true", help="只打印地址，不自动打开浏览器")

    sub.add_parser("login", help="生成一次性管理台登录链接")
    sub.add_parser("test", help="运行离线单元测试")

    p_imp = sub.add_parser("import", help="命令行导入大体积 QQ 聊天记录文件")
    p_imp.add_argument("bot_id", help="目标机器人 ID（可用 demo 体验，配合 --offline-dir 可写独立离线目录）")
    p_imp.add_argument("file", help="聊天记录文件路径（TXT/JSON/JSONL/CSV）")
    p_imp.add_argument("--speaker", default="", help="重点模仿的昵称或 QQ 号（逗号分隔，可留空）")
    p_imp.add_argument("--also-quotes", action="store_true", help="同时提取精选短句进语录库")
    p_imp.add_argument("--mode", choices=["auto", "pairs", "solo"], default="auto", help="导入模式：auto/pairs/solo")
    p_imp.add_argument("--offline-dir", default="", help="独立未联网本地语料库目录（不写入 registry.db）")

    p_prof = sub.add_parser("profile", help="根据语料库提炼并写入本地人物记忆档案")
    p_prof.add_argument("bot_id", help="目标机器人 ID（例如 qq_main）")
    p_prof.add_argument("--samples", type=int, default=480, help="抽样发言条数（默认 480）")

    # Allow `./start --no-open` shorthand without explicit `run`
    argv = sys.argv[1:]
    if not argv or argv[0].startswith("-"):
        argv = ["run", *argv]
    args = parser.parse_args(argv)

    if args.command == "test":
        os.execv(sys.executable, [sys.executable, "-m", "unittest", "discover", "-v"])

    port = int(os.getenv("TUNER_PORT", "18785"))
    origin = os.getenv("TUNER_ORIGIN", f"http://127.0.0.1:{port}").rstrip("/")
    if not (
        origin == f"http://127.0.0.1:{port}"
        or re.fullmatch(r"https://[a-zA-Z0-9.-]+(:\d+)?", origin)
    ):
        sys.exit("TUNER_ORIGIN 应为不含路径的独立 HTTPS 域名")

    if args.command == "import" and args.offline_dir:
        cli_import(
            None,
            args.bot_id,
            args.file,
            args.speaker,
            args.also_quotes,
            mode=args.mode,
            offline_dir=args.offline_dir,
        )
        return

    reg = Registry(ROOT / "data")
    if args.command == "login":
        print(origin + "/#" + reg.login_link())
        return
    if args.command == "import":
        cli_import(
            reg,
            args.bot_id,
            args.file,
            args.speaker,
            args.also_quotes,
            mode=args.mode,
            offline_dir=args.offline_dir,
        )
        return
    if args.command == "profile":
        cfg = reg.get_api_config()
        if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
            sys.exit("请先在面板或 .env 中配置 API Base URL、API Key 和对话模型")
        store = reg.panel(args.bot_id)
        async def _cli_profile():
            client = engine.make_openai_client(cfg["api_key"], cfg["base_url"], timeout=60)
            try:
                return await build_persona_memory(
                    store, client, cfg["chat_model"], sample_limit=args.samples
                )
            finally:
                await client.close()
        mem = _run_coro(_cli_profile())
        print(
            f"人物记忆已写入 {store.folder / 'persona_memory.md'} 与 panel.db "
            f"（抽样 {mem['sample_count']}/{mem['corpus_total']} 条，特征 {len(mem['traits'])} 个，"
            f"兴趣 {len(mem['interests'])} 个，表达习惯 {len(mem['catchphrases'])} 个）"
        )
        return

    lock = (reg.folder / "server.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("服务已启动，运行 ./start login 重新获取入口")

    workers = Workers(reg)
    stop_pruner = threading.Event()

    def _prune_loop():
        while not stop_pruner.is_set():
            prune_all_message_stores(reg.folder)
            stop_pruner.wait(6 * 3600)

    threading.Thread(target=_prune_loop, daemon=True).start()
    try:
        web = create_app(reg, workers, origin)
        server = create_server(
            web,
            host="127.0.0.1",
            port=port,
            threads=6,
            max_request_body_size=MAX_IMPORT_BYTES,
        )
    except OSError:
        sys.exit(f"监听端口 {port} 不可用，请在 .env 中调整 TUNER_PORT")

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for card in reg.cards():
            if card["active"]:
                workers.switch(card["bot_id"], True)
        if sys.stdout.isatty():
            url = origin + "/#" + reg.login_link()
            print("QQ Bot Tuner 已启动，以下管理链接仅供本人使用，10 分钟内有效一次。\n" + url)
            if not getattr(args, "no_open", False) and (
                sys.platform == "darwin" or os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
            ):
                webbrowser.open(url)
        else:
            print("QQ Bot Tuner 已启动，运行 ./start login 获取管理链接")
        threading.Thread(target=web.extensions["run_auto_cards"], args=(stop_pruner,), daemon=True).start()
        server.run()
    finally:
        stop_pruner.set()
        workers.stop()
        server.close()


if __name__ == "__main__":
    main()
