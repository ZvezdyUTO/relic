"""Isolated per-character NapCat runtime directory and offline corpus mount provisioning."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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


_LOCAL_HOSTS = frozenset({"", "127.0.0.1", "localhost", "::1"})


def _read_dotenv_var(root: Path, key: str) -> str:
    env_file = root / ".env"
    if not env_file.is_file():
        return ""
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == key:
                return v.strip().strip("'\"")
    except Exception:
        return ""
    return ""


def resolve_napcat_qq_bin(root: Path = ROOT) -> str:
    """Resolve the local NapCat QQ executable without exporting unrelated .env secrets."""
    candidates = [
        os.getenv("RELIC_NAPCAT_QQ_BIN") or "",
        os.getenv("TUNER_NAPCAT_QQ_BIN") or "",
        _read_dotenv_var(root, "RELIC_NAPCAT_QQ_BIN"),
        _read_dotenv_var(root, "TUNER_NAPCAT_QQ_BIN"),
        "/opt/QQ/qq",
        shutil.which("qq") or "",
    ]
    for cand in candidates:
        c = cand.strip()
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


def _parse_local_port(url: str) -> int | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOCAL_HOSTS:
        raise ValueError(f"仅支持重启本机 NapCat 实例（当前地址主机为 {host}）")
    return parsed.port


def _existing_instance_ports(config_dir: Path) -> tuple[int | None, int | None, int | None]:
    wui_p: int | None = None
    ws_p: int | None = None
    http_p: int | None = None
    try:
        wui_file = config_dir / "webui.json"
        if wui_file.is_file():
            wui = json.loads(wui_file.read_text(encoding="utf-8-sig"))
            if isinstance(wui.get("port"), int):
                wui_p = wui["port"]
    except Exception:
        pass
    try:
        ob_file = config_dir / "onebot11.json"
        if ob_file.is_file():
            ob = json.loads(ob_file.read_text(encoding="utf-8"))
            net = ob.get("network") or {}
            for ws in net.get("websocketServers") or []:
                if isinstance(ws.get("port"), int):
                    ws_p = ws["port"]
                    break
            for hs in net.get("httpServers") or []:
                if isinstance(hs.get("port"), int):
                    http_p = hs["port"]
                    break
    except Exception:
        pass
    return wui_p, ws_p, http_p


def find_instance_pids(bot_id: str, *, data_dir: Path = DATA_DIR) -> list[int]:
    """Return Linux PIDs whose cmdline strictly matches this bot's isolated --user-data-dir."""
    _, napcat_home, _, _ = instance_paths(bot_id, data_dir=data_dir)
    qq_data_dir = str((napcat_home / ".config" / "QQ").resolve())
    marker = f"--user-data-dir={qq_data_dir}"
    self_pid = os.getpid()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    matched: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except Exception:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
        if marker in argv:
            matched.append(pid)
    return sorted(matched)


def _is_local_port_in_use(port: int) -> bool:
    if not (1 <= port <= 65535):
        return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def _pick_free_local_port(start: int, reserved: set[int]) -> int:
    port = max(1024, min(65000, int(start)))
    for _ in range(500):
        if port not in reserved and not _is_local_port_in_use(port):
            reserved.add(port)
            return port
        port += 1
    raise ValueError(f"无法在 {start} 附近找到可用本机端口")


def _unit_prefix(bot_id: str, workdir: Path) -> str:
    # Two Relic installations may use the same role ID under different data roots.
    key = hashlib.sha256(os.fsencode(workdir.resolve())).hexdigest()[:12]
    return f"relic-napcat-{bot_id}-{key}"


