#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# flash.sh: Build and flash NeckQuest onto an ESP32-S3-N16R8
#
# What this script does:
#   1. Activates the shared repo venv (venv-docker / venv-host) for esptool
#   2. Downloads arduino-cli (into .tools/, first run only)
#   3. Installs esp32:esp32 Arduino core (~200 MB, first run only)
#   4. Shows chip info from the board
#   5. Compiles the sketch
#   6. Flashes: bootloader + partitions + firmware
#   7. Waits for the device to boot and confirms LittleFS is healthy
#
# Usage:
#   ./flash.sh              # default port /dev/ttyACM0
#   ./flash.sh /dev/ttyUSB0 # explicit port
#
# Requirements:
#   - Python 3.8+  (for esptool and arduino-cli installer)
#   - curl
#   - ESP32-S3-N16R8 connected via USB
#
# IMPORTANT: partition scheme:
#   This script uses partitions.csv (in this directory) with a 'spiffs' subtype.
#   Do NOT use the Arduino IDE's built-in "16M Flash" menu option; it creates
#   a FAT partition that is incompatible with LittleFS. Always use this script.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

PORT="${1:-/dev/ttyACM0}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKETCH="$ROOT/neckquest_s3"   # arduino-cli requires dir name = sketch name
TOOLS="$ROOT/.tools"
BUILD="/tmp/nq_build"
ACLI_CFG="$TOOLS/arduino-cli.yaml"

# Shared repo venv (venv-docker / venv-host): provides esptool.
# shellcheck source=../scripts/venv.sh
source "$ROOT/../scripts/venv.sh"

FQBN="esp32:esp32:esp32s3:\
FlashSize=16M,\
FlashMode=qio,\
PartitionScheme=custom,\
PSRAM=opi,\
CDCOnBoot=cdc,\
UploadSpeed=921600,\
DebugLevel=none"

ESP32_URL="https://raw.githubusercontent.com/espressif/arduino-esp32/gh-pages/package_esp32_index.json"

echo ""
echo "╔══════════════════════════════════════════════════════════════════╗"
echo "║  NeckQuest: Build + Flash  (ESP32-S3-N16R8)                     ║"
echo "╚══════════════════════════════════════════════════════════════════╝"
echo "  Port:   $PORT"
echo "  Sketch: $SKETCH"
echo ""

# ── 1. esptool (from the shared venv activated above) ───────────────────────────

ESP() { python3 -m esptool --chip esp32s3 --port "$PORT" --baud 460800 "$@"; }
echo "[OK]  esptool $(python3 -m esptool version 2>&1 | grep -oP '\d+\.\d+\.\d+' | head -1)"

# ── 2. arduino-cli ────────────────────────────────────────────────────────────

mkdir -p "$TOOLS"
ACLI="$TOOLS/arduino-cli"

if [ ! -f "$ACLI" ]; then
    echo "[setup] Downloading arduino-cli..."
    curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh \
        | BINDIR="$TOOLS" sh >/dev/null 2>&1
fi
echo "[OK]  arduino-cli $("$ACLI" version 2>/dev/null | grep -oP '\d+\.\d+\.\d+' | head -1)"

if [ ! -f "$ACLI_CFG" ]; then
    cat > "$ACLI_CFG" <<EOF
board_manager:
  additional_urls:
    - $ESP32_URL
EOF
fi

# ── 3. ESP32 Arduino core ─────────────────────────────────────────────────────

if ! "$ACLI" core list --config-file "$ACLI_CFG" 2>/dev/null | grep -q "esp32:esp32"; then
    echo "[setup] Installing esp32:esp32 core (~200 MB, takes a few minutes)..."
    "$ACLI" core update-index --config-file "$ACLI_CFG" >/dev/null
    "$ACLI" core install esp32:esp32 --config-file "$ACLI_CFG"
fi
echo "[OK]  esp32:esp32 core present"

# ── 4. Port check ─────────────────────────────────────────────────────────────

if [ ! -c "$PORT" ]; then
    echo ""
    echo "[ERROR] Port $PORT not found."
    echo "  Connected serial devices:"
    ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null | sed 's/^/    /' || echo "    (none)"
    echo "  Try:  ./flash.sh /dev/ttyUSB0"
    exit 1
fi

# ── 5. Chip info ──────────────────────────────────────────────────────────────

