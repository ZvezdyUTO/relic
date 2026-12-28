"""Multi-character, multi-platform registry and shared live API configuration (`data/registry.db`)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse
from urllib.parse import urlsplit

from relic.domain.harness import harness_from_env, migrate_legacy_harness_config, validate_harness_config
from relic.domain.settings import BOT_ID_RE, GENERIC_USER_ID_RE, QQ_ID_RE
from relic.storage.migrations import Migration, current_schema_version, exec_ddl_statements, run_migrations
from relic.storage.panel import CharacterPanel
from relic.storage.sqlite import SQLitePool

ROOT = Path(__file__).resolve().parents[2]
UNBOUND_ACCOUNT_STATUS = "已解绑账号"


def is_account_unbound(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    return (
        not bool(entry.get("active"))
        and not str(entry.get("self_id") or "").strip()
        and str(entry.get("status") or "") == UNBOUND_ACCOUNT_STATUS
    )


def env_first(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip():
            return val.strip()
    return default


def url_origin(url: str | None) -> tuple[str, str, int | None] | None:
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


def validate_ws_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url.strip())
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme in ("ws", "wss") and bool(parsed.hostname)


def validate_http_url(url: Any) -> bool:
    if not url:
        return True
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url.strip())
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def mask_key(key: str | None) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "****" + key[-4:]


def _mig_v1_initial_registry(db: sqlite3.Connection) -> None:
    exec_ddl_statements(
        db,
        """
        CREATE TABLE IF NOT EXISTS bots(
          bot_id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          self_id TEXT NOT NULL DEFAULT '',
          ws_url TEXT NOT NULL DEFAULT '',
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
    bot_cols = {col[1] for col in db.execute("PRAGMA table_info(bots)").fetchall()}
    if "auto_cards_after" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN auto_cards_after INTEGER")
    if "webui_url" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN webui_url TEXT NOT NULL DEFAULT ''")
    if "webui_token" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN webui_token TEXT NOT NULL DEFAULT ''")
    api_cols = {col[1] for col in db.execute("PRAGMA table_info(api_config)").fetchall()}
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


def _mig_v2_multi_platform_columns(db: sqlite3.Connection) -> None:
    bot_cols = {col[1] for col in db.execute("PRAGMA table_info(bots)").fetchall()}
    if "platform" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN platform TEXT NOT NULL DEFAULT 'onebot_v11'")
    if "platform_config" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN platform_config TEXT NOT NULL DEFAULT '{}'")
    acct_cols = {col[1] for col in db.execute("PRAGMA table_info(bot_accounts)").fetchall()}
    if "platform" not in acct_cols:
        db.execute("ALTER TABLE bot_accounts ADD COLUMN platform TEXT NOT NULL DEFAULT 'onebot_v11'")


def _mig_v3_permanent_platform_bindings_and_config_rev(db: sqlite3.Connection) -> None:
    bot_cols = {col[1] for col in db.execute("PRAGMA table_info(bots)").fetchall()}
    if "config_rev" not in bot_cols:
        db.execute("ALTER TABLE bots ADD COLUMN config_rev INTEGER NOT NULL DEFAULT 1")
    exec_ddl_statements(
        db,
        """
        CREATE TABLE IF NOT EXISTS bot_platforms(
          bot_id TEXT PRIMARY KEY,
          platform TEXT NOT NULL,
          created_at REAL NOT NULL DEFAULT 0
        );
        """
    )
    now = time.time()
    conflict = db.execute(
        """SELECT b.bot_id, b.platform, a.platform
           FROM bots b JOIN bot_accounts a ON LOWER(b.bot_id) = LOWER(a.bot_id)
           WHERE b.platform != '' AND a.platform != '' AND b.platform != a.platform"""
    ).fetchone()
    if conflict:
        raise RuntimeError(
            f"Platform mismatch for bot {conflict[0]}: bots={conflict[1]} vs bot_accounts={conflict[2]}"
        )
    acct_conflict = db.execute(
        """SELECT b.bot_id, b.self_id, a.self_id
           FROM bots b JOIN bot_accounts a ON LOWER(b.bot_id) = LOWER(a.bot_id)
           WHERE b.self_id != '' AND a.self_id != '' AND b.self_id != a.self_id"""
    ).fetchone()
    if acct_conflict:
        raise RuntimeError(
            f"Account mismatch for bot {acct_conflict[0]}: bots={acct_conflict[1]} vs bot_accounts={acct_conflict[2]}"
        )
    db.execute(
        "INSERT OR IGNORE INTO bot_accounts(bot_id, self_id, platform) "
        "SELECT LOWER(bot_id), self_id, COALESCE(NULLIF(platform, ''), 'onebot_v11') "
        "FROM bots WHERE self_id != ''"
    )
    db.execute(
        "INSERT OR IGNORE INTO bot_platforms(bot_id, platform, created_at) "
        "SELECT LOWER(bot_id), COALESCE(NULLIF(platform, ''), 'onebot_v11'), ? FROM bot_accounts",
        (now,),
    )
    db.execute(
        "INSERT OR IGNORE INTO bot_platforms(bot_id, platform, created_at) "
        "SELECT LOWER(bot_id), COALESCE(NULLIF(platform, ''), 'onebot_v11'), ? FROM bots",
        (now,),
    )


REGISTRY_MIGRATIONS = [
    Migration(1, "initial_registry_schema", _mig_v1_initial_registry),
    Migration(2, "multi_platform_columns", _mig_v2_multi_platform_columns),
    Migration(3, "permanent_platform_bindings_and_config_rev", _mig_v3_permanent_platform_bindings_and_config_rev),
]


class RegistryRepo:
    def __init__(self, folder: Path | str, *, platforms: Any = None) -> None:
        self.root = self.folder = Path(folder)
        self._harness_path = self.root / "harness_config.json"
        self._harness_lock = threading.Lock()
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._platforms = platforms
        self.pool = SQLitePool(
            self.folder / "registry.db",
            timeout=5.0,
            busy_timeout_ms=5000,
            row_factory=True,
        )
        with self.pool.connect() as db:
            run_migrations(db, REGISTRY_MIGRATIONS)

    def _get_driver(self, platform_id: str) -> Any:
        if self._platforms is not None:
            return self._platforms.get(platform_id)
        from relic.platforms.registry import get_platform_driver

        return get_platform_driver(platform_id)

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        with self.pool.connect() as conn:
            yield conn

    def schema_version(self) -> int:
        with self.db() as conn:
            return current_schema_version(conn)

    def register(
        self,
        bot_id: str,
        name: str,
        ws_url: str = "",
        *,
        platform: str = "",
        platform_config: dict[str, Any] | None = None,
        http_url: str = "",
        access_token: str = "",
        webui_url: str = "",
        webui_token: str = "",
        self_id: str = "",
        owner: str | None = None,
        clear_owner: bool = False,
        clear_access_token: bool = False,
        clear_webui_token: bool = False,
        expected_config_rev: int | None = None,
    ) -> str:
        if not isinstance(bot_id, str):
            raise ValueError("角色 ID 仅支持 2-48 位字母、数字、下划线或短横线")
        bot_id = bot_id.strip().lower()
        if not BOT_ID_RE.fullmatch(bot_id):
            raise ValueError("角色 ID 仅支持 2-48 位字母、数字、下划线或短横线")

        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT platform, platform_config, owner, self_id,
                          ws_url, http_url, access_token, webui_url, webui_token, config_rev
                   FROM bots WHERE LOWER(bot_id)=?""",
                (bot_id,),
            ).fetchone()
            if expected_config_rev is not None:
                if existing is None or int(existing["config_rev"] or 1) != expected_config_rev:
                    raise RuntimeError("角色连接配置已变更，请刷新后重试")
            perm_plat = db.execute(
                "SELECT platform FROM bot_platforms WHERE bot_id=?",
                (bot_id,),
            ).fetchone()
            prev_acct = db.execute(
                "SELECT self_id, platform FROM bot_accounts WHERE bot_id=?", (bot_id,)
            ).fetchone()

            pinned_platform = (
                (perm_plat["platform"] if perm_plat and perm_plat["platform"] else "")
                or (existing["platform"] if existing and existing["platform"] else "")
                or (prev_acct["platform"] if prev_acct and prev_acct["platform"] else "")
            )
            resolved_platform = (platform or "").strip().lower() or pinned_platform or "onebot_v11"
            if pinned_platform and pinned_platform != resolved_platform:
                raise ValueError(
                    f"角色 {bot_id} 历史已绑定平台 {pinned_platform}，不同平台请新建独立角色 ID"
                )
            driver = self._get_driver(resolved_platform)

            id_re = QQ_ID_RE if resolved_platform == "onebot_v11" else GENERIC_USER_ID_RE
            if owner is not None and owner != "":
                owner = str(owner).strip()
                if not id_re.fullmatch(owner):
                    raise ValueError(
                        "管理员 QQ 号格式不正确"
                        if resolved_platform == "onebot_v11"
                        else "管理员账号 ID 格式不正确"
                    )
            else:
                owner = None
            if self_id:
                self_id = str(self_id).strip()
                if not id_re.fullmatch(self_id):
                    raise ValueError(
                        "机器人 QQ 号格式不正确"
                        if resolved_platform == "onebot_v11"
                        else "机器人账号 ID 格式不正确"
                    )

            name_clean = (name or self_id or bot_id).strip()[:40]
            ws_clean = (ws_url or "").strip()
            http_clean = (http_url or "").strip()
            tok = (access_token or "").strip()
            wui_clean = (webui_url or "").strip()
            wui_tok = (webui_token or "").strip()

            prev_pcfg: dict[str, Any] = {}
            if existing and existing["platform_config"]:
                try:
                    loaded = json.loads(existing["platform_config"])
                    if isinstance(loaded, dict):
                        prev_pcfg = loaded
                except Exception:
                    prev_pcfg = {}

            merged_pcfg = dict(prev_pcfg)
            if isinstance(platform_config, dict):
                for k, v in platform_config.items():
                    if k in ("inbound_secret", "outbound_token", "callback_url") or str(k).startswith("clear_"):
                        continue
                    merged_pcfg[k] = v

            aliases = merged_pcfg.get("mention_aliases", [])
            if not isinstance(aliases, list) or len(aliases) > 32 or not all(
                isinstance(a, str) and a.strip() == a and 0 < len(a) <= 40 and a.isprintable()
                for a in aliases
            ):
                raise ValueError("称呼别名须为最多 32 个非空单行文本，每项不超过 40 字")

            bound_self_id = (existing["self_id"] if existing and existing["self_id"] else "") or (
                prev_acct["self_id"] if prev_acct else ""
            )
            if bound_self_id and self_id and self_id != bound_self_id:
                label = "QQ" if resolved_platform == "onebot_v11" else "账号"
                raise ValueError(
                    f"该角色目录已绑定 {label} {bound_self_id}，切换账号请新建独立角色 ID 以隔离语料"
                )

            # Unified credential & origin-change reuse guards across all platforms
            if resolved_platform == "onebot_v11":
                prev_tok = str(existing["access_token"] if existing else "").strip()
                if clear_access_token or (not ws_clean and not http_clean):
                    final_tok = ""
                elif tok:
                    final_tok = tok
                else:
                    if prev_tok:
                        ws_changed = (
                            not existing
                            or not existing["ws_url"]
                            or url_origin(ws_clean) != url_origin(existing["ws_url"])
                        )
                        http_changed = bool(http_clean) and (
                            not existing
                            or not existing["http_url"]
                            or url_origin(http_clean) != url_origin(existing["http_url"])
                        )
                        if ws_changed or http_changed:
                            raise ValueError(
                                "更换 WebSocket / HTTP 地址时不能复用旧 Access Token，请重新填写"
                            )
                    final_tok = prev_tok

                prev_wui_url = str(existing["webui_url"] if existing else "").strip()
                prev_wui_tok = str(existing["webui_token"] if existing else "").strip()
                final_wui_url = wui_clean or prev_wui_url
                if clear_webui_token or not final_wui_url:
                    final_wui_tok = ""
                elif wui_tok:
                    final_wui_tok = wui_tok
                else:
                    if prev_wui_tok and wui_clean:
                        if not prev_wui_url or url_origin(wui_clean) != url_origin(prev_wui_url):
                            raise ValueError("更换 NapCat WebUI 地址时不能复用旧 Token，请重新填写")
                    final_wui_tok = prev_wui_tok
            else:
                pcfg_in = platform_config if isinstance(platform_config, dict) else {}
                old_cb = str(
                    prev_pcfg.get("callback_url") or (existing["http_url"] if existing else "")
                ).strip()
                if "callback_url" in pcfg_in:
                    new_cb = str(pcfg_in.get("callback_url") or "").strip()
                elif http_clean:
                    new_cb = http_clean
                else:
                    new_cb = old_cb

                clear_in = bool(pcfg_in.get("clear_inbound_secret"))
                provided_in = str(pcfg_in.get("inbound_secret") or "").strip()
                prev_in = str(prev_pcfg.get("inbound_secret") or "").strip()
                merged_pcfg["inbound_secret"] = "" if clear_in else (provided_in or prev_in)

                clear_out = bool(pcfg_in.get("clear_outbound_token")) or clear_access_token
                provided_out_tok = str(pcfg_in.get("outbound_token") or tok).strip()
                prev_out_tok = str(
                    prev_pcfg.get("outbound_token")
                    or (existing["access_token"] if existing else "")
                ).strip()

                if clear_out or not new_cb:
                    final_tok = ""
                elif provided_out_tok:
                    final_tok = provided_out_tok
                else:
                    if prev_out_tok and (
                        not old_cb or url_origin(new_cb) != url_origin(old_cb)
                    ):
                        raise ValueError("更换回调域名/端口时不能复用旧访问令牌，请重新填写")
                    final_tok = prev_out_tok

                merged_pcfg["callback_url"] = new_cb
                merged_pcfg["outbound_token"] = final_tok
                http_clean = new_cb
                final_wui_url = ""
                final_wui_tok = ""

            candidate_entry = {
                "bot_id": bot_id,
                "platform": resolved_platform,
                "ws_url": ws_clean,
                "http_url": http_clean,
                "webui_url": final_wui_url,
                "access_token": final_tok,
                "webui_token": final_wui_tok,
                "platform_config": merged_pcfg,
                "platform_config_dict": merged_pcfg,
            }
            driver.validate_config(candidate_entry)

            final_owner = (
                None
                if clear_owner
                else (owner if owner is not None else (existing["owner"] if existing else None))
            )
            final_self_id = self_id or bound_self_id
            db.execute(
                "INSERT OR IGNORE INTO bot_platforms(bot_id, platform, created_at) VALUES(?,?,?)",
                (bot_id, resolved_platform, time.time()),
            )
            if final_self_id:
                db.execute(
                    "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id, platform) VALUES(?,?,?)",
                    (bot_id, final_self_id, resolved_platform),
                )
            initial_status = (
                "Webhook 就绪" if driver.supports_webhook_ingress and not ws_clean else "连接中"
            )
            if existing:
                next_cfg_rev = int(existing["config_rev"]) + 1
            elif perm_plat is not None:
                # Prevent config_rev ABA reuse when a deleted bot_id is recreated.
                next_cfg_rev = max(2, int(time.time() * 1000))
            else:
                next_cfg_rev = 1
            db.execute(
                """INSERT INTO bots(bot_id, name, platform, platform_config, self_id,
                                    ws_url, http_url, access_token, webui_url, webui_token,
                                    owner, active, status, config_rev)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?)
                   ON CONFLICT(bot_id) DO UPDATE SET
                     name=excluded.name,
                     platform=excluded.platform,
                     platform_config=excluded.platform_config,
                     self_id=CASE WHEN excluded.self_id != '' THEN excluded.self_id ELSE bots.self_id END,
                     ws_url=excluded.ws_url,
                     http_url=excluded.http_url,
                     access_token=excluded.access_token,
                     webui_url=excluded.webui_url,
                     webui_token=excluded.webui_token,
                     owner=excluded.owner,
                     active=1,
                     status=excluded.status,
                     config_rev=bots.config_rev + 1""",
                (
                    bot_id,
                    name_clean,
                    resolved_platform,
                    json.dumps(merged_pcfg, ensure_ascii=False),
                    final_self_id,
                    ws_clean,
                    http_clean,
                    final_tok,
                    final_wui_url,
                    final_wui_tok,
                    final_owner,
                    initial_status,
                    next_cfg_rev,
                ),
            )
        try:
            self.panel(bot_id)
        except Exception:
            if existing is None:
                # Roll back the newly inserted bots row while preserving permanent bindings.
                self.delete_bot(bot_id)
            raise
        return bot_id

    def bind_identity(self, bot_id: str, self_id: str) -> tuple[bool, str]:
        """Atomically verify and bind an account self_id in a single IMMEDIATE transaction."""
        uid = str(self_id or "").strip()
        if not uid:
            return False, ""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT self_id, platform FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
            if not row:
                return False, ""
            acct = db.execute("SELECT self_id FROM bot_accounts WHERE bot_id=?", (bot_id,)).fetchone()
            bound = (row["self_id"] or "") or (acct["self_id"] if acct else "")
            if bound and bound != uid:
                return False, bound
            db.execute("UPDATE bots SET self_id=? WHERE bot_id=?", (uid, bot_id))
            db.execute(
                "INSERT OR REPLACE INTO bot_accounts(bot_id, self_id, platform) VALUES(?,?,?)",
                (bot_id, uid, row["platform"] or "onebot_v11"),
            )
            return True, uid

    def update_identity(self, bot_id: str, self_id: str, name: str | None = None) -> None:
        uid = str(self_id or "").strip()
        if uid:
            ok, bound = self.bind_identity(bot_id, uid)
            if not ok:
                raise ValueError(f"账号不匹配（已绑定 {bound}，收到 {uid}）")
        if name:
            with self.db() as db:
                db.execute(
                    "UPDATE bots SET name=? WHERE bot_id=?",
                    (str(name)[:40], bot_id),
                )

    def get_bound_account(self, bot_id: str) -> str:
        with self.db() as db:
            row = db.execute(
                "SELECT self_id FROM bot_accounts WHERE bot_id=?", (bot_id,)
            ).fetchone()
        return str(row["self_id"]) if row else ""

    def get_bound_platform(self, bot_id: str) -> str:
        with self.db() as db:
            row = db.execute(
                "SELECT platform FROM bot_platforms WHERE bot_id=?", (bot_id.strip().lower(),)
            ).fetchone()
        return str(row["platform"]) if row else ""

    def unbind_account(self, bot_id: str, *, expected_self_id: str = "") -> dict[str, Any]:
        """Atomically detach the bound account from an existing character while preserving platform lock."""
        bid = (bot_id or "").strip().lower()
        expected = str(expected_self_id or "").strip()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT bot_id, platform, self_id, config_rev FROM bots WHERE LOWER(bot_id)=?",
                (bid,),
            ).fetchone()
            if not row:
                raise KeyError(bid)
            acct = db.execute(
                "SELECT self_id FROM bot_accounts WHERE LOWER(bot_id)=?",
                (bid,),
            ).fetchone()
            bound = (row["self_id"] or "") or (acct["self_id"] if acct else "")
            if expected and bound != expected:
                raise RuntimeError("绑定账号已变更，请刷新后重试")
            if not bound:
                raise ValueError("当前角色尚未绑定账号")
            db.execute("DELETE FROM bot_accounts WHERE LOWER(bot_id)=?", (bid,))
            next_rev = int(row["config_rev"] or 1) + 1
            db.execute(
                """UPDATE bots
                   SET self_id='', active=0, status=?, config_rev=?
                   WHERE LOWER(bot_id)=?""",
                (UNBOUND_ACCOUNT_STATUS, next_rev, bid),
            )
        return {
            "bot_id": str(row["bot_id"]),
            "platform": str(row["platform"] or "onebot_v11"),
            "previous_self_id": str(bound),
            "config_rev": next_rev,
        }

    def delete_bot(self, bot_id: str) -> bool:
        with self.db() as db:
            return db.execute("DELETE FROM bots WHERE bot_id=?", (bot_id,)).rowcount == 1

    def get(self, bot_id: str) -> dict[str, Any] | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            loaded = json.loads(d.get("platform_config") or "{}")
            d["platform_config_dict"] = loaded if isinstance(loaded, dict) else {}
        except Exception:
            d["platform_config_dict"] = {}
        d["platform"] = d.get("platform") or "onebot_v11"
        d["config_rev"] = int(d.get("config_rev") or 1)
        return d

    def set_active(self, bot_id: str, enabled: bool, status: str | None = None) -> None:
        with self.db() as db:
            db.execute(
                "UPDATE bots SET active=?, status=? WHERE bot_id=?",
                (int(bool(enabled)), status or ("连接中" if enabled else "已停止"), bot_id),
            )

    def status(self, bot_id: str, status: str) -> None:
        with self.db() as db:
            db.execute("UPDATE bots SET status=? WHERE bot_id=? AND active=1", (status, bot_id))

    def update_webui(
        self,
        bot_id: str,
        webui_url: str,
        webui_token: str | None = None,
        *,
        clear_token: bool = False,
    ) -> dict[str, Any]:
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
                "UPDATE bots SET webui_url=?, webui_token=?, config_rev=config_rev+1 WHERE bot_id=?",
                (wui_clean, final_tok, bot_id),
            )
        return {"webui_url": wui_clean, "has_webui_token": bool(final_tok)}

    def reserved_local_ports(self, *, exclude_bot_id: str = "") -> set[int]:
        """Collect all local loopback ports already assigned to other bots in the registry."""
        ports: set[int] = set()
        with self.db() as db:
            rows = db.execute("SELECT bot_id, ws_url, http_url, webui_url FROM bots").fetchall()
        for r in rows:
            if exclude_bot_id and str(r["bot_id"]).lower() == exclude_bot_id.lower():
                continue
            for col in ("ws_url", "http_url", "webui_url"):
                raw = str(r[col] or "").strip()
                if not raw:
                    continue
                parsed = urlparse(raw)
                host = (parsed.hostname or "").lower()
                if host in ("127.0.0.1", "localhost", "::1") and parsed.port:
                    ports.add(int(parsed.port))
        return ports

    def sync_napcat_endpoints(
        self,
        bot_id: str,
        *,
        webui_url: str = "",
        webui_token: str = "",
        ws_url: str = "",
        http_url: str = "",
        access_token: str = "",
    ) -> dict[str, Any]:
        """Auto-bind provisioned local NapCat WebUI/WS/HTTP endpoints and tokens when missing or updated."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT ws_url, http_url, webui_url, webui_token, access_token FROM bots WHERE bot_id=?",
                (bot_id,),
            ).fetchone()
            if not row:
                raise KeyError(bot_id)
            new_ws = str(row["ws_url"] or "").strip() or ws_url.strip()
            new_http = str(row["http_url"] or "").strip() or http_url.strip()
            new_wui = webui_url.strip() or str(row["webui_url"] or "").strip()
            new_wui_tok = webui_token.strip() or str(row["webui_token"] or "").strip()
            new_acc_tok = str(row["access_token"] or "").strip() or access_token.strip()
            changed = (
                new_ws != row["ws_url"]
                or new_http != row["http_url"]
                or new_wui != row["webui_url"]
                or new_wui_tok != row["webui_token"]
                or new_acc_tok != row["access_token"]
            )
            if changed:
                db.execute(
                    """UPDATE bots
                       SET ws_url=?, http_url=?, webui_url=?, webui_token=?, access_token=?, config_rev=config_rev+1
                       WHERE bot_id=?""",
                    (new_ws, new_http, new_wui, new_wui_tok, new_acc_tok, bot_id),
                )
        return {
            "ws_url": new_ws,
            "http_url": new_http,
            "webui_url": new_wui,
            "has_webui_token": bool(new_wui_tok),
            "has_token": bool(new_acc_tok),
        }

    @staticmethod
    def public_platform_config(pcfg: dict[str, Any]) -> dict[str, Any]:
        return {
            "mention_aliases": pcfg.get("mention_aliases", []),
            "callback_url": str(pcfg.get("callback_url") or ""),
            "has_inbound_secret": bool(pcfg.get("inbound_secret")),
            "has_outbound_token": bool(pcfg.get("outbound_token")),
        }

    def cards(self) -> list[dict[str, Any]]:
        with self.db() as db:
            rows = db.execute(
                """SELECT bot_id, name, platform, platform_config, self_id,
                          ws_url, http_url, webui_url, owner, active, status, config_rev,
                          access_token != '' AS has_token,
                          webui_token != '' AS has_webui_token,
                          auto_cards_after IS NOT NULL AS auto_cards
                   FROM bots ORDER BY rowid DESC"""
            ).fetchall()
        cards: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            raw_pcfg = item.pop("platform_config", "{}")
            try:
                pcfg = json.loads(raw_pcfg or "{}")
            except Exception:
                pcfg = {}
            item["platform"] = item.get("platform") or "onebot_v11"
            item["platform_config"] = self.public_platform_config(pcfg)
            item["config_rev"] = int(item.get("config_rev") or 1)
            item["account_unbound"] = is_account_unbound(item)
            item["has_token"] = bool(item["has_token"])
            item["has_webui_token"] = bool(item["has_webui_token"])
            item["auto_cards"] = bool(item["auto_cards"])
            cards.append(item)
        return cards

    def panel(self, bot_id: str) -> CharacterPanel:
        entry = self.get(bot_id)
        if not entry:
            raise KeyError(bot_id)
        return CharacterPanel(self.folder / bot_id, platform=entry["platform"])

    def set_auto_cards(self, bot_id: str, enabled: bool) -> None:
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

    def auto_card_bots(self) -> list[tuple[str, int]]:
        with self.db() as db:
            return [
                (str(r[0]), int(r[1]))
                for r in db.execute(
                    """SELECT bot_id, auto_cards_after FROM bots
                       WHERE active=1 AND auto_cards_after IS NOT NULL"""
                ).fetchall()
            ]

    @staticmethod
    def _env_api_config() -> dict[str, str]:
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

    def get_harness_config(self) -> dict[str, Any]:
        try:
            raw = self._harness_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return harness_from_env(os.environ)
        data = json.loads(raw)
        return migrate_legacy_harness_config(data)

    def save_harness_config(self, values: dict[str, Any]) -> dict[str, Any]:
        cfg = validate_harness_config(values)
        with self._harness_lock:
            current = self.get_harness_config()["rev"]
            if "rev" in values and cfg["rev"] != current:
                raise RuntimeError("Harness 配置已变更，请刷新再改")
            rev = current + 1
            data = {**cfg, "source": "panel", "rev": rev}
            fd, name = tempfile.mkstemp(dir=self.root, prefix=".harness-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                    os.fchmod(tmp.fileno(), 0o600)
                    json.dump(data, tmp, ensure_ascii=False)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(name, self._harness_path)
            finally:
                Path(name).unlink(missing_ok=True)
            return data

    def reset_harness_config(self) -> dict[str, Any]:
        with self._harness_lock:
            self._harness_path.unlink(missing_ok=True)
            return self.get_harness_config()

    def get_api_config(self) -> dict[str, Any]:
        return {**self._api_settings(), "harness": self.get_harness_config()}

    def _api_settings(self) -> dict[str, Any]:
        with self.db() as db:
            row = db.execute("SELECT * FROM api_config WHERE id=1").fetchone()
        if row and row["configured"]:
            return {
                "rev": int(row["rev"]),
                "base_url": (row["base_url"] or "").strip(),
                "api_key": (row["api_key"] or "").strip(),
                "chat_model": (row["chat_model"] or "").strip(),
                "vision_model": (row["vision_model"] or "").strip(),
                "embedding_model": (row["embedding_model"] or "").strip(),
                "source": "panel",
            }
        return {"rev": int(row["rev"]) if row else 1, **self._env_api_config(), "source": "env"}

    def api_config_public(self) -> dict[str, Any]:
        cfg = self.get_api_config()
        return {
            "rev": cfg["rev"],
            "harness": {
                **{key: cfg["harness"][key] for key in ("source", "rev", "version")},
                "enabled": any(h["enabled"] for h in cfg["harness"]["harnesses"]),
            },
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
        self,
        base_url: str,
        api_key: str | None,
        chat_model: str,
        vision_model: str,
        embedding_model: str | None = None,
        *,
        clear_key: bool = False,
    ) -> dict[str, Any]:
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
            prev_base = (row["base_url"] or "").strip() if row["configured"] else env_cfg["base_url"]
            prev_key = (row["api_key"] or "").strip() if row["configured"] else env_cfg["api_key"]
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


Registry = RegistryRepo
