"""Unified CLI entrypoint for Relic (`python -m relic` or `relic`)."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import os
import re
import sys
import webbrowser
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from relic.observability.logger import configure_logging
from relic.pipeline.ingestion.extractors import (
    extract_pairs,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
)
from relic.pipeline.ingestion.parsers import diagnose_parse_failure, parse_chat_log
from relic.pipeline.ingestion.persona_builder import build_persona_memory
from relic.platforms.onebot.provisioning import add_provision_arguments, run_provision_from_ns
from relic.providers.openai_compat import make_openai_client
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import ROOT, RegistryRepo, env_first
from relic.web.app_factory import create_app


def _acquire_server_lock(data_dir: Path, *, conflict_msg: str) -> object:
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fh = (data_dir / "server.lock").open("w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        sys.exit(conflict_msg)
    return lock_fh


def cli_import(
    reg: RegistryRepo | None,
    bot_id: str,
    file_path: str,
    speaker: str = "",
    mode: str = "auto",
    offline_dir: str = "",
    fmt: str = "auto",
) -> None:
    path = Path(file_path)
    if not path.is_file():
        sys.exit(f"找不到文件：{path}")
    store = CharacterPanel(Path(offline_dir)) if offline_dir else reg.panel(bot_id)  # type: ignore[union-attr]
    raw = path.read_text(encoding="utf-8", errors="replace")
    detected, records = parse_chat_log(raw, fmt=fmt, filename=path.name)
    if not records:
        sys.exit(diagnose_parse_failure(raw, fmt=fmt, filename=path.name))
    if mode == "solo" or (mode == "auto" and is_solo_speaker_records(records)):
        pairs, stats = extract_solo_entries_with_stats(
            records, target_speakers=speaker, max_entries=None
        )
        used_mode = "solo"
    else:
        pairs = extract_pairs(records, target_speakers=speaker, max_pairs=None)
        stats = None
        used_mode = "pairs"
    batch_id, pairs_added = store.apply_import_atomic(
        path.name, detected, pairs, target_speaker=speaker
    )
    extra = (
        f"，过滤={stats['filtered_total']}({stats['filtered_reasons']})，批内去重={stats['duplicate_count']}"
        if stats
        else ""
    )
    print(
        f"导入完成（模式={used_mode}，全量无截断）：格式={detected}，原始消息={len(records)}，"
        f"入库样本={pairs_added}{extra}，批次={batch_id or '-'}"
    )


def cli_migrate(data_dir: Path, *, offline_dirs: list[str] | None = None) -> None:
    """Explicitly run idempotent schema & config migrations across registry.db, registered bots, and optional offline dirs."""
    from relic.storage.chat_state_repo import ChatStateRepo

    for raw_dir in offline_dirs or ():
        if not Path(raw_dir).exists():
            sys.exit(f"离线语料目录不存在：{raw_dir}")

    has_data = data_dir.exists() or not offline_dirs
    lock_fh = (
        _acquire_server_lock(
            data_dir,
            conflict_msg="Relic 服务正在运行中，请先停止服务或等待启动自动迁移完成，避免并发结构迁移",
        )
        if has_data
        else None
    )
    try:
        for raw_dir in offline_dirs or ():
            odir = Path(raw_dir)
            p = CharacterPanel(odir)
            sv_str = "-"
            if (odir / "state.db").exists():
                st = ChatStateRepo(odir / "state.db")
                sv_str = f"v{st.schema_version()}"
                st.close()
            print(f"[migrate] offline={odir} -> panel.db v{p.schema_version()}, state.db {sv_str}")

        if has_data:
            reg = RegistryRepo(data_dir)
            print(f"[migrate] registry.db -> schema v{reg.schema_version()}")
            for card in reg.cards():
                bid = card["bot_id"]
                panel = reg.panel(bid)
                state = ChatStateRepo(panel.folder / "state.db")
                sv = state.schema_version()
                state.close()
                print(
                    f"[migrate] bot={bid} ({card['platform']}) -> panel.db v{panel.schema_version()}, state.db v{sv}"
                )
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)  # type: ignore[arg-type]
            lock_fh.close()  # type: ignore[attr-defined]


def _resolve_server_target() -> tuple[int, str]:
    port = int(env_first("RELIC_PORT", "TUNER_PORT", default="18785"))
    origin = env_first("RELIC_ORIGIN", "TUNER_ORIGIN", default=f"http://127.0.0.1:{port}").rstrip("/")
    if not (
        origin == f"http://127.0.0.1:{port}"
        or re.fullmatch(r"https://[a-zA-Z0-9.-]+(:\d+)?", origin)
    ):
        sys.exit("RELIC_ORIGIN 应为不含路径的独立 HTTPS 域名")
    return port, origin


def create_reload_app() -> object:
    """ASGI app factory for `relic run --reload` worker processes."""
    os.umask(0o077)
    configure_logging()
    load_dotenv(ROOT / ".env", interpolate=False)
    _, origin = _resolve_server_target()
    reg = RegistryRepo(ROOT / "data")
    return create_app(reg, origin)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    configure_logging()
    load_dotenv(ROOT / ".env", interpolate=False)

    parser = argparse.ArgumentParser(
        description="Relic v3.0 · 多平台纯原话记忆体（Engram）运行时与全链路追踪控制台"
    )
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="启动 Relic 管理台与所有已启用角色")
    p_run.add_argument("--no-open", action="store_true", help="只打印地址，不自动打开浏览器")
    p_run.add_argument(
        "--reload",
        action="store_true",
        help="监听 relic/ 源码变更并在代码更新时自动重载服务",
    )

    sub.add_parser("test", help="运行离线单元测试套件")

    p_imp = sub.add_parser(
        "import",
        help="命令行全量导入大体积聊天记录文件（支持 QQ 导出 TXT、JSON、JSONL、CSV/TSV、纯文本行）",
    )
    p_imp.add_argument("bot_id", help="目标角色 ID（配合 --offline-dir 可写独立离线目录）")
    p_imp.add_argument("file", help="聊天记录文件路径（TXT/JSON/JSONL/CSV/TSV）")
    p_imp.add_argument(
        "--format",
        dest="fmt",
        choices=["auto", "qq_txt", "json", "jsonl", "csv", "lines"],
        default="auto",
        help="文件格式（默认 auto 自动识别；支持 qq_txt/json/jsonl/csv/lines）",
    )
    p_imp.add_argument("--speaker", default="", help="重点模仿的昵称或账号 ID（逗号分隔，可留空）")
    p_imp.add_argument(
        "--mode",
        choices=["auto", "pairs", "solo"],
        default="auto",
        help="提取模式：auto 自动 / pairs 对话对（前文→原话） / solo 独立原话",
    )
    p_imp.add_argument("--offline-dir", default="", help="独立未联网本地语料库目录")

    p_prof = sub.add_parser("profile", help="根据语料库提炼并写入本地人物记忆档案")
    p_prof.add_argument("bot_id", help="目标角色 ID（例如 qq_main）")
    p_prof.add_argument("--samples", type=int, default=480, help="抽样发言条数（默认 480）")

    p_mig = sub.add_parser("migrate", help="显式执行本地 SQLite Schema 与角色配置版本迁移")
    p_mig.add_argument("--data-dir", default="", help="数据根目录（默认 ./data）")
    p_mig.add_argument(
        "--offline-dir",
        action="append",
        default=[],
        help="一并迁移的独立离线语料目录（可多次传入）",
    )

    p_nap = sub.add_parser("provision-napcat", help="初始化独立隔离的 NapCat 实例配置目录")
    add_provision_arguments(p_nap)

    raw_argv = list(argv if argv is not None else sys.argv[1:])
    if not raw_argv or raw_argv[0].startswith("-"):
        raw_argv = ["run", *raw_argv]
    args = parser.parse_args(raw_argv)

    if args.command == "test":
        os.execv(
            sys.executable,
            [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "tests"), "-t", str(ROOT), "-v"],
        )

    if args.command == "provision-napcat":
        run_provision_from_ns(args)
        return

    if args.command == "migrate":
        target_data = Path(args.data_dir) if args.data_dir else (ROOT / "data")
        cli_migrate(target_data, offline_dirs=list(args.offline_dir or []))
        return

    port, origin = _resolve_server_target()

    if args.command == "import" and args.offline_dir:
        cli_import(
            None,
            args.bot_id,
            args.file,
            args.speaker,
            mode=args.mode,
            offline_dir=args.offline_dir,
            fmt=args.fmt,
        )
        return

    data_dir = ROOT / "data"
    if args.command in ("import", "profile"):
        reg = RegistryRepo(data_dir)
        if args.command == "import":
            cli_import(reg, args.bot_id, args.file, args.speaker, mode=args.mode, fmt=args.fmt)
            return
        cfg = reg.get_api_config()
        if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
            sys.exit("请先在面板或 .env 中配置 API Base URL、API Key 和对话模型")
        store = reg.panel(args.bot_id)

        async def _cli_profile() -> dict[str, object]:
            client = make_openai_client(cfg["api_key"], cfg["base_url"], timeout=60)
            try:
                return await build_persona_memory(
                    store, client, cfg["chat_model"], sample_limit=args.samples
                )
            finally:
                await client.close()

        mem = asyncio.run(_cli_profile())
        traits = mem.get("traits") if isinstance(mem.get("traits"), list) else []
        interests = mem.get("interests") if isinstance(mem.get("interests"), list) else []
        catchphrases = mem.get("catchphrases") if isinstance(mem.get("catchphrases"), list) else []
        print(
            f"人物记忆已写入 {store.folder / 'persona_memory.md'} 与 panel.db "
            f"（抽样 {mem['sample_count']}/{mem['corpus_total']} 条，特征 {len(traits)} 个，"
            f"兴趣 {len(interests)} 个，表达习惯 {len(catchphrases)} 个）"
        )
        return

    # Acquire exclusive server.lock BEFORE opening or migrating RegistryRepo!
    server_lock = _acquire_server_lock(
        data_dir,
        conflict_msg=f"Relic 服务已在运行，直接打开 {origin}",
    )
    try:
        reload_enabled = bool(getattr(args, "reload", False))
        if (
            sys.stdout.isatty()
            and not getattr(args, "no_open", False)
            and (sys.platform == "darwin" or os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
        ):
            webbrowser.open(origin)
        if reload_enabled:
            print(f"Relic v3.0 已启动（自动重载已开启）：{origin}")
            uvicorn.run(
                "relic.cli.main:create_reload_app",
                factory=True,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                reload=True,
                reload_dirs=[str(ROOT / "relic")],
                reload_delay=0.5,
                timeout_graceful_shutdown=5,
            )
        else:
            reg = RegistryRepo(data_dir)
            app = create_app(reg, origin)
            print(f"Relic v3.0 已启动：{origin}")
            uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    finally:
        fcntl.flock(server_lock, fcntl.LOCK_UN)  # type: ignore[arg-type]
        server_lock.close()  # type: ignore[attr-defined]