echo ""
echo "── Chip ─────────────────────────────────────────────────────────────"
ESP flash_id 2>&1 | grep -E "Chip is|MAC:|Detected flash|Crystal" | sed 's/^/  /' || true

# ── 6. Compile ────────────────────────────────────────────────────────────────

echo ""
echo "── Compiling ────────────────────────────────────────────────────────"
mkdir -p "$BUILD"
"$ACLI" compile \
    --fqbn "$FQBN" \
    --build-path "$BUILD" \
    --config-file "$ACLI_CFG" \
    --warnings none \
    "$SKETCH"

APP_BIN="$BUILD/neckquest_s3.ino.bin"
BOOT_BIN="$BUILD/neckquest_s3.ino.bootloader.bin"
PART_BIN="$BUILD/neckquest_s3.ino.partitions.bin"
echo "[OK]  Compiled  ($(du -sh "$APP_BIN" | cut -f1))"

# ── 7. Locate boot_app0.bin ───────────────────────────────────────────────────

ARDUINO_DATA=$("$ACLI" config get directories.data --config-file "$ACLI_CFG" 2>/dev/null | tr -d '[:space:]')
[ -z "$ARDUINO_DATA" ] && ARDUINO_DATA="$HOME/.arduino15"
BOOT_APP0=$(find "$ARDUINO_DATA/packages/esp32" -name "boot_app0.bin" 2>/dev/null | head -1)
if [ -z "$BOOT_APP0" ]; then
    echo "[ERROR] boot_app0.bin not found: is the esp32 core installed?"
    exit 1
fi

# ── 8. Flash ──────────────────────────────────────────────────────────────────

echo ""
echo "── Flash plan ───────────────────────────────────────────────────────"
printf "  0x00000  bootloader      %s\n" "$(du -sh "$BOOT_BIN"  | cut -f1)"
printf "  0x08000  partitions      %s  (custom: spiffs 9.9 MB)\n" "$(du -sh "$PART_BIN"  | cut -f1)"
printf "  0x0e000  boot_app0       %s\n" "$(du -sh "$BOOT_APP0" | cut -f1)"
printf "  0x10000  firmware        %s\n" "$(du -sh "$APP_BIN"   | cut -f1)"
echo "─────────────────────────────────────────────────────────────────────"
read -rp "  Flash? [y/N] " confirm
[[ "${confirm,,}" == y* ]] || { echo "  Aborted."; exit 0; }

echo ""
ESP --before default-reset --after hard-reset write-flash \
    0x00000 "$BOOT_BIN" \
    0x08000 "$PART_BIN" \
    0x0e000 "$BOOT_APP0" \
    0x10000 "$APP_BIN"

# ── 9. Verify device boots ────────────────────────────────────────────────────

echo ""
echo "── Waiting for device (up to 40 s) ─────────────────────────────────"
DEVICE_IP="${NECKQUEST_IP:-192.168.1.8}"
TOTAL_BYTES=0
for i in $(seq 1 20); do
    sleep 2
    TOTAL_BYTES=$(curl -sf --max-time 3 "http://$DEVICE_IP/status" \
        2>/dev/null \
        | python3 -c "import sys,json; print(json.load(sys.stdin).get('total_bytes',0))" \
        2>/dev/null || echo 0)
    [ "${TOTAL_BYTES:-0}" -gt 5000000 ] && break
    printf "  [%2ds] waiting... total_bytes=%s\n" "$((i*2))" "${TOTAL_BYTES:-?}"
done

echo ""
if [ "${TOTAL_BYTES:-0}" -gt 5000000 ]; then
    TOTAL_MB=$(python3 -c "print(f'{$TOTAL_BYTES/1048576:.1f}')")
    echo "╔══════════════════════════════════════════════════════════════════╗"
    echo "║  Done!  LittleFS: $TOTAL_BYTES bytes ($TOTAL_MB MB)             ║"
    echo "║  http://$DEVICE_IP     http://neckquest.local           ║"
    echo "╚══════════════════════════════════════════════════════════════════╝"
else
    echo "╔══════════════════════════════════════════════════════════════════╗"
    echo "║  Flash done, but device not yet reachable at $DEVICE_IP  ║"
    echo "║  - Check WiFi credentials in config.h                           ║"
    echo "║  - Open Serial Monitor at 115200 to see boot log                ║"
    echo "║  - Override IP:  NECKQUEST_IP=x.x.x.x ./flash.sh               ║"
    echo "╚══════════════════════════════════════════════════════════════════╝"
fi
echo ""
