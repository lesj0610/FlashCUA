#!/usr/bin/env bash
# Run the FlashCUA Live server against any OpenAI-compatible multimodal endpoint
# (such as vLLM serving Mistral-5-Nano with --tokenizer-mode mistral).
# Requires neither Modal nor a patched local vLLM build.
set -euo pipefail

# The key, screenshots and logs are for this user only.
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIVE="$ROOT/live"
VENV="${FLASHCUA_VENV:-${VIRTUAL_ENV:-$ROOT/.venv}}"
PYTHON="$VENV/bin/python"
KEY_FILE="$LIVE/.run/key"
RUN_DIR="${LIVE_RUN:-$LIVE/.run}"
ENDPOINT_FILE="$RUN_DIR/endpoint"

export LIVE_ENGINE=openai
export LIVE_PORT="${LIVE_PORT:-9000}"
export LIVE_BIND="${LIVE_BIND:-127.0.0.1}"
export OPENAI_BASE_URL="${OPENAI_BASE_URL:-http://127.0.0.1:8000/v1}"
export OPENAI_MODEL="${OPENAI_MODEL:-Mistral-5-Nano}"
export LIVENET="${CARGO_TARGET_DIR:-$ROOT/.target}/release/liblivenet.so"
ENDPOINT="$LIVE_BIND:$LIVE_PORT"

usage() {
  cat <<'EOF'
Usage: live/openai.sh [cli | setup | serve | help]

  cli     Launch the interactive CLI to configure URL/model/API key/IP and control the relay.
  setup   Install the lightweight client packages into .venv and build the Rust link. Needed once.
  serve   Serve until Ctrl-C using environment variables. This is the default.

Environment variables:
  OPENAI_BASE_URL          OpenAI-compatible server base URL. Default: http://127.0.0.1:8000/v1
  OPENAI_MODEL             Served model ID. Default: Mistral-5-Nano
  OPENAI_API_KEY           Bearer API key, if required by the server
  OPENAI_REASONING_EFFORT  Reasoning effort ("low", "high", "off", ...). Default: model profile ("low")
  OPENAI_MAX_IMAGE_EDGE    Long-edge pixel cap before upload. Default: 1540
  OPENAI_IMAGE_FORMAT      Screenshot encoding ("jpeg" or "png"). Default: jpeg
  OPENAI_IMAGE_QUALITY     JPEG quality (1-95). Default: 85
  OPENAI_PROFILE           Prompt/coordinate profile. Default: mistral
  FLASHCUA_VENV            Virtualenv path for setup/serve (default: $VIRTUAL_ENV or .venv)
  LIVE_PORT                Port for FlashCUA clients. Default: 9000
  LIVE_BIND                Bind address for clients. Default: 127.0.0.1
  LIVE_OPTIONS             Session options as JSON, for example '{"dump":false}'
  LIVE_RUN                 Directory for endpoint and logs. Default: live/.run
EOF
}

setup() {
  local requirements="$ROOT/tools/requirements-ninfer.txt"
  if [[ -z "${FLASHCUA_VENV:-}" && -z "${VIRTUAL_ENV:-}" && -t 0 ]]; then
    local default_venv="$VENV"
    if [[ -d "$HOME/.uvenvs" ]]; then
      default_venv="$HOME/.uvenvs/flashcua"
    fi
    local chosen=""
    read -r -p "Virtualenv install path [$default_venv]: " chosen || true
    VENV="${chosen:-$default_venv}"
    VENV="${VENV/#\~/$HOME}"
    PYTHON="$VENV/bin/python"
  fi
  echo "Using virtualenv: $VENV"
  if command -v uv >/dev/null; then
    [[ -x "$PYTHON" ]] || uv venv --python 3.12 "$VENV"
    uv pip install --python "$PYTHON" -r "$requirements"
  else
    [[ -x "$PYTHON" ]] || python3.12 -m venv "$VENV"
    "$PYTHON" -m pip install -r "$requirements"
  fi
  "$LIVE/net/build.sh"
}

serve() {
  if [[ ! -x "$PYTHON" || ! -s "$LIVENET" ]]; then
    echo "First run: live/openai.sh setup" >&2
    exit 1
  fi
  load_key

  local run
  run="$RUN_DIR/openai-$(date +%Y%m%d-%H%M%S)-$$"
  mkdir -p "$run"
  if [[ -n "${LIVE_OPTIONS:-}" ]]; then
    echo "$LIVE_OPTIONS" > "$run/options.json"
  fi
  touch "$run/go"

  "$PYTHON" -u "$LIVE/server.py" "$run" &
  SERVER=$!
  trap stop_server EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  wait_until_ready "$run"
  echo "$ENDPOINT" > "$ENDPOINT_FILE"
  trap 'stop_server; remove_endpoint' EXIT
  echo "Serving ($OPENAI_MODEL) on $ENDPOINT. Logs: $run"
  wait "$SERVER"
}

load_key() {
  mkdir -p "$(dirname "$KEY_FILE")"
  if [[ ! -s "$KEY_FILE" ]]; then
    "$PYTHON" -c 'import secrets; print(secrets.token_hex(12))' > "$KEY_FILE"
  fi
  LIVE_KEY="$(<"$KEY_FILE")"
  export LIVE_KEY
}

wait_until_ready() {
  local run="$1"
  while [[ ! -e "$run/ready" ]]; do
    if ! kill -0 "$SERVER" 2>/dev/null; then
      wait "$SERVER"
      exit
    fi
    sleep .1
  done
}

stop_server() {
  kill "$SERVER" 2>/dev/null || true
  wait "$SERVER" 2>/dev/null || true
}

remove_endpoint() {
  if [[ "$(cat "$ENDPOINT_FILE" 2>/dev/null)" == "$ENDPOINT" ]]; then
    rm -f "$ENDPOINT_FILE"
  fi
}

run_cli() {
  local py="$PYTHON"
  if [[ ! -x "$py" ]]; then
    py="$(command -v python3 || command -v python)"
  fi
  exec "$py" "$LIVE/flashcua_cli.py" "$@"
}

case "${1:-serve}" in
  cli) shift; run_cli "$@" ;;
  setup) setup ;;
  serve) serve ;;
  help | -h | --help) usage ;;
  *) usage >&2; exit 2 ;;
esac
