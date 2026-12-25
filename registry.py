"""Multi-bot registry, auth sessions, and live API configuration under data/."""

import ipaddress
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from panel_store import Panel, digest

ROOT = Path(__file__).resolve().parent
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
QQ_RE = re.compile(r"^[1-9][0-9]{4,14}$")


def is_loopback_host(host):
    if not host:
        return False
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def url_origin(url):
    """Return normalized (scheme, hostname, effective_port) for HTTP(S)/WS(S) URLs."""
    if not url:
        return None
    p = urlsplit(url.strip())
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if not scheme or not host:
        return None
    default_ports = {"https": 443, "http": 80, "wss": 443, "ws": 80}
    port = p.port or default_ports.get(scheme)
    return (scheme, host, port)


def validate_ws_url(url, *, allow_wss=True):
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url.strip())
    schemes = ("ws", "wss") if allow_wss else ("ws",)
    return parsed.scheme in schemes and bool(parsed.hostname)


def validate_http_url(url):
    if not url:
        return True
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def mask_key(key):
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "****" + key[-4:]


class Registry:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript(
                """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS bots(
              bot_id TEXT PRIMARY KEY,
              name TEXT NOT NULL,
              self_id TEXT NOT NULL DEFAULT '',
              mode TEXT NOT NULL DEFAULT 'ws_client',
              ws_url TEXT NOT NULL,
              http_url TEXT NOT NULL DEFAULT '',
              access_token TEXT NOT NULL DEFAULT '',
              webui_url TEXT NOT NULL DEFAULT '',
              webui_token TEXT NOT NULL DEFAULT '',
              owner TEXT,
              code TEXT,
              expires REAL,
              active INTEGER NOT NULL,
              status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bot_accounts(
              bot_id TEXT PRIMARY KEY,
              self_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions(
              token TEXT PRIMARY KEY,
              expires REAL,
              login INTEGER
            );
            CREATE TABLE IF NOT EXISTS api_config(
              id INTEGER PRIMARY KEY,
              rev INTEGER NOT NULL,
              base_url TEXT NOT NULL DEFAULT '',
              api_key TEXT NOT NULL DEFAULT '',
              chat_model TEXT NOT NULL DEFAULT '',
              vision_model TEXT NOT NULL DEFAULT '',
              embedding_model TEXT NOT NULL DEFAULT '',
              updated_at REAL NOT NULL DEFAULT 0,
              configured INTEGER NOT NULL DEFAULT 0
            );
            """
            )
            db.execute("BEGIN IMMEDIATE")
            bot_columns = {col[1] for col in db.execute("PRAGMA table_info(bots)")}
            if "auto_cards_after" not in bot_columns:
                db.execute("ALTER TABLE bots ADD COLUMN auto_cards_after INTEGER")
            if "webui_url" not in bot_columns:
                db.execute("ALTER TABLE bots ADD COLUMN webui_url TEXT NOT NULL DEFAULT ''")
            if "webui_token" not in bot_columns:
                db.execute("ALTER TABLE bots ADD COLUMN webui_token TEXT NOT NULL DEFAULT ''")
            columns = {col[1] for col in db.execute("PRAGMA table_info(api_config)")}
            if "embedding_model" not in columns:
                db.execute("ALTER TABLE api_config ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
            if "configured" not in columns:
                db.execute("ALTER TABLE api_config ADD COLUMN configured INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE api_config SET configured=1 WHERE updated_at > 0")
            db.execute(
                """INSERT OR IGNORE INTO api_config(
                     id, rev, base_url, api_key, chat_model, vision_model, updated_at, configured
                   ) VALUES(1, 1, '', '', '', '', 0, 0)"""
            )

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.folder / "registry.db", timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def login_link(self):
        token = secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES(?,?,1)", (digest(token), time.time() + 600))
        return token

    def exchange(self, token):
        with self.db() as db:
            if not db.execute(
                "DELETE FROM sessions WHERE token=? AND login=1 AND expires>?",
                (digest(token), time.time()),
            ).rowcount:
                return None
            sid = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO sessions VALUES(?,?,0)", (digest(sid), time.time() + 30 * 86400)
            )
            return sid

    def authorized(self, sid):
        if not sid:
            return False
        with self.db() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM sessions WHERE token=? AND login=0 AND expires>?",
                    (digest(sid), time.time()),
                ).fetchone()
            )

    def register(
        self,
        bot_id,
        name,
        mode,
        ws_url,
        *,
        http_url="",
        access_token="",
        webui_url="",
        webui_token="",
        self_id="",
        owner=None,
    ):
        if not isinstance(bot_id, str):
            raise ValueError("机器人 ID 仅支持 2-48 位字母、数字、下划线或短横线")
        bot_id = bot_id.strip().lower()
        if not BOT_ID_RE.fullmatch(bot_id):
            raise ValueError("机器人 ID 仅支持 2-48 位字母、数字、下划线或短横线")
        if bot_id == "demo":
            raise ValueError("demo 为内置离线示例保留 ID")
        if mode not in ("ws_client", "ws_server"):
            raise ValueError("连接模式仅支持正向 WS (ws_client) 或反向 WS (ws_server)")
        if mode == "ws_server":
            if not validate_ws_url(ws_url, allow_wss=False):
                raise ValueError(
                    "反向 WS 监听地址仅支持 ws://（暂不直接终结 TLS，如需 wss:// 请前置反向代理）"
                )
        elif not validate_ws_url(ws_url, allow_wss=True):
            raise ValueError("WebSocket 地址格式有误，需以 ws:// 或 wss:// 开头")
        if not validate_http_url(http_url):
            raise ValueError("HTTP API 地址格式有误，需以 http:// 或 https:// 开头")
        if not validate_http_url(webui_url):
            raise ValueError("NapCat WebUI 地址格式有误，需以 http:// 或 https:// 开头")
        if owner is not None and owner != "":
            owner = str(owner).strip()
            if not QQ_RE.fullmatch(owner):
                raise ValueError("主人 QQ 号格式不正确")
        else:
            owner = None
        if self_id:
            self_id = str(self_id).strip()
            if not QQ_RE.fullmatch(self_id):
                raise ValueError("机器人 QQ 号格式不正确")
        name = (name or self_id or bot_id).strip()[:40]
        ws_clean = ws_url.strip()
        http_clean = (http_url or "").strip()
        tok = (access_token or "").strip()
        wui_clean = (webui_url or "").strip()
        wui_tok = (webui_token or "").strip()

        with self.db() as db:
            existing = db.execute(
                """SELECT owner, self_id, mode, ws_url, http_url, access_token,
                          webui_url, webui_token
                   FROM bots WHERE LOWER(bot_id)=?""",
                (bot_id,),
            ).fetchone()
            prev_acct = db.execute(
                "SELECT self_id FROM bot_accounts WHERE bot_id=?", (bot_id,)
            ).fetchone()
            bound_self_id = (existing["self_id"] if existing and existing["self_id"] else "") or (
                prev_acct["self_id"] if prev_acct else ""
            )
            if bound_self_id and self_id and self_id != bound_self_id:
                raise ValueError(
                    f"该机器人 ID 目录已绑定 QQ {bound_self_id}，切换 QQ 账号请新建独立的机器人 ID 以隔离数据"
                )
            if existing and existing["access_token"] and not tok:
                ws_changed = mode != existing["mode"] or (
                    mode == "ws_client" and url_origin(ws_clean) != url_origin(existing["ws_url"])
                )
                http_changed = bool(http_clean) and (
                    not existing["http_url"] or url_origin(http_clean) != url_origin(existing["http_url"])
                )
                if ws_changed or http_changed:
                    raise ValueError(
                        "更换 WebSocket / HTTP 地址或连接模式时不能自动复用旧 Access Token，请重新填写"
                    )
            if existing and existing["webui_token"] and not wui_tok and wui_clean:
                if not existing["webui_url"] or url_origin(wui_clean) != url_origin(existing["webui_url"]):
                    raise ValueError("更换 NapCat WebUI 地址时不能复用旧 Token，请重新填写")
            effective_token = tok or (existing["access_token"] if existing else "")
            if mode == "ws_server":
                host = urlsplit(ws_clean).hostname or ""
                if not is_loopback_host(host) and len(effective_token) < 8:
                    raise ValueError("反向 WS 监听非本机地址时必须设置至少 8 位 Access Token")
            final_owner = owner if owner is not None else (existing["owner"] if existing else None)
            final_self_id = self_id or bound_self_id
            if final_self_id:
                db.execute(
                    "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id) VALUES(?,?)",
                    (bot_id, final_self_id),
                )
            db.execute(
                """INSERT INTO bots(bot_id, name, self_id, mode, ws_url, http_url, access_token,
                                    webui_url, webui_token, owner, code, expires, active, status)
                   VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,1,'连接中')
                   ON CONFLICT(bot_id) DO UPDATE SET
                     name=excluded.name,
                     self_id=CASE WHEN excluded.self_id != '' THEN excluded.self_id ELSE bots.self_id END,
                     mode=excluded.mode,
                     ws_url=excluded.ws_url,
                     http_url=excluded.http_url,
                     access_token=CASE WHEN excluded.access_token != '' THEN excluded.access_token ELSE bots.access_token END,
                     webui_url=CASE WHEN excluded.webui_url != '' THEN excluded.webui_url ELSE bots.webui_url END,
                     webui_token=CASE WHEN excluded.webui_token != '' THEN excluded.webui_token ELSE bots.webui_token END,
                     owner=COALESCE(excluded.owner, bots.owner),
                     active=1,
                     status='连接中'""",
                (
                    bot_id,
                    name,
                    final_self_id,
                    mode,
                    ws_clean,
                    http_clean,
                    tok,
                    wui_clean,
                    wui_tok,
                    final_owner,
                ),
            )
        self.panel(bot_id)
        return bot_id

    def update_identity(self, bot_id, self_id, name=None):
        with self.db() as db:
            if name:
                db.execute(
                    "UPDATE bots SET self_id=?, name=? WHERE bot_id=?",
                    (str(self_id), str(name)[:40], bot_id),
                )
            else:
                db.execute("UPDATE bots SET self_id=? WHERE bot_id=?", (str(self_id), bot_id))
            if self_id:
                db.execute(
                    "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id) VALUES(?,?)",
                    (bot_id, str(self_id)),
                )

    def delete_bot(self, bot_id):
        with self.db() as db:
            return db.execute("DELETE FROM bots WHERE bot_id=?", (bot_id,)).rowcount == 1

    def get(self, bot_id):
        with self.db() as db:
            return db.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()

    def update_webui(self, bot_id, webui_url, webui_token=None, *, clear_token=False):
        wui_clean = (webui_url or "").strip()
        if not validate_http_url(wui_clean):
            raise ValueError("NapCat WebUI 地址格式有误，需以 http:// 或 https:// 开头")
        if len(wui_clean) > 300:
            raise ValueError("NapCat WebUI 地址过长")
        if webui_token is not None and (not isinstance(webui_token, str) or len(webui_token) > 256):
            raise ValueError("WebUI Token 格式有误或过长")
        provided = webui_token.strip() if isinstance(webui_token, str) else ""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT webui_url, webui_token FROM bots WHERE bot_id=?", (bot_id,)
            ).fetchone()
            if not row:
                raise KeyError(bot_id)
            if clear_token or not wui_clean:
                final_tok = ""
            elif provided:
                final_tok = provided
            else:
                if row["webui_token"] and (
                    not row["webui_url"] or url_origin(wui_clean) != url_origin(row["webui_url"])
                ):
                    raise ValueError("更换 NapCat WebUI 地址时不能复用旧 Token，请重新填写")
                final_tok = row["webui_token"]
            db.execute(
                "UPDATE bots SET webui_url=?, webui_token=? WHERE bot_id=?",
                (wui_clean, final_tok, bot_id),
            )
        return {"webui_url": wui_clean, "has_webui_token": bool(final_tok)}

    def cards(self):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT bot_id, name, self_id, mode, ws_url, http_url, webui_url,
                              owner, active, status, owner IS NOT NULL AS bound,
                              access_token != '' AS has_token,
                              webui_token != '' AS has_webui_token
                       FROM bots ORDER BY rowid DESC"""
                )
            ]

    def panel(self, bot_id):
        if bot_id != "demo" and not self.get(bot_id):
            raise KeyError(bot_id)
        return Panel(self.folder / bot_id)

    def set_auto_cards(self, bot_id, enabled):
        """Opt in only to rows added after activation. Repeated enable requests are idempotent."""
        if bot_id == "demo" or not self.get(bot_id):
            raise KeyError(bot_id)
        after = None
        if enabled:
            with self.panel(bot_id).db() as db:
                after = db.execute("SELECT COALESCE(MAX(id),0) FROM corpus").fetchone()[0]
        with self.db() as db:
            db.execute(
                """UPDATE bots SET auto_cards_after=CASE WHEN ? THEN COALESCE(auto_cards_after,?)
                   ELSE NULL END WHERE bot_id=?""", (enabled, after, bot_id)
            )

    def auto_card_bots(self):
        with self.db() as db:
            return db.execute(
                """SELECT bot_id,auto_cards_after FROM bots WHERE active=1 AND bot_id!='demo'
                   AND auto_cards_after IS NOT NULL"""
            ).fetchall()

    def issue(self, bot_id):
        code = secrets.token_hex(6).upper()
        with self.db() as db:
            if not db.execute(
                "UPDATE bots SET code=?, expires=? WHERE bot_id=? AND active=1 AND owner IS NULL",
                (digest(code), time.time() + 300, bot_id),
            ).rowcount:
                raise ValueError("请先启动待绑定的机器人")
        return code

    def claim(self, bot_id, code, uid):
        with self.db() as db:
            return (
                db.execute(
                    """UPDATE bots SET owner=?, code=NULL, expires=NULL WHERE bot_id=? AND
                       code=? AND expires>? AND owner IS NULL AND active=1""",
                    (str(uid), bot_id, digest(code.upper()), time.time()),
                ).rowcount
                == 1
            )

    def status(self, bot_id, status):
        with self.db() as db:
            db.execute("UPDATE bots SET status=? WHERE bot_id=? AND active=1", (status, bot_id))

    def get_api_config(self):
        """Effective API config: once saved in panel, DB values strictly govern (including clears)."""
        with self.db() as db:
            row = db.execute("SELECT * FROM api_config WHERE id=1").fetchone()
        if row["configured"]:
            return {
                "rev": int(row["rev"]),
                "base_url": (row["base_url"] or "").strip(),
                "api_key": (row["api_key"] or "").strip(),
                "chat_model": (row["chat_model"] or "").strip(),
                "vision_model": (row["vision_model"] or "").strip(),
                "embedding_model": row["embedding_model"].strip(),
                "source": "panel",
            }
        return {
            "rev": int(row["rev"]),
            "base_url": (os.getenv("TUNER_BASE_URL") or "").strip(),
            "api_key": (os.getenv("TUNER_API_KEY") or "").strip(),
            "chat_model": (os.getenv("TUNER_MODEL") or "").strip(),
            "vision_model": (os.getenv("TUNER_VISION_MODEL") or "").strip(),
            "embedding_model": (os.getenv("TUNER_EMBEDDING_MODEL") or "").strip(),
            "source": "env",
        }

    def api_config_public(self):
        cfg = self.get_api_config()
        return {
            "rev": cfg["rev"],
            "base_url": cfg["base_url"],
            "has_api_key": bool(cfg["api_key"]),
            "api_key_masked": mask_key(cfg["api_key"]),
            "chat_model": cfg["chat_model"],
            "vision_model": cfg["vision_model"],
            "embedding_model": cfg["embedding_model"],
            "source": cfg["source"],
            "ready": bool(cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]),
            "vision_ready": bool(cfg["base_url"] and cfg["api_key"] and cfg["vision_model"]),
            "embedding_ready": bool(cfg["base_url"] and cfg["api_key"] and cfg["embedding_model"]),
        }

    def save_api_config(self, base_url, api_key, chat_model, vision_model, embedding_model=None, *, clear_key=False):
        base_url = (base_url or "").strip()
        chat_model = (chat_model or "").strip()
        vision_model = (vision_model or "").strip()
        if embedding_model is not None:
            if not isinstance(embedding_model, str) or len(embedding_model.strip()) > 120:
                raise ValueError("向量模型名称格式有误或过长")
            embedding_model = embedding_model.strip()
        if base_url and not validate_http_url(base_url):
            raise ValueError("API Base URL 格式有误，需以 http:// 或 https:// 开头")
        if len(base_url) > 300 or len(chat_model) > 120 or len(vision_model) > 120:
            raise ValueError("API 配置字段过长")
        if api_key is not None and len(str(api_key)) > 512:
            raise ValueError("API Key 过长")
        provided_key = str(api_key).strip() if api_key is not None else ""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM api_config WHERE id=1").fetchone()
            if embedding_model is None:
                # Older clients omit this field. An explicit empty string still disables embeddings.
                embedding_model = (row["embedding_model"] if row["configured"]
                                   else os.getenv("TUNER_EMBEDDING_MODEL", "").strip())
            prev_base = (
                (row["base_url"] or "").strip()
                if row["configured"]
                else (os.getenv("TUNER_BASE_URL") or "").strip()
            )
            prev_key = (
                (row["api_key"] or "").strip()
                if row["configured"]
                else (os.getenv("TUNER_API_KEY") or "").strip()
            )
            if clear_key:
                final_key = ""
            elif provided_key:
                final_key = provided_key
            else:
                if prev_key and base_url and prev_base and url_origin(base_url) != url_origin(prev_base):
                    raise ValueError("更换 API 域名/端口时不能复用旧 Key，请重新填写新的 API Key")
                if prev_key and base_url and not prev_base:
                    raise ValueError("首次指定 API Base URL 时请明确填写 API Key")
                final_key = prev_key if base_url else ""
            db.execute(
                """UPDATE api_config
                   SET rev=rev+1, base_url=?, api_key=?, chat_model=?, vision_model=?,
                       embedding_model=?, updated_at=?, configured=1
                   WHERE id=1""",
                (base_url, final_key, chat_model, vision_model, embedding_model, time.time()),
            )
        return self.api_config_public()
