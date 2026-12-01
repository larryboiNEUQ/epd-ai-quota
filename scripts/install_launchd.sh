#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LABEL="com.epd.ai-quota"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_PATH="$HOME/Library/Logs/epd-ai-quota.log"

DEVICE="NRF_EPD_7836"
INTERVAL="1800"
AGY_BIN_OPT="${AGY_BIN:-}"
CODEX_BIN_OPT="${CODEX_BIN:-}"
EPDQ_BIN_OPT=""
NON_INTERACTIVE=0
UNINSTALL=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Install or uninstall the macOS LaunchAgent ($LABEL).

Options:
  --device <name>     BLE device name (default: $DEVICE)
  --interval <sec>    Refresh interval in seconds (default: $INTERVAL)
  --epd-bin <path>    Path to epd-quota executable (default: .venv/bin/epd-quota or PATH)
  --agy-bin <path>    Path to agy binary (auto-detected if omitted)
  --codex-bin <path>  Path to codex binary (auto-detected if omitted)
  --yes               Skip interactive prompts and use defaults/flags
  --uninstall         Unload and remove $PLIST_PATH
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --epd-bin) EPDQ_BIN_OPT="$2"; shift 2 ;;
    --agy-bin) AGY_BIN_OPT="$2"; shift 2 ;;
    --codex-bin) CODEX_BIN_OPT="$2"; shift 2 ;;
    --yes) NON_INTERACTIVE=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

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
  if [[ -x "$REPO_DIR/.venv/bin/epd-quota" ]]; then
    EPDQ_BIN_OPT="$REPO_DIR/.venv/bin/epd-quota"
  elif command -v epd-quota >/dev/null 2>&1; then
    EPDQ_BIN_OPT="$(command -v epd-quota)"
  else
    echo "epd-quota not found. Create .venv and run: pip install -e ." >&2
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
    <string>$DEVICE</string>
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
echo "  Interval: ${INTERVAL}s"
echo "  Log:      $LOG_PATH"
