#!/bin/bash
# Container entrypoint for the VSCapture capture service (LAN mode).
# Environment:
#   MONITOR_IP  - IP of the Philips IntelliVue monitor (required)
#   MONITOR_TZ  - informational here; timestamp conversion happens in the worker
#   WAVESET     - VSCapture waveform set (default 12 = all)
#   INTERVAL    - numerics export interval in seconds (default 1)
#   SCALE       - VSCapture scale option (default 2)
#   DEVID       - device id used in file names / MQTT topics (default mp50)
#
# Recovery timing (seconds, whole numbers; WOR-938). The defaults keep a ~30 s
# Wi-Fi drop of the monitor bridge to a hole of under ~45 s:
#   NO_DATA_LIMIT     - recycle a capture that is alive but has written no
#                       export file for this long (default 15; raised to
#                       INTERVAL+10 when WAVESET=0, since only numerics flow)
#   NO_DATA_CHECK     - how often the watchdog looks (default 2)
#   QUICK_RETRY_DELAY - pause before relaunching after a run that HAD data and
#                       then stalled or timed out (default 2): the link dropped,
#                       and the monitor dropped the association with it
#   ASSOC_TIMEOUT     - long cooldown so the monitor can drop an association we
#                       cut while it was live (settings change, container stop)
#                       or one that a relaunch could not get data through
#                       (default 90)
#   OFFLINE_POLL      - pause between pings while the monitor is unreachable
#                       (default 2; ping itself waits up to 2 s)
#
# The env values are bootstrap defaults. The dashboard's capture settings are
# written by the worker to $CONFIG_FILE (key=value) on the shared volume; the
# file is re-read before every launch and a watcher recycles the capture when
# it changes, so settings apply without recreating the container.
#
# Same lifecycle rules as the host wrapper (vscc-capture-loop.sh):
#  - ping before launching, so we idle while the monitor is off
#  - recycle on UDP timeout (awk pipe) or silent hang (no-data watchdog)
#  - stamp abrupt stops and wait out the monitor's association timeout
# (The host wrapper still uses the old flat 60 s watchdog + 90 s cooldown.)
# Plus the hourly export-file cleanup that cron does on a host install.

set -u
DEVICE_IP="${MONITOR_IP:?Set MONITOR_IP to the monitor IP, e.g. MONITOR_IP=192.168.1.215}"
WAVESET="${WAVESET:-12}"
INTERVAL="${INTERVAL:-1}"
SCALE="${SCALE:-2}"
DEVID="${DEVID:-mp50}"
# VSCC_DATA_DIR / VSCC_BIN_DIR exist for tests/test_capture_entrypoint.py.
DATA_DIR="${VSCC_DATA_DIR:-/data}"
BIN_DIR="${VSCC_BIN_DIR:-/opt/vscapture}"
CONFIG_FILE="$DATA_DIR/vscc-capture-config.conf"
KILL_STAMP="$DATA_DIR/.vscc-abrupt-stop"

int_env() {
    # int_env NAME DEFAULT: echo $NAME if it is a whole number, else DEFAULT.
    local v="${!1:-}"
    if [ -z "$v" ]; then echo "$2"
    elif echo "$v" | grep -qE '^[0-9]+$'; then echo "$v"
    else echo "[Capture] Ignoring $1='$v' (not a whole number), using $2" >&2; echo "$2"
    fi
}
ASSOC_TIMEOUT=$(int_env ASSOC_TIMEOUT 90)
NO_DATA_LIMIT=$(int_env NO_DATA_LIMIT 15)
NO_DATA_CHECK=$(int_env NO_DATA_CHECK 2)
QUICK_RETRY_DELAY=$(int_env QUICK_RETRY_DELAY 2)
OFFLINE_POLL=$(int_env OFFLINE_POLL 2)
[ "$NO_DATA_CHECK" -ge 1 ] || NO_DATA_CHECK=1

