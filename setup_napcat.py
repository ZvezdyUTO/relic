#!/usr/bin/env python3
"""Prepare an isolated NapCat runtime directory and pre-provision the primary bot in registry.db."""

import json
import os
import secrets
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
INSTANCE_DIR = DATA_DIR / "napcat-instance"
NAPCAT_HOME = INSTANCE_DIR / "home"
NAPCAT_WORKDIR = INSTANCE_DIR / "workdir"
CONFIG_DIR = NAPCAT_WORKDIR / "config"

WEBUI_PORT = int(os.getenv("TUNER_NAPCAT_WEBUI_PORT", "6199"))
WS_PORT = int(os.getenv("TUNER_NAPCAT_WS_PORT", "18786"))
HTTP_PORT = int(os.getenv("TUNER_NAPCAT_HTTP_PORT", "18787"))
DEFAULT_BOT_ID = os.getenv("TUNER_NAPCAT_BOT_ID", "qq_main").strip().lower()
DEFAULT_BOT_NAME = os.getenv("TUNER_NAPCAT_BOT_NAME", "QQ 模仿机器人").strip()


def _write_json_0600(path: Path, data: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def ensure_napcat_instance():
    os.umask(0o077)
    (NAPCAT_HOME / ".config" / "QQ").mkdir(mode=0o700, parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    (NAPCAT_WORKDIR / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    (NAPCAT_WORKDIR / "cache").mkdir(mode=0o700, parents=True, exist_ok=True)

    webui_path = CONFIG_DIR / "webui.json"
    if webui_path.exists():
        webui = json.loads(webui_path.read_text(encoding="utf-8"))
        webui_token = str(webui.get("token") or "") or secrets.token_urlsafe(24)
        webui["host"] = "127.0.0.1"
        webui["port"] = WEBUI_PORT
        webui["token"] = webui_token
        webui["disableWebUI"] = False
    else:
        webui_token = secrets.token_urlsafe(24)
        webui = {
            "host": "127.0.0.1",
            "port": WEBUI_PORT,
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

    onebot_path = CONFIG_DIR / "onebot11.json"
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
                    "name": "qq-bot-tuner-http",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": HTTP_PORT,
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
                    "name": "qq-bot-tuner-ws",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": WS_PORT,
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

    napcat_cfg = CONFIG_DIR / "napcat.json"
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
        "webui_url": f"http://127.0.0.1:{WEBUI_PORT}",
        "webui_token": webui_token,
        "ws_url": f"ws://127.0.0.1:{WS_PORT}",
        "http_url": f"http://127.0.0.1:{HTTP_PORT}",
        "access_token": onebot_token,
    }


def provision_bot(conn_info: dict, *, mount_offline_corpus: str = "", default_live_reply: bool = False):
    sys.path.insert(0, str(ROOT))
    from panel_store import Panel
    from registry import Registry

    reg = Registry(DATA_DIR)
    bot_dir = DATA_DIR / DEFAULT_BOT_ID
    bot_panel_db = bot_dir / "panel.db"

    # Optionally copy an isolated offline corpus database BEFORE Panel() initializes if bot has no corpus yet.
    if mount_offline_corpus:
        src = Path(mount_offline_corpus)
        if src.is_file():
            bot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            need_copy = not bot_panel_db.exists()
            if not need_copy:
                try:
                    with sqlite3.connect(bot_panel_db) as check_db:
                        cnt = check_db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
                        need_copy = cnt == 0
                except Exception:
                    need_copy = False
            if need_copy:
                # Copy safely via sqlite backup API so WAL state is clean and source file is never touched.
                with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as src_db:
                    with sqlite3.connect(bot_panel_db) as dst_db:
                        src_db.backup(dst_db)
                os.chmod(bot_panel_db, 0o600)

    reg.register(
        DEFAULT_BOT_ID,
        DEFAULT_BOT_NAME,
        "ws_client",
        conn_info["ws_url"],
        http_url=conn_info["http_url"],
        access_token=conn_info["access_token"],
        webui_url=conn_info["webui_url"],
        webui_token=conn_info["webui_token"],
    )

    store = Panel(bot_dir)
    rev, state = store.state()
    if state.get("live_reply") != default_live_reply:
        state["live_reply"] = bool(default_live_reply)
        store.save(rev, state)

    corpus_info = store.list_batches()
    return {
        "bot_id": DEFAULT_BOT_ID,
        "name": DEFAULT_BOT_NAME,
        "live_reply": bool(default_live_reply),
        "corpus_total": corpus_info.get("total_pairs", 0),
        "batches": len(corpus_info["batches"]),
        "webui_url": conn_info["webui_url"],
        "ws_url": conn_info["ws_url"],
        "http_url": conn_info["http_url"],
    }


if __name__ == "__main__":
    info = ensure_napcat_instance()
    if "--provision" in sys.argv:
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
                    "webui_url": info["webui_url"],
                    "ws_url": info["ws_url"],
                    "http_url": info["http_url"],
                    "workdir": str(NAPCAT_WORKDIR),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
