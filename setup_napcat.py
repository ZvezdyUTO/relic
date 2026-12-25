#!/usr/bin/env python3
"""Prepare an isolated per-character NapCat runtime directory and optional bot provisioning."""

import json
import os
import re
import secrets
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")


def _env(relic_key, legacy_key, default):
    val = os.getenv(relic_key)
    if val is not None and val.strip():
        return val.strip()
    val = os.getenv(legacy_key)
    if val is not None and val.strip():
        return val.strip()
    return default


def instance_paths(bot_id: str, data_dir: Path = DATA_DIR):
    """Isolate NapCat runtime dirs per character (preserving data/napcat-instance for qq_main)."""
    clean_id = (bot_id or "qq_main").strip().lower()
    if not BOT_ID_RE.fullmatch(clean_id):
        raise ValueError("无效的角色 ID")
    inst = (data_dir / "napcat-instance") if clean_id == "qq_main" else (data_dir / "napcat-instances" / clean_id)
    home = inst / "home"
    workdir = inst / "workdir"
    return inst, home, workdir, workdir / "config"


WEBUI_PORT = int(_env("RELIC_NAPCAT_WEBUI_PORT", "TUNER_NAPCAT_WEBUI_PORT", "6199"))
WS_PORT = int(_env("RELIC_NAPCAT_WS_PORT", "TUNER_NAPCAT_WS_PORT", "18786"))
HTTP_PORT = int(_env("RELIC_NAPCAT_HTTP_PORT", "TUNER_NAPCAT_HTTP_PORT", "18787"))
DEFAULT_BOT_ID = _env("RELIC_NAPCAT_BOT_ID", "TUNER_NAPCAT_BOT_ID", "qq_main").lower()
DEFAULT_BOT_NAME = _env("RELIC_NAPCAT_BOT_NAME", "TUNER_NAPCAT_BOT_NAME", "Relic 角色")


