#!/usr/bin/env bash
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")" && pwd)"
if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi

NAPCAT_QQ_BIN="${TUNER_NAPCAT_QQ_BIN:-}"
if [[ -z "$NAPCAT_QQ_BIN" ]]; then
  for cand in /opt/QQ/qq "$(command -v qq 2>/dev/null || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      NAPCAT_QQ_BIN="$cand"
      break
    fi
  done
fi

if [[ -z "$NAPCAT_QQ_BIN" || ! -x "$NAPCAT_QQ_BIN" ]]; then
  echo "找不到 NapCat QQ 可执行文件，请在 .env 或环境变量中设置 TUNER_NAPCAT_QQ_BIN=/path/to/qq" >&2
  exit 1
fi

"$ROOT/.venv/bin/python" "$ROOT/setup_napcat.py" >/dev/null

INSTANCE_DIR="$ROOT/data/napcat-instance"
export HOME="$INSTANCE_DIR/home"
export XDG_CONFIG_HOME="$HOME/.config"
export NAPCAT_WORKDIR="$INSTANCE_DIR/workdir"
export NAPCAT_WEBUI_PREFERRED_PORT="${TUNER_NAPCAT_WEBUI_PORT:-6199}"
export TZ=Asia/Shanghai

mkdir -p "$HOME/.config/QQ"
cd "$NAPCAT_WORKDIR"
exec xvfb-run -a "$NAPCAT_QQ_BIN" --no-sandbox --disable-gpu --user-data-dir="$HOME/.config/QQ"
