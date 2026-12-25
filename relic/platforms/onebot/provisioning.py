"""Isolated per-character NapCat runtime directory and offline corpus mount provisioning."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from relic.domain.settings import BOT_ID_RE
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import ROOT, RegistryRepo

DATA_DIR = ROOT / "data"


def _env(relic_key: str, legacy_key: str, default: str) -> str:
    val = os.getenv(relic_key)
    if val is not None and val.strip():
        return val.strip()
    val = os.getenv(legacy_key)
    if val is not None and val.strip():
        return val.strip()
    return default


def normalize_bot_id(bot_id: str | None = None) -> str:
    clean_id = (bot_id or _env("RELIC_NAPCAT_BOT_ID", "TUNER_NAPCAT_BOT_ID", "qq_main")).strip().lower()
    if not BOT_ID_RE.fullmatch(clean_id):
        raise ValueError("无效的角色 ID")
    return clean_id


def default_napcat_ports() -> tuple[int, int, int]:
    return (
        int(_env("RELIC_NAPCAT_WEBUI_PORT", "TUNER_NAPCAT_WEBUI_PORT", "6199")),
        int(_env("RELIC_NAPCAT_WS_PORT", "TUNER_NAPCAT_WS_PORT", "18786")),
        int(_env("RELIC_NAPCAT_HTTP_PORT", "TUNER_NAPCAT_HTTP_PORT", "18787")),
    )


def instance_paths(bot_id: str | None = None, data_dir: Path = DATA_DIR) -> tuple[Path, Path, Path, Path]:
    """Isolate NapCat runtime dirs per character (preserving data/napcat-instance for qq_main)."""
    clean_id = normalize_bot_id(bot_id)
    inst = (
        (data_dir / "napcat-instance")
        if clean_id == "qq_main"
        else (data_dir / "napcat-instances" / clean_id)
    )
    home = inst / "home"
    workdir = inst / "workdir"
    return inst, home, workdir, workdir / "config"


WEBUI_PORT, WS_PORT, HTTP_PORT = default_napcat_ports()
DEFAULT_BOT_ID = normalize_bot_id()
DEFAULT_BOT_NAME = _env("RELIC_NAPCAT_BOT_NAME", "TUNER_NAPCAT_BOT_NAME", "Relic 角色")


def _write_json_0600(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def ensure_napcat_instance(
    *,
    bot_id: str | None = None,
    webui_port: int | None = None,
    ws_port: int | None = None,
    http_port: int | None = None,
    data_dir: Path = DATA_DIR,
) -> dict[str, Any]:
    os.umask(0o077)
    clean_id = normalize_bot_id(bot_id)
    d_wui, d_ws, d_http = default_napcat_ports()
    wui_p = int(webui_port) if webui_port is not None else d_wui
    ws_p = int(ws_port) if ws_port is not None else d_ws
    http_p = int(http_port) if http_port is not None else d_http

    inst_dir, napcat_home, napcat_workdir, config_dir = instance_paths(clean_id, data_dir=data_dir)
    (napcat_home / ".config" / "QQ").mkdir(mode=0o700, parents=True, exist_ok=True)
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (napcat_workdir / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    (napcat_workdir / "cache").mkdir(mode=0o700, parents=True, exist_ok=True)

    webui_path = config_dir / "webui.json"
    if webui_path.exists():
        webui = json.loads(webui_path.read_text(encoding="utf-8"))
        webui_token = str(webui.get("token") or "") or secrets.token_urlsafe(24)
        webui["host"] = "127.0.0.1"
        webui["port"] = wui_p
        webui["token"] = webui_token
        webui["disableWebUI"] = False
    else:
        webui_token = secrets.token_urlsafe(24)
        webui = {
            "host": "127.0.0.1",
            "port": wui_p,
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
                    "name": f"relic-{clean_id}-http",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": http_p,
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
                    "name": f"relic-{clean_id}-ws",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": ws_p,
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
        "bot_id": clean_id,
        "instance_dir": str(inst_dir),
        "workdir": str(napcat_workdir),
        "webui_port": wui_p,
        "webui_url": f"http://127.0.0.1:{wui_p}",
        "webui_token": webui_token,
        "ws_url": f"ws://127.0.0.1:{ws_p}",
        "http_url": f"http://127.0.0.1:{http_p}",
        "access_token": onebot_token,
    }


def copy_corpus_tables_only(src_path: Path, dst_panel: CharacterPanel) -> bool:
    """Copy only corpus/cards/vectors/persona_memory from an offline DB without touching settings/rooms."""
    with closing(sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)) as src_db:
        src_db.execute("BEGIN")
        try:
            tables = {
                r[0]
                for r in src_db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            batches = (
                src_db.execute(
                    "SELECT id, name, source_format, target_speaker, pair_count, created_at FROM corpus_batches"
                ).fetchall()
                if "corpus_batches" in tables
                else []
            )
            rows = (
                src_db.execute(
                    "SELECT id, batch_id, trigger_text, reply_text, speaker, ts FROM corpus ORDER BY id"
                ).fetchall()
                if "corpus" in tables
                else []
            )
            cards = (
                src_db.execute(
                    "SELECT corpus_id, intents, emotions, topics, synthetic_triggers, enriched_at FROM corpus_cards"
                ).fetchall()
                if "corpus_cards" in tables
                else []
            )
            vectors = (
                src_db.execute(
                    "SELECT corpus_id, model, dim, vec FROM corpus_vectors"
                ).fetchall()
                if "corpus_vectors" in tables
                else []
            )
            mem = (
                src_db.execute(
                    """SELECT summary, traits, style, interests, catchphrases,
                              sample_count, corpus_total, model, updated_at
                       FROM persona_memory WHERE id=1"""
                ).fetchone()
                if "persona_memory" in tables
                else None
            )
        finally:
            if src_db.in_transaction:
                src_db.rollback()

    with dst_panel.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0] > 0:
            return False
        if batches:
            db.executemany("INSERT OR IGNORE INTO corpus_batches VALUES(?,?,?,?,?,?)", batches)
        if rows:
            db.executemany(
                "INSERT OR IGNORE INTO corpus(id, batch_id, trigger_text, reply_text, speaker, ts) VALUES(?,?,?,?,?,?)",
                rows,
            )
        if cards:
            db.executemany("INSERT OR IGNORE INTO corpus_cards VALUES(?,?,?,?,?,?)", cards)
        if vectors:
            db.executemany("INSERT OR IGNORE INTO corpus_vectors VALUES(?,?,?,?)", vectors)
        if mem:
            db.execute(
                """INSERT OR REPLACE INTO persona_memory(
                     id, summary, traits, style, interests, catchphrases,
                     sample_count, corpus_total, model, updated_at
                   ) VALUES(1,?,?,?,?,?,?,?,?,?)""",
                mem,
            )
        dst_panel._rebuild_terms(db)
    if mem:
        dst_panel.persona.sync_markdown_mirror()
    dst_panel.cache = None
    dst_panel.corpus.invalidate_caches()
    return True


def provision_bot(
    conn_info: dict[str, Any],
    *,
    bot_id: str | None = None,
    bot_name: str | None = None,
    data_dir: Path = DATA_DIR,
    mount_offline_corpus: str = "",
    default_live_reply: bool | None = None,
) -> dict[str, Any]:
    clean_id = normalize_bot_id(bot_id or conn_info.get("bot_id"))
    resolved_name = (
        bot_name
        or _env("RELIC_NAPCAT_BOT_NAME", "TUNER_NAPCAT_BOT_NAME", "Relic 角色")
    ).strip()
    existed_before = (data_dir / clean_id / "panel.db").exists()
    reg = RegistryRepo(data_dir)
    reg.register(
        clean_id,
        resolved_name,
        conn_info["ws_url"],
        platform="onebot_v11",
        http_url=conn_info["http_url"],
        access_token=conn_info["access_token"],
        webui_url=conn_info["webui_url"],
        webui_token=conn_info["webui_token"],
    )

    store = CharacterPanel(data_dir / clean_id, platform="onebot_v11")
    corpus_mounted = False
    mount_status = "not_requested"
    if mount_offline_corpus:
        src = Path(mount_offline_corpus)
        if src.is_file():
            corpus_mounted = copy_corpus_tables_only(src, store)
            mount_status = "mounted" if corpus_mounted else "skipped_non_empty_destination"
        else:
            mount_status = "source_not_found"

    rev, state = store.state()
    if default_live_reply is not None and not existed_before:
        if state.get("live_reply") != bool(default_live_reply):
            state["live_reply"] = bool(default_live_reply)
            store.save(rev, state)

    corpus_info = store.list_batches()
    return {
        "bot_id": clean_id,
        "name": resolved_name,
        "live_reply": bool(state.get("live_reply", False)),
        "corpus_mounted": corpus_mounted,
        "corpus_mount_status": mount_status,
        "corpus_total": corpus_info.get("total_pairs", 0),
        "batches": len(corpus_info["batches"]),
        "instance_dir": conn_info["instance_dir"],
        "webui_url": conn_info["webui_url"],
        "ws_url": conn_info["ws_url"],
        "http_url": conn_info["http_url"],
    }


def add_provision_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--bot-id", default="", help="目标角色 ID（默认读取 RELIC_NAPCAT_BOT_ID 或 qq_main）")
    parser.add_argument("--bot-name", default="", help="角色显示名称")
    parser.add_argument("--webui-port", type=int, default=None, help="NapCat WebUI 端口")
    parser.add_argument("--ws-port", type=int, default=None, help="OneBot 正向 WebSocket 端口")
    parser.add_argument("--http-port", type=int, default=None, help="OneBot HTTP 端口")
    parser.add_argument("--data-dir", default="", help="数据根目录（默认 ./data）")
    parser.add_argument("--print-dir", action="store_true", help="只读输出该角色隔离实例目录路径，不落盘写入")
    parser.add_argument("--print-launch-env", action="store_true", help="初始化实例并输出启动所需目录与端口 JSON")
    parser.add_argument("--provision", action="store_true", help="初始化 NapCat 实例并在 Registry 中注册角色")
    parser.add_argument("--mount-corpus", default="", help="挂载离线语料库 panel.db 文件路径")
    return parser


def run_provision_from_ns(ns: argparse.Namespace) -> None:
    load_dotenv(ROOT / ".env", interpolate=False)
    data_dir = Path(ns.data_dir) if getattr(ns, "data_dir", "") else DATA_DIR
    clean_id = normalize_bot_id(getattr(ns, "bot_id", "") or None)

    if getattr(ns, "print_dir", False):
        inst_dir, _, _, _ = instance_paths(clean_id, data_dir=data_dir)
        print(str(inst_dir))
        return

    info = ensure_napcat_instance(
        bot_id=clean_id,
        webui_port=getattr(ns, "webui_port", None),
        ws_port=getattr(ns, "ws_port", None),
        http_port=getattr(ns, "http_port", None),
        data_dir=data_dir,
    )
    if getattr(ns, "print_launch_env", False):
        print(
            json.dumps(
                {
                    "bot_id": info["bot_id"],
                    "instance_dir": info["instance_dir"],
                    "workdir": info["workdir"],
                    "webui_port": info["webui_port"],
                },
                ensure_ascii=False,
            )
        )
        return
    if getattr(ns, "provision", False):
        summary = provision_bot(
            info,
            bot_id=clean_id,
            bot_name=getattr(ns, "bot_name", "") or None,
            data_dir=data_dir,
            mount_offline_corpus=getattr(ns, "mount_corpus", "") or "",
            default_live_reply=False,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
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


def cli_main(argv: list[str] | None = None) -> None:
    parser = add_provision_arguments(
        argparse.ArgumentParser(description="Relic NapCat 隔离实例目录与配置工具")
    )
    ns = parser.parse_args(argv if argv is not None else sys.argv[1:])
    run_provision_from_ns(ns)


if __name__ == "__main__":
    cli_main()
