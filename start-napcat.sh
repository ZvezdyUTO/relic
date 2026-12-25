#!/usr/bin/env bash
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")" && pwd)"

# Read only NapCat launcher variables from .env without exporting LLM/API secrets to QQ.
read_env_var() {
  local key="$1"
  [[ -f "$ROOT/.env" ]] || return 0
  awk -F= -v k="$key" '$1 == k {sub(/^[^=]*=/, ""); gsub(/^["'\'']|["'\'']$/, ""); print; exit}' "$ROOT/.env"
}

NAPCAT_QQ_BIN="${RELIC_NAPCAT_QQ_BIN:-${TUNER_NAPCAT_QQ_BIN:-$(read_env_var RELIC_NAPCAT_QQ_BIN)}}"
if [[ -z "$NAPCAT_QQ_BIN" ]]; then
  NAPCAT_QQ_BIN="$(read_env_var TUNER_NAPCAT_QQ_BIN)"
fi
if [[ -z "$NAPCAT_QQ_BIN" ]]; then
  for cand in /opt/QQ/qq "$(command -v qq 2>/dev/null || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      NAPCAT_QQ_BIN="$cand"
      break
    fi
  done
fi

if [[ -z "$NAPCAT_QQ_BIN" || ! -x "$NAPCAT_QQ_BIN" ]]; then
  echo "找不到 NapCat QQ 可执行文件，请在 .env 或环境变量中设置 RELIC_NAPCAT_QQ_BIN=/path/to/qq" >&2
  exit 1
fi

INSTANCE_DIR="$("$ROOT/.venv/bin/python" "$ROOT/setup_napcat.py" --print-dir)"
export HOME="$INSTANCE_DIR/home"
export XDG_CONFIG_HOME="$HOME/.config"
export NAPCAT_WORKDIR="$INSTANCE_DIR/workdir"
export NAPCAT_WEBUI_PREFERRED_PORT="${RELIC_NAPCAT_WEBUI_PORT:-${TUNER_NAPCAT_WEBUI_PORT:-6199}}"
export TZ=Asia/Shanghai

mkdir -p "$HOME/.config/QQ"
cd "$NAPCAT_WORKDIR"
unset RELIC_API_KEY TUNER_API_KEY OPENAI_API_KEY RELIC_ADMIN_TOKEN TUNER_ADMIN_TOKEN
exec xvfb-run -a "$NAPCAT_QQ_BIN" --no-sandbox --disable-gpu --user-data-dir="$HOME/.config/QQ"
