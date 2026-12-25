"""Multi-character registry and shared live API configuration under data/."""

import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from panel_store import Panel

ROOT = Path(__file__).resolve().parent
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
QQ_RE = re.compile(r"^[1-9][0-9]{4,14}$")


def env_first(*names, default=""):
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip():
            return val.strip()
    return default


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
    return (scheme, host, p.port or default_ports.get(scheme))


def validate_ws_url(url):
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url.strip())
    return parsed.scheme in ("ws", "wss") and bool(parsed.hostname)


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
              ws_url TEXT NOT NULL,
              http_url TEXT NOT NULL DEFAULT '',
              access_token TEXT NOT NULL DEFAULT '',
              webui_url TEXT NOT NULL DEFAULT '',
              webui_token TEXT NOT NULL DEFAULT '',
              owner TEXT,
              active INTEGER NOT NULL,
              status TEXT NOT NULL,
              auto_cards_after INTEGER
            );
            CREATE TABLE IF NOT EXISTS bot_accounts(
              bot_id TEXT PRIMARY KEY,
              self_id TEXT NOT NULL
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
            bot_cols = {col[1] for col in db.execute("PRAGMA table_info(bots)")}
            if "auto_cards_after" not in bot_cols:
                db.execute("ALTER TABLE bots ADD COLUMN auto_cards_after INTEGER")
            if "webui_url" not in bot_cols:
                db.execute("ALTER TABLE bots ADD COLUMN webui_url TEXT NOT NULL DEFAULT ''")
            if "webui_token" not in bot_cols:
                db.execute("ALTER TABLE bots ADD COLUMN webui_token TEXT NOT NULL DEFAULT ''")
            api_cols = {col[1] for col in db.execute("PRAGMA table_info(api_config)")}
            if "embedding_model" not in api_cols:
                db.execute("ALTER TABLE api_config ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
            if "configured" not in api_cols:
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

    def register(
        self,
        bot_id,
        name,
        ws_url,
        *,
        http_url="",
        access_token="",
        webui_url="",
        webui_token="",
        self_id="",
        owner=None,
        clear_owner=False,
    ):
        if not isinstance(bot_id, str):
            raise ValueError("角色 ID 仅支持 2-48 位字母、数字、下划线或短横线")
        bot_id = bot_id.strip().lower()
        if not BOT_ID_RE.fullmatch(bot_id):
            raise ValueError("角色 ID 仅支持 2-48 位字母、数字、下划线或短横线")
        if not validate_ws_url(ws_url):
            raise ValueError("NapCat WebSocket 地址需以 ws:// 或 wss:// 开头")
        if not validate_http_url(http_url):
            raise ValueError("OneBot HTTP 地址需以 http:// 或 https:// 开头")
        if not validate_http_url(webui_url):
            raise ValueError("NapCat WebUI 地址需以 http:// 或 https:// 开头")
        if owner is not None and owner != "":
            owner = str(owner).strip()
            if not QQ_RE.fullmatch(owner):
                raise ValueError("管理员 QQ 号格式不正确")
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
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT owner, self_id, ws_url, http_url, access_token, webui_url, webui_token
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
                    f"该角色目录已绑定 QQ {bound_self_id}，切换 QQ 账号请新建独立角色 ID 以隔离语料"
                )
            if existing and existing["access_token"] and not tok:
                ws_changed = url_origin(ws_clean) != url_origin(existing["ws_url"])
                http_changed = bool(http_clean) and (
                    not existing["http_url"] or url_origin(http_clean) != url_origin(existing["http_url"])
                )
                if ws_changed or http_changed:
                    raise ValueError("更换 WebSocket / HTTP 地址时不能复用旧 Access Token，请重新填写")
            if existing and existing["webui_token"] and not wui_tok and wui_clean:
                if not existing["webui_url"] or url_origin(wui_clean) != url_origin(existing["webui_url"]):
                    raise ValueError("更换 NapCat WebUI 地址时不能复用旧 Token，请重新填写")

            final_owner = (
                None
                if clear_owner
                else (owner if owner is not None else (existing["owner"] if existing else None))
            )
            final_self_id = self_id or bound_self_id
            if final_self_id:
                db.execute(
                    "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id) VALUES(?,?)",
                    (bot_id, final_self_id),
                )
            db.execute(
                """INSERT INTO bots(bot_id, name, self_id, ws_url, http_url, access_token,
                                    webui_url, webui_token, owner, active, status)
                   VALUES(?,?,?,?,?,?,?,?,?,1,'连接中')
                   ON CONFLICT(bot_id) DO UPDATE SET
                     name=excluded.name,
                     self_id=CASE WHEN excluded.self_id != '' THEN excluded.self_id ELSE bots.self_id END,
                     ws_url=excluded.ws_url,
                     http_url=excluded.http_url,
                     access_token=CASE WHEN excluded.access_token != '' THEN excluded.access_token ELSE bots.access_token END,
                     webui_url=CASE WHEN excluded.webui_url != '' THEN excluded.webui_url ELSE bots.webui_url END,
                     webui_token=CASE WHEN excluded.webui_token != '' THEN excluded.webui_token ELSE bots.webui_token END,
                     owner=excluded.owner,
                     active=1,
                     status='连接中'""",
                (
                    bot_id,
                    name,
                    final_self_id,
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

    def bind_identity(self, bot_id, self_id):
        """Atomically verify and bind a QQ self_id in a single IMMEDIATE transaction."""
        uid = str(self_id or "").strip()
        if not uid:
            return False, ""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT self_id FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
            if not row:
                return False, ""
            acct = db.execute("SELECT self_id FROM bot_accounts WHERE bot_id=?", (bot_id,)).fetchone()
            bound = (row["self_id"] or "") or (acct["self_id"] if acct else "")
            if bound and bound != uid:
                return False, bound
            db.execute("UPDATE bots SET self_id=? WHERE bot_id=?", (uid, bot_id))
            db.execute(
                "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id) VALUES(?,?)",
                (bot_id, uid),
            )
            return True, uid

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

    def get_bound_account(self, bot_id):
        with self.db() as db:
            row = db.execute(
                "SELECT self_id FROM bot_accounts WHERE bot_id=?", (bot_id,)
            ).fetchone()
        return row["self_id"] if row else ""

    def delete_bot(self, bot_id):
        with self.db() as db:
            return db.execute("DELETE FROM bots WHERE bot_id=?", (bot_id,)).rowcount == 1

    def get(self, bot_id):
        with self.db() as db:
            return db.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()

    def set_active(self, bot_id, enabled, status=None):
        with self.db() as db:
            db.execute(
                "UPDATE bots SET active=?, status=? WHERE bot_id=?",
                (int(bool(enabled)), status or ("连接中" if enabled else "已暂停"), bot_id),
            )

    def status(self, bot_id, status):
        with self.db() as db:
            db.execute("UPDATE bots SET status=? WHERE bot_id=? AND active=1", (status, bot_id))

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
                    """SELECT bot_id, name, self_id, ws_url, http_url, webui_url,
                              owner, active, status,
                              access_token != '' AS has_token,
                              webui_token != '' AS has_webui_token,
                              auto_cards_after IS NOT NULL AS auto_cards
                       FROM bots ORDER BY rowid DESC"""
                )
            ]

    def panel(self, bot_id):
        if not self.get(bot_id):
            raise KeyError(bot_id)
        return Panel(self.folder / bot_id)

    def set_auto_cards(self, bot_id, enabled):
        if not self.get(bot_id):
            raise KeyError(bot_id)
        after = None
        if enabled:
            with self.panel(bot_id).db() as db:
                after = db.execute("SELECT COALESCE(MAX(id),0) FROM corpus").fetchone()[0]
        with self.db() as db:
            db.execute(
                """UPDATE bots SET auto_cards_after=CASE WHEN ? THEN COALESCE(auto_cards_after,?)
                   ELSE NULL END WHERE bot_id=?""",
                (enabled, after, bot_id),
            )

    def auto_card_bots(self):
        with self.db() as db:
            return db.execute(
                """SELECT bot_id, auto_cards_after FROM bots
                   WHERE active=1 AND auto_cards_after IS NOT NULL"""
            ).fetchall()

    def _env_api_config(self):
        """Read API env vars atomically per namespace so RELIC_BASE_URL never pairs with TUNER_API_KEY."""
        relic_keys = (
            "RELIC_BASE_URL",
            "RELIC_API_KEY",
            "RELIC_MODEL",
            "RELIC_VISION_MODEL",
            "RELIC_EMBEDDING_MODEL",
        )
        prefix = "RELIC_" if any((os.getenv(k) or "").strip() for k in relic_keys) else "TUNER_"
        return {
            "base_url": (os.getenv(prefix + "BASE_URL") or "").strip(),
            "api_key": (os.getenv(prefix + "API_KEY") or "").strip(),
            "chat_model": (os.getenv(prefix + "MODEL") or "").strip(),
            "vision_model": (os.getenv(prefix + "VISION_MODEL") or "").strip(),
            "embedding_model": (os.getenv(prefix + "EMBEDDING_MODEL") or "").strip(),
        }

    def get_api_config(self):
        with self.db() as db:
            row = db.execute("SELECT * FROM api_config WHERE id=1").fetchone()
        if row["configured"]:
            return {
                "rev": int(row["rev"]),
                "base_url": (row["base_url"] or "").strip(),
                "api_key": (row["api_key"] or "").strip(),
                "chat_model": (row["chat_model"] or "").strip(),
                "vision_model": (row["vision_model"] or "").strip(),
                "embedding_model": (row["embedding_model"] or "").strip(),
                "source": "panel",
            }
        return {"rev": int(row["rev"]), **self._env_api_config(), "source": "env"}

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

    def save_api_config(
        self, base_url, api_key, chat_model, vision_model, embedding_model=None, *, clear_key=False
    ):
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
            env_cfg = self._env_api_config()
            if embedding_model is None:
                embedding_model = (
                    (row["embedding_model"] or "").strip()
                    if row["configured"]
                    else env_cfg["embedding_model"]
                )
            prev_base = (
                (row["base_url"] or "").strip()
                if row["configured"]
                else env_cfg["base_url"]
            )
            prev_key = (
                (row["api_key"] or "").strip()
                if row["configured"]
                else env_cfg["api_key"]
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
