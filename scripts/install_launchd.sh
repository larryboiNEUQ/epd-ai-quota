#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BASE_LABEL="com.epd.ai-quota"

DEVICE="NRF_EPD_7836"
INTERVAL="1800"
PAGE_OPT=""
IMAGE_OPT=""
TASK_SUFFIX=""
AGY_BIN_OPT="${AGY_BIN:-}"
CODEX_BIN_OPT="${CODEX_BIN:-}"
EPDQ_BIN_OPT=""
IF_CHANGED=1
NON_INTERACTIVE=0
UNINSTALL=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Install or uninstall the macOS LaunchAgent ($BASE_LABEL[.<suffix>]).

Options:
  --device <name>       BLE device name (default: $DEVICE)
  --interval <sec>      Refresh interval in seconds (default: $INTERVAL)
  --page <name>         Dynamic page to render (e.g. quota)
  --image <path>        Static image path to render and upload
  --task-suffix <name>  Optional LaunchAgent label suffix for multiple schedules
  --epd-bin <path>      Path to epd-quota/epd-screen executable (default: .venv/bin/epd-quota or PATH)
  --agy-bin <path>      Path to agy binary (auto-detected if omitted)
  --codex-bin <path>    Path to codex binary (auto-detected if omitted)
  --no-if-changed       Always refresh EPD on every interval instead of skipping unchanged content
  --yes                 Skip interactive prompts and use defaults/flags
  --uninstall           Unload and remove the LaunchAgent plist
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --page) PAGE_OPT="$2"; shift 2 ;;
    --image) IMAGE_OPT="$2"; shift 2 ;;
    --task-suffix) TASK_SUFFIX="$2"; shift 2 ;;
    --epd-bin) EPDQ_BIN_OPT="$2"; shift 2 ;;
    --agy-bin) AGY_BIN_OPT="$2"; shift 2 ;;
    --codex-bin) CODEX_BIN_OPT="$2"; shift 2 ;;
    --no-if-changed) IF_CHANGED=0; shift ;;
    --yes) NON_INTERACTIVE=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -n "$PAGE_OPT" && -n "$IMAGE_OPT" ]]; then
  echo "Cannot specify both --page and --image." >&2
  exit 2
fi

LABEL="$BASE_LABEL"
LOG_NAME="epd-ai-quota"
if [[ -n "$TASK_SUFFIX" ]]; then
  LABEL="$BASE_LABEL.$TASK_SUFFIX"
  LOG_NAME="epd-ai-quota-$TASK_SUFFIX"
fi
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_PATH="$HOME/Library/Logs/$LOG_NAME.log"

USER_UID="$(id -u)"

if [[ "$UNINSTALL" -eq 1 ]]; then
  launchctl bootout "gui/$USER_UID/$LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  echo "Removed LaunchAgent: $PLIST_PATH"
  exit 0
fi

if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
  read -r -p "BLE device name [$DEVICE]: " input_device
  DEVICE="${input_device:-$DEVICE}"
  read -r -p "Refresh interval in seconds [$INTERVAL]: " input_interval
  INTERVAL="${input_interval:-$INTERVAL}"
fi

if ! [[ "$INTERVAL" =~ ^[0-9]+$ ]] || [[ "$INTERVAL" -le 0 ]]; then
  echo "Invalid interval: $INTERVAL" >&2
  exit 2
fi

if [[ -z "$EPDQ_BIN_OPT" ]]; then
  if [[ -x "$REPO_DIR/.venv/bin/epd-screen" ]]; then
    EPDQ_BIN_OPT="$REPO_DIR/.venv/bin/epd-screen"
  elif [[ -x "$REPO_DIR/.venv/bin/epd-quota" ]]; then
    EPDQ_BIN_OPT="$REPO_DIR/.venv/bin/epd-quota"
  elif command -v epd-screen >/dev/null 2>&1; then
    EPDQ_BIN_OPT="$(command -v epd-screen)"
  elif command -v epd-quota >/dev/null 2>&1; then
    EPDQ_BIN_OPT="$(command -v epd-quota)"
  else
    echo "epd-quota / epd-screen not found. Create .venv and run: pip install -e ." >&2
    exit 1
  fi
fi

find_bin() {
  local name="$1"
  export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
  command -v "$name" 2>/dev/null || true
}

[[ -z "$AGY_BIN_OPT" ]] && AGY_BIN_OPT="$(find_bin agy)"
[[ -z "$CODEX_BIN_OPT" ]] && CODEX_BIN_OPT="$(find_bin codex)"

mkdir -p "$(dirname "$PLIST_PATH")" "$(dirname "$LOG_PATH")"

TARGET_ARGS=""
if [[ -n "$PAGE_OPT" ]]; then
  TARGET_ARGS+=$'\n'"    <string>--page</string>"$'\n'"    <string>$PAGE_OPT</string>"
elif [[ -n "$IMAGE_OPT" ]]; then
  TARGET_ARGS+=$'\n'"    <string>--image</string>"$'\n'"    <string>$IMAGE_OPT</string>"
fi
if [[ "$IF_CHANGED" -eq 1 ]]; then
  TARGET_ARGS+=$'\n'"    <string>--if-changed</string>"
else
  TARGET_ARGS+=$'\n'"    <string>--no-if-changed</string>"
fi

ENV_EXTRA=""
if [[ -n "$AGY_BIN_OPT" ]]; then
  ENV_EXTRA+=$'\n'"      <key>AGY_BIN</key>"$'\n'"      <string>$AGY_BIN_OPT</string>"
fi
if [[ -n "$CODEX_BIN_OPT" ]]; then
  ENV_EXTRA+=$'\n'"      <key>CODEX_BIN</key>"$'\n'"      <string>$CODEX_BIN_OPT</string>"
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$EPDQ_BIN_OPT</string>
    <string>--device</string>
    <string>$DEVICE</string>$TARGET_ARGS
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PATH</key>
    <string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>$ENV_EXTRA
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>$INTERVAL</integer>
  <key>StandardOutPath</key>
  <string>$LOG_PATH</string>
  <key>StandardErrorPath</key>
  <string>$LOG_PATH</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$USER_UID/$LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl bootstrap "gui/$USER_UID" "$PLIST_PATH"

echo "Installed and started $LABEL"
echo "  Plist:    $PLIST_PATH"
echo "  Binary:   $EPDQ_BIN_OPT"
echo "  Device:   $DEVICE"
[[ -n "$PAGE_OPT" ]] && echo "  Page:     $PAGE_OPT"
[[ -n "$IMAGE_OPT" ]] && echo "  Image:    $IMAGE_OPT"
echo "  Interval: ${INTERVAL}s"
echo "  IfChanged: $IF_CHANGED"
echo "  Log:      $LOG_PATH"
