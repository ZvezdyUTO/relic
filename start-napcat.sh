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

LAUNCH_JSON="$(PYTHONPATH="$ROOT" "$ROOT/.venv/bin/python" -m relic.platforms.onebot.provisioning --print-launch-env "$@")"
INSTANCE_DIR="$("$ROOT/.venv/bin/python" -c 'import json,sys; print(json.loads(sys.argv[1])["instance_dir"])' "$LAUNCH_JSON")"
WEBUI_PORT="$("$ROOT/.venv/bin/python" -c 'import json,sys; print(json.loads(sys.argv[1])["webui_port"])' "$LAUNCH_JSON")"

NAPCAT_HOME="$INSTANCE_DIR/home"
NAPCAT_WDIR="$INSTANCE_DIR/workdir"
mkdir -p "$NAPCAT_HOME/.config/QQ"
cd "$NAPCAT_WDIR"

ENV_ARGS=(
  "HOME=$NAPCAT_HOME"
  "XDG_CONFIG_HOME=$NAPCAT_HOME/.config"
  "NAPCAT_WORKDIR=$NAPCAT_WDIR"
  "NAPCAT_WEBUI_PREFERRED_PORT=$WEBUI_PORT"
  "TZ=Asia/Shanghai"
  "PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}"
  "LANG=${LANG:-C.UTF-8}"
)
[[ -n "${USER:-}" ]] && ENV_ARGS+=("USER=$USER")
[[ -n "${LOGNAME:-}" ]] && ENV_ARGS+=("LOGNAME=$LOGNAME")
[[ -n "${XDG_RUNTIME_DIR:-}" ]] && ENV_ARGS+=("XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR")

exec env -i "${ENV_ARGS[@]}" xvfb-run -a "$NAPCAT_QQ_BIN" --no-sandbox --disable-gpu --user-data-dir="$NAPCAT_HOME/.config/QQ"