def _write_json_0600(path: Path, data: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def ensure_napcat_instance(
    *,
    bot_id: str = DEFAULT_BOT_ID,
    webui_port: int = WEBUI_PORT,
    ws_port: int = WS_PORT,
    http_port: int = HTTP_PORT,
    data_dir: Path = DATA_DIR,
):
    os.umask(0o077)
    inst_dir, napcat_home, napcat_workdir, config_dir = instance_paths(bot_id, data_dir=data_dir)
    (napcat_home / ".config" / "QQ").mkdir(mode=0o700, parents=True, exist_ok=True)
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (napcat_workdir / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    (napcat_workdir / "cache").mkdir(mode=0o700, parents=True, exist_ok=True)

    webui_path = config_dir / "webui.json"
    if webui_path.exists():
        webui = json.loads(webui_path.read_text(encoding="utf-8"))
        webui_token = str(webui.get("token") or "") or secrets.token_urlsafe(24)
        webui["host"] = "127.0.0.1"
        webui["port"] = webui_port
        webui["token"] = webui_token
        webui["disableWebUI"] = False
    else:
        webui_token = secrets.token_urlsafe(24)
        webui = {
            "host": "127.0.0.1",
            "port": webui_port,
            "token": webui_token,
            "autoLoginAccount": "",
            "disableWebUI": False,
            "loginRate": 10,
            "accessControlMode": "none",
            "ipWhitelist": [],
            "ipBlacklist": [],
            "enableXForwardedFor": False,
            "enable2FA": False,
            "totpSecret": "",
        }
    _write_json_0600(webui_path, webui)

    onebot_path = config_dir / "onebot11.json"
    onebot_token = ""
    if onebot_path.exists():
        try:
            existing_ob = json.loads(onebot_path.read_text(encoding="utf-8"))
            for ws in existing_ob.get("network", {}).get("websocketServers", []):
                if ws.get("token"):
                    onebot_token = str(ws["token"])
                    break
        except Exception:
            pass
    if not onebot_token:
        onebot_token = secrets.token_urlsafe(32)

    onebot = {
        "network": {
            "httpServers": [
                {
                    "name": f"relic-{bot_id}-http",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": http_port,
                    "enableCors": False,
                    "enableWebsocket": False,
                    "messagePostFormat": "array",
                    "token": onebot_token,
                    "debug": False,
                }
            ],
            "httpSseServers": [],
            "httpClients": [],
            "websocketClients": [],
            "websocketServers": [
                {
                    "name": f"relic-{bot_id}-ws",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": ws_port,
                    "messagePostFormat": "array",
                    "reportSelfMessage": False,
                    "token": onebot_token,
                    "enableForcePushEvent": True,
                    "debug": False,
                    "heartInterval": 30000,
                }
            ],
            "plugins": [],
        },
        "musicSignUrl": "",
        "enableLocalFile2Url": False,
        "parseMultMsg": False,
        "imageDownloadProxy": "",
    }
    _write_json_0600(onebot_path, onebot)

    napcat_cfg = config_dir / "napcat.json"
    if not napcat_cfg.exists():
        _write_json_0600(
            napcat_cfg,
            {
                "fileLog": False,
                "consoleLog": True,
                "fileLogLevel": "info",
                "consoleLogLevel": "info",
                "packetBackend": "auto",
                "packetServer": "",
                "o3HookMode": 1,
                "autoTimeSync": True,
                "bypass": {
                    "hook": False,
                    "window": False,
                    "module": False,
                    "process": False,
                    "container": False,
                    "js": False,
                },
            },
        )

    return {
        "bot_id": bot_id,
        "instance_dir": str(inst_dir),
        "workdir": str(napcat_workdir),
        "webui_url": f"http://127.0.0.1:{webui_port}",
        "webui_token": webui_token,
        "ws_url": f"ws://127.0.0.1:{ws_port}",
        "http_url": f"http://127.0.0.1:{http_port}",
        "access_token": onebot_token,
    }


def _copy_corpus_tables_only(src_path: Path, dst_panel):
    """Copy only corpus/cards/vectors/persona_memory from an offline DB without touching settings/rooms."""
    with sqlite3.connect(f"file:{src_path}?mode=ro", uri=True) as src_db:
        batches = src_db.execute(
            "SELECT id, name, source_format, target_speaker, pair_count, created_at FROM corpus_batches"
        ).fetchall()
        rows = src_db.execute(
            "SELECT id, batch_id, trigger_text, reply_text, speaker, ts FROM corpus ORDER BY id"
        ).fetchall()
        cards = src_db.execute(
            "SELECT corpus_id, intents, emotions, topics, synthetic_triggers, enriched_at FROM corpus_cards"
        ).fetchall()
        vectors = src_db.execute(
            "SELECT corpus_id, model, dim, vec FROM corpus_vectors"
        ).fetchall()
        mem = src_db.execute(
            """SELECT summary, traits, style, interests, catchphrases,
                      sample_count, corpus_total, model, updated_at
               FROM persona_memory WHERE id=1"""
        ).fetchone()

    with dst_panel.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0] > 0:
            return False
        if batches:
            db.executemany(
                "INSERT OR IGNORE INTO corpus_batches VALUES(?,?,?,?,?,?)", batches
            )
        if rows:
            db.executemany(
                "INSERT OR IGNORE INTO corpus(id, batch_id, trigger_text, reply_text, speaker, ts) VALUES(?,?,?,?,?,?)",
                rows,
            )
        if cards:
            db.executemany(
                "INSERT OR IGNORE INTO corpus_cards VALUES(?,?,?,?,?,?)", cards
            )
        if vectors:
            db.executemany(
                "INSERT OR IGNORE INTO corpus_vectors VALUES(?,?,?,?)", vectors
            )
        if mem:
            db.execute(
                """INSERT OR REPLACE INTO persona_memory(
                     id, summary, traits, style, interests, catchphrases,
                     sample_count, corpus_total, model, updated_at
                   ) VALUES(1,?,?,?,?,?,?,?,?,?)""",
                mem,
            )
        dst_panel._rebuild_terms(db)
    dst_panel.cache = None
    return True


def provision_bot(
    conn_info: dict,
    *,
    bot_id: str = DEFAULT_BOT_ID,
    bot_name: str = DEFAULT_BOT_NAME,
    data_dir: Path = DATA_DIR,
    mount_offline_corpus: str = "",
    default_live_reply: bool | None = None,
):
    sys.path.insert(0, str(ROOT))
    from panel_store import Panel
    from registry import Registry

    existed_before = (data_dir / bot_id / "panel.db").exists()
    reg = Registry(data_dir)
    reg.register(
        bot_id,
        bot_name,
        conn_info["ws_url"],
        http_url=conn_info["http_url"],
        access_token=conn_info["access_token"],
        webui_url=conn_info["webui_url"],
        webui_token=conn_info["webui_token"],
    )

    store = Panel(data_dir / bot_id)
    if mount_offline_corpus:
        src = Path(mount_offline_corpus)
        if src.is_file():
            _copy_corpus_tables_only(src, store)

    rev, state = store.state()
    if default_live_reply is not None and not existed_before:
        if state.get("live_reply") != bool(default_live_reply):
            state["live_reply"] = bool(default_live_reply)
            store.save(rev, state)

    corpus_info = store.list_batches()
    return {
        "bot_id": bot_id,
        "name": bot_name,
        "live_reply": bool(state.get("live_reply", False)),
        "corpus_total": corpus_info.get("total_pairs", 0),
        "batches": len(corpus_info["batches"]),
        "instance_dir": conn_info["instance_dir"],
        "webui_url": conn_info["webui_url"],
        "ws_url": conn_info["ws_url"],
        "http_url": conn_info["http_url"],
    }


if __name__ == "__main__":
    info = ensure_napcat_instance()
    if "--print-dir" in sys.argv:
        print(info["instance_dir"])
    elif "--provision" in sys.argv:
        src_arg = ""
        for idx, arg in enumerate(sys.argv):
            if arg == "--mount-corpus" and idx + 1 < len(sys.argv):
                src_arg = sys.argv[idx + 1]
        summary = provision_bot(info, mount_offline_corpus=src_arg, default_live_reply=False)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            json.dumps(
                {
                    "bot_id": info["bot_id"],
                    "instance_dir": info["instance_dir"],
                    "webui_url": info["webui_url"],
                    "ws_url": info["ws_url"],
                    "http_url": info["http_url"],
                    "workdir": info["workdir"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