def _user_systemd() -> bool:
    runtime = Path(os.getenv("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not os.getenv("INVOCATION_ID") and not (runtime / "systemd/private").exists():
        return False
    if not all(shutil.which(tool) for tool in ("systemctl", "systemd-run", "env")):
        raise ValueError("缺少 systemd 用户服务工具，无法独立启动 NapCat")
    return True


def _systemd(*args: str) -> str:
    # Do not return command lines, environment or diagnostic output to the Web API.
    try:
        result = subprocess.run(
            args, check=True, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("无法管理独立的 NapCat 服务，请检查 systemctl --user 状态") from exc
    return result.stdout.strip()


def _stop_napcat_units(prefix: str) -> list[str]:
    # Stop the supervisor first. Killing QQ directly would trigger Restart=on-failure.
    owned: list[str] = []
    for suffix in (".service", ".scope"):
        unit = prefix + suffix
        info = _systemd("systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "Transient")
        if "LoadState=not-found" in info.splitlines():
            continue
        if "Transient=yes" not in info.splitlines():
            raise ValueError(f"同名服务 {unit} 不属于控制台，未执行停止")
        owned.append(unit)
    if owned:
        _systemd("systemctl", "--user", "stop", *owned)
    return owned


def _terminate_instance_pids(bot_id: str, *, data_dir: Path = DATA_DIR) -> list[int]:
    killed_pids = find_instance_pids(bot_id, data_dir=data_dir)
    for pid in killed_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if killed_pids:
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            alive = [p for p in killed_pids if _pid_exists(p)]
            if not alive:
                break
            time.sleep(0.15)
        for pid in killed_pids:
            if _pid_exists(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(0.2)
    return killed_pids


def _is_local_napcat_entry(
    *,
    webui_url: str = "",
    ws_url: str = "",
    http_url: str = "",
) -> bool:
    for raw in (webui_url, ws_url, http_url):
        s = (raw or "").strip()
        if not s:
            continue
        host = (urlparse(s).hostname or "").strip().lower()
        if host not in _LOCAL_HOSTS:
            return False
    return True


def _clear_webui_auto_login(webui_path: Path) -> tuple[bool, str]:
    """Safely clear autoLoginAccount in a local non-symlink webui.json; return (cleared, warning)."""
    if not webui_path.exists() and not webui_path.is_symlink():
        return False, ""
    if webui_path.is_symlink() or not webui_path.is_file():
        return False, "本机 NapCat WebUI 配置路径不是常规文件，未能清除自动登录"
    try:
        cfg = json.loads(webui_path.read_text(encoding="utf-8-sig"))
        if not isinstance(cfg, dict):
            return False, "本机 NapCat WebUI 配置文件格式无效，未能清除自动登录"
        if cfg.get("autoLoginAccount"):
            cfg["autoLoginAccount"] = ""
            _write_json_0600(webui_path, cfg)
            return True, ""
        return False, ""
    except (OSError, ValueError):
        return False, "未能清除本机 NapCat 自动登录配置，请检查实例目录权限与 webui.json"


def stop_napcat_instance(
    bot_id: str,
    *,
    webui_url: str = "",
    ws_url: str = "",
    http_url: str = "",
    clear_auto_login: bool = True,
    data_dir: Path = DATA_DIR,
) -> dict[str, Any]:
    """Clear local autoLoginAccount and stop the isolated NapCat process for a single local bot."""
    clean_id = normalize_bot_id(bot_id)
    if not _is_local_napcat_entry(webui_url=webui_url, ws_url=ws_url, http_url=http_url):
        return {
            "local": False,
            "auto_login_cleared": False,
            "stopped": False,
            "killed_pids": [],
            "systemd_unit": "",
            "warning": "",
        }

    resolved_data_dir = data_dir.resolve()
    _, _, napcat_workdir, config_dir = instance_paths(clean_id, data_dir=resolved_data_dir)
    webui_path = config_dir / "webui.json"
    warnings: list[str] = []

    auto_login_cleared = False
    if clear_auto_login:
        cleared, warn = _clear_webui_auto_login(webui_path)
        auto_login_cleared = auto_login_cleared or cleared
        if warn:
            warnings.append(warn)

    stopped_units: list[str] = []
    try:
        if _user_systemd():
            prefix = _unit_prefix(clean_id, napcat_workdir)
            stopped_units = _stop_napcat_units(prefix)
    except ValueError as exc:
        # Respect systemd supervisor refusal / manager failure: never bypass by killing PIDs directly.
        warnings.append(str(exc))
        return {
            "local": True,
            "auto_login_cleared": auto_login_cleared,
            "stopped": False,
            "killed_pids": [],
            "systemd_unit": "",
            "warning": "；".join(warnings),
        }

    killed_pids = _terminate_instance_pids(clean_id, data_dir=resolved_data_dir)

    # Re-verify after shutdown in case the running NapCat flushed its in-memory config on exit.
    if clear_auto_login:
        cleared_after, warn_after = _clear_webui_auto_login(webui_path)
        auto_login_cleared = auto_login_cleared or cleared_after
        if warn_after and warn_after not in warnings:
            warnings.append(warn_after)

    return {
        "local": True,
        "auto_login_cleared": auto_login_cleared,
        "stopped": bool(stopped_units or killed_pids),
        "killed_pids": killed_pids,
        "systemd_unit": stopped_units[0] if stopped_units else "",
        "warning": "；".join(warnings),
    }


def _start_napcat_unit(
    unit: str, workdir: Path, log_path: Path, command: list[str], clean_env: dict[str, str],
) -> int:
    # The user manager has its own environment. Clear it again inside the new unit.
    _systemd(
        "systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", f"--description={unit}",
        "--property=Type=exec", "--property=Restart=on-failure", "--property=RestartSec=5s",
        "--property=StartLimitIntervalSec=60s", "--property=StartLimitBurst=3",
        "--property=TimeoutStopSec=6s", "--property=UMask=0077",
        f"--property=StandardOutput=append:{log_path}", "--property=StandardError=inherit",
        f"--working-directory={workdir}", "--", shutil.which("env") or "/usr/bin/env", "-i",
        *(f"{key}={value}" for key, value in clean_env.items()), *command,
    )
    pid = _systemd("systemctl", "--user", "show", unit, "-p", "MainPID", "--value")
    if not pid.isdecimal() or int(pid) <= 0:
        raise ValueError("NapCat 服务启动失败，请检查实例日志")
    return int(pid)


def restart_napcat_instance(
    bot_id: str,
    *,
    webui_url: str = "",
    ws_url: str = "",
    http_url: str = "",
    reserved_ports: set[int] | frozenset[int] = frozenset(),
    data_dir: Path = DATA_DIR,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Stop any hung/running NapCat processes for this single bot and relaunch its isolated instance."""
    clean_id = normalize_bot_id(bot_id)
    qq_bin = resolve_napcat_qq_bin(root)
    if not qq_bin:
        raise ValueError("找不到本地 NapCat QQ 可执行文件，请配置 RELIC_NAPCAT_QQ_BIN")
    xvfb = shutil.which("xvfb-run")
    if not xvfb:
        raise ValueError("找不到 xvfb-run，无法在无头环境重启 NapCat")

    # Reject remote NapCat hosts before killing or spawning anything locally.
    url_wui = _parse_local_port(webui_url)
    url_ws = _parse_local_port(ws_url)
    url_http = _parse_local_port(http_url)

    data_dir = data_dir.resolve()
    _, napcat_home, napcat_workdir, config_dir = instance_paths(clean_id, data_dir=data_dir)
    unit = ""
    if _user_systemd():
        prefix = _unit_prefix(clean_id, napcat_workdir)
        _stop_napcat_units(prefix)
        unit = prefix + ".service"

    # Clean up standalone instances left over from older launches.
    killed_pids = _terminate_instance_pids(clean_id, data_dir=data_dir)

    ex_wui, ex_ws, ex_http = _existing_instance_ports(config_dir)
    d_wui, d_ws, d_http = default_napcat_ports()
    taken = set(reserved_ports or ())

    def _resolve_port(explicit: int | None, existing: int | None, default: int) -> int:
        if explicit is not None:
            taken.add(explicit)
            return explicit
        cand = existing or default
        if cand not in taken and not _is_local_port_in_use(cand):
            taken.add(cand)
            return cand
        return _pick_free_local_port(cand, taken)

    ws_p = _resolve_port(url_ws, ex_ws, d_ws)
    http_p = _resolve_port(url_http, ex_http, ws_p + 1 if url_ws else d_http)
    wui_p = _resolve_port(url_wui, ex_wui, d_wui)

    ensured = ensure_napcat_instance(
        bot_id=clean_id,
        webui_port=wui_p,
        ws_port=ws_p,
        http_port=http_p,
        data_dir=data_dir,
    )
    qq_data_dir = str((napcat_home / ".config" / "QQ").resolve())
    # Launch with sanitized env (zero LLM/API secrets leaked to QQ), matching start-napcat.sh.
    clean_env: dict[str, str] = {
        "HOME": str(napcat_home),
        "XDG_CONFIG_HOME": str(napcat_home / ".config"),
        "NAPCAT_WORKDIR": str(napcat_workdir),
        "NAPCAT_WEBUI_PREFERRED_PORT": str(wui_p),
        "TZ": "Asia/Shanghai",
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
    }
    for passthrough in ("USER", "LOGNAME", "XDG_RUNTIME_DIR"):
        val = os.environ.get(passthrough)
        if val:
            clean_env[passthrough] = val

    log_path = napcat_workdir / "logs" / "napcat-restart.log"
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = [xvfb, "-a", qq_bin, "--no-sandbox", "--disable-gpu", f"--user-data-dir={qq_data_dir}"]
    if unit:
        started_pid = _start_napcat_unit(unit, napcat_workdir, log_path, command, clean_env)
    else:
        log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            started_pid = subprocess.Popen(
                command, cwd=str(napcat_workdir), env=clean_env, stdin=subprocess.DEVNULL,
                stdout=log_fd, stderr=log_fd, start_new_session=True,
            ).pid
        finally:
            os.close(log_fd)

    return {
        "ok": True,
        "bot_id": clean_id,
        "killed_pids": killed_pids,
        "started_pid": started_pid,
        "systemd_unit": unit,
        "webui_port": ensured["webui_port"],
        "ws_port": ensured["ws_port"],
        "http_port": ensured["http_port"],
        "webui_url": ensured["webui_url"],
        "webui_token": ensured["webui_token"],
        "ws_url": ensured["ws_url"],
        "http_url": ensured["http_url"],
        "access_token": ensured["access_token"],
    }


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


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
        webui = json.loads(webui_path.read_text(encoding="utf-8-sig"))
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
        "ws_port": ws_p,
        "http_port": http_p,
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
    panel_existed_before = (data_dir / clean_id / "panel.db").exists()
    reg = RegistryRepo(data_dir)
    registered_before = reg.get(clean_id) is not None
    was_deleted_before = (not registered_before) and bool(
        reg.get_bound_platform(clean_id) or reg.get_bound_account(clean_id)
    )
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

    try:
        store = CharacterPanel(data_dir / clean_id, platform="onebot_v11")
        rev, state = store.state()
        changed = False
        if not registered_before:
            # Reset sensitive permissions BEFORE optional corpus mounting so a mount failure
            # can never leave behind a registered role inheriting historical authorizations.
            if state.get("allow_harness_tools"):
                state["allow_harness_tools"] = False
                changed = True
            if state.get("harness_workspace"):
                state["harness_workspace"] = ""
                changed = True
            if was_deleted_before:
                if state.get("reply_mode") != "corpus":
                    state["reply_mode"] = "corpus"
                    changed = True
                target_live = bool(default_live_reply) if default_live_reply is not None else False
                if state.get("live_reply") != target_live:
                    state["live_reply"] = target_live
                    changed = True
                if state.get("dry_run_in_observe"):
                    state["dry_run_in_observe"] = False
                    changed = True
                if state.get("enabled_groups"):
                    state["enabled_groups"] = []
                    changed = True
                pc = state.get("private_chat")
                if isinstance(pc, dict) and (pc.get("enabled") or pc.get("whitelist")):
                    state["private_chat"] = {"enabled": False, "whitelist": []}
                    changed = True
            elif default_live_reply is not None and not panel_existed_before:
                if state.get("live_reply") != bool(default_live_reply):
                    state["live_reply"] = bool(default_live_reply)
                    changed = True
        if changed:
            store.save(rev, state)

        corpus_mounted = False
        mount_status = "not_requested"
        if mount_offline_corpus:
            src = Path(mount_offline_corpus)
            if src.is_file():
                corpus_mounted = copy_corpus_tables_only(src, store)
                mount_status = "mounted" if corpus_mounted else "skipped_non_empty_destination"
            else:
                mount_status = "source_not_found"
    except Exception:
        if not registered_before:
            reg.delete_bot(clean_id)
        raise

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