# VSCapture writes its exports next to its working set; keep binaries and data
# together on the volume, mirroring the host install's VSCapture/ directory.
# Use -u (update if newer/missing), NOT -n (never overwrite): otherwise an image
# upgrade leaves the OLD VSCapture binaries on a pre-existing volume forever.
cp -u "$BIN_DIR"/* "$DATA_DIR"/ 2>/dev/null || true
cd "$DATA_DIR"

cfg_get() { sed -n "s/^$1=//p" "$CONFIG_FILE" 2>/dev/null | head -1 | tr -d '[:space:]'; }

read_config() {
    # Effective settings: env defaults overridden by the dashboard-managed
    # config file. Values are regex-checked here too — the file lives on a
    # shared volume and could be edited by hand.
    CFG_IP="$DEVICE_IP" CFG_INTERVAL="$INTERVAL" CFG_WAVESET="$WAVESET" CFG_SCALE="$SCALE" CFG_DEVID="$DEVID"
    [ -f "$CONFIG_FILE" ] || return 0
    local v
    v=$(cfg_get monitor_ip); echo "$v" | grep -qE '^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$' && CFG_IP="$v"
    v=$(cfg_get interval);   echo "$v" | grep -qE '^(1|10|60|300)$' && CFG_INTERVAL="$v"
    v=$(cfg_get waveset);    echo "$v" | grep -qE '^([0-9]|1[0-2])$' && CFG_WAVESET="$v"
    v=$(cfg_get scale);      echo "$v" | grep -qE '^[12]$' && CFG_SCALE="$v"
    v=$(cfg_get devid);      echo "$v" | grep -qE '^[A-Za-z0-9_-]{1,32}$' && CFG_DEVID="$v"
}

newest_export_mtime() {
    # Newest mtime over every export file VSCapture writes: the numerics JSON
    # and the per-signal wave CSVs. Watching all of them (not just the JSON)
    # means a numerics-only pause while waves still flow is not a "no data".
    local newest=0 m f
    for f in "$DATA_DIR"/DataExportVSC.json "$DATA_DIR"/NOM_*WaveExport.csv; do
        [ -e "$f" ] || continue
        m=$(stat -c %Y "$f" 2>/dev/null) || continue
        [ "$m" -gt "$newest" ] && newest=$m
    done
    echo "$newest"
}

kill_capture() {
    pkill -KILL -f "VSCaptureMP.dll" 2>/dev/null
    pkill -KILL -f "VSCaptureCLI.dll" 2>/dev/null
}

terminate() {
    echo "[Capture] Stop requested. Terminating capture process..."
    date +%s > "$KILL_STAMP"
    pkill -TERM -f "VSCaptureMP.dll" 2>/dev/null
    pkill -TERM -f "VSCaptureCLI.dll" 2>/dev/null
    sleep 2
    pkill -KILL -f "VSCaptureMP.dll" 2>/dev/null
    pkill -KILL -f "VSCaptureCLI.dll" 2>/dev/null
    exit 0
}
trap terminate TERM INT

echo "[Capture] Container started. Monitor: $DEVICE_IP, waveset: $WAVESET"

# Hourly export-file cleanup (replaces the host cron job). It truncates the
# export files to their newest 20 MiB, skipping any run while the capture
# is live (an export file written in the last 10 min).
(
    while true; do
        sleep 3600
        VSC_CAPTURE_DIR="$DATA_DIR" python3 /opt/vscc-file-cleanup.py || true
    done
) &

if [ -f "$KILL_STAMP" ]; then
    last=$(cat "$KILL_STAMP" 2>/dev/null || echo 0)
    age=$(( $(date +%s) - last ))
    if [ "$age" -ge 0 ] && [ "$age" -lt "$ASSOC_TIMEOUT" ]; then
        wait_s=$(( ASSOC_TIMEOUT - age ))
        echo "[Capture] Previous stop was ${age}s ago. Waiting ${wait_s}s for the monitor to drop the stale association..."
        sleep "$wait_s" &
        wait $!
    fi
    rm -f "$KILL_STAMP"
fi

MONITOR_STATE=unknown
while true; do
    read_config
    CONFIG_MTIME=$(stat -c %Y "$CONFIG_FILE" 2>/dev/null || echo 0)
    if ping -c 1 -W 2 "$CFG_IP" > /dev/null 2>&1; then
        MONITOR_STATE=online
        echo "[Capture] Monitor ($CFG_IP) is ONLINE. Launching capture (interval ${CFG_INTERVAL}s, waveset $CFG_WAVESET, scale $CFG_SCALE, devid $CFG_DEVID)..."

        # A numerics-only capture writes once per INTERVAL, so the no-data
        # limit must exceed it; with waves on, the CSVs update every second.
        limit=$NO_DATA_LIMIT
        if [ "$CFG_WAVESET" = 0 ] && [ "$limit" -lt $(( CFG_INTERVAL + 10 )) ]; then
            limit=$(( CFG_INTERVAL + 10 ))
        fi
        LAUNCH_TS=$(date +%s)

        CMD="dotnet VSCaptureCLI.dll --devices 1 --device1type 1 --device1model 1 --device1arg '-mode 2 -port $CFG_IP -interval $CFG_INTERVAL -export 4 -devid $CFG_DEVID  -waveset $CFG_WAVESET -scale $CFG_SCALE'"

        ( script -q -c "$CMD" /dev/null | awk '{print} /Connection timed out/{print "[Capture] UDP timeout detected. Forcing restart..."; fflush(); exit}' ) &
        PIPE_PID=$!

        # No-data watchdog: the first check comes `limit` seconds after the
        # launch (association + first export take ~4 s), then every
        # NO_DATA_CHECK seconds, so a stall is caught limit..limit+check
        # seconds after the last write.
        (
            sleep "$limit"
            while kill -0 "$PIPE_PID" 2>/dev/null; do
                last=$(newest_export_mtime)
                [ "$last" -lt "$LAUNCH_TS" ] && last=$LAUNCH_TS
                if [ $(( $(date +%s) - last )) -ge "$limit" ]; then
                    echo "[Capture] Capture alive but no data for ${limit}s. Recycling..."
                    kill_capture
                    break
                fi
                sleep "$NO_DATA_CHECK"
            done
        ) &
        WATCH_PID=$!

        # Config watcher: recycle the capture when the dashboard applies new
        # settings (the main loop re-reads the file and cools down as usual).
        (
            while kill -0 "$PIPE_PID" 2>/dev/null; do
                cur=$(stat -c %Y "$CONFIG_FILE" 2>/dev/null || echo 0)
                if [ "$cur" != "$CONFIG_MTIME" ]; then
                    echo "[Capture] Capture settings changed. Recycling capture process..."
                    kill_capture
                    break
                fi
                sleep 10
            done
        ) &
        CFGWATCH_PID=$!

        wait "$PIPE_PID"
        kill "$WATCH_PID" "$CFGWATCH_PID" 2>/dev/null
        # The awk path can leave VSCapture running; make sure the old capture
        # is gone before a quick relaunch.
        kill_capture

        # How long to wait before the next launch (WOR-938):
        #  - settings changed: we cut a LIVE association, so wait it out;
        #  - the run had data, then stalled or timed out: the link dropped and
        #    the monitor dropped the association too (it answers "connection
        #    refused" afterwards), so relaunch right away;
        #  - the run never got data: the monitor still holds a stale
        #    association (or refused), so wait it out. A failed quick retry
        #    lands here, which caps its cost at one extra watchdog period.
        if [ "$(stat -c %Y "$CONFIG_FILE" 2>/dev/null || echo 0)" != "$CONFIG_MTIME" ]; then
            cooldown=$ASSOC_TIMEOUT
            echo "[Capture] Capture exited after a settings change. Cooling down ${cooldown}s so the monitor can drop the association..."
        elif [ "$(newest_export_mtime)" -ge "$LAUNCH_TS" ]; then
            cooldown=$QUICK_RETRY_DELAY
            echo "[Capture] Capture exited after receiving data. Retrying in ${cooldown}s..."
        else
            cooldown=$ASSOC_TIMEOUT
            echo "[Capture] Capture exited without any data (stale association?). Cooling down ${cooldown}s so the monitor can drop it..."
        fi
        sleep "$cooldown" &
        wait $!
    else
        if [ "$MONITOR_STATE" != offline ]; then
            echo "[Capture] Monitor ($CFG_IP) is OFFLINE. Ping failed. Waiting (checking every ~$(( OFFLINE_POLL + 2 ))s)..."
        fi
        MONITOR_STATE=offline
        sleep "$OFFLINE_POLL" &
        wait $!
    fi
done
