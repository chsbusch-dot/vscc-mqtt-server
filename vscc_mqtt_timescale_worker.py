import asyncio
import json
import os
import re
import shutil
import tempfile
from array import array
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from zoneinfo import ZoneInfo

import aiofiles
import aiomqtt
import asyncpg
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Gauge,
    generate_latest,
)

# --- Configuration ---

BASE_DIR = Path(os.getenv("VSC_DATA_DIR", Path(__file__).resolve().parent / "VSCapture"))
MQTT_BROKER = os.getenv("MQTT_BROKER", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", 1883))
DB_DSN = os.getenv("DB_DSN", "postgresql://postgres:password@127.0.0.1:5432/telemetry")
WAVEFORM_DISCONNECT_TIMEOUT = 3.0  # Seconds

# MQTT publisher resilience (WOR-840). The worker is a PUBLISHER only, and
# aiomqtt does not auto-reconnect: once the single client dies (e.g. the EMQX
# container is recreated on its own) nothing revives it, so the worker goes
# silently mute while still reporting healthy. mqtt_connection_manager reconnects
# with capped backoff, and a keepalive publish every MQTT_PROBE_INTERVAL forces a
# silent broker drop to surface even when no patient data is flowing (an idle
# qos=0 publisher never notices the socket is gone otherwise).
MQTT_PROBE_INTERVAL = float(os.getenv("MQTT_PROBE_INTERVAL", "5"))   # keepalive publish cadence
MQTT_RECONNECT_BASE = float(os.getenv("MQTT_RECONNECT_BASE", "2"))   # backoff step, seconds
MQTT_RECONNECT_MAX = float(os.getenv("MQTT_RECONNECT_MAX", "30"))    # backoff ceiling, seconds
MQTT_STATUS_TOPIC = os.getenv("MQTT_STATUS_TOPIC", "mp50/_worker/status")

# --- File & Topic Mapping ---
#
# Numerics: DataExportVSC.json carries EVERY parameter PhysioID, so any new
# numeric (e.g. a BIS index from a newly-connected module) is already picked up
# by the JSON tailer with no code change.
#
# Waveforms: one CSV per signal (NOM_<id>WaveExport.csv). Rather than hardcode a
# list, we DISCOVER them by glob and keep scanning, so new modules (BIS EEG,
# capnography, ABP, ...) stream live the moment they appear.

NUMERICS_CONFIG = {
    "path": BASE_DIR / "DataExportVSC.json",
    "type": "json",
    "topic": "mp50/VitalSigns",
    "physio_id": None,
}

WAVE_GLOB = "NOM_*WaveExport.csv"

# Friendly short topic names for the common waves (keeps existing dashboard
# subscriptions working). Unknown waves fall back to a slug derived from the
# PhysioID, so the dashboard can wildcard-subscribe to mp50/HF-#.
WAVE_TOPIC_ALIASES = {
    "NOM_ECG_ELEC_POTL_II": "HF-ECG",
    "NOM_PLETH": "HF-PLETH",
    "NOM_RESP": "HF-RESP",
}

# ECG waves (every lead, NOM_ECG_ELEC_POTL_*) come in 192-row blocks, one per
# 256 ms: 64 rows of the same lead at 250 Hz about 32 ms early (a redundant
# copy), then the 128 real 500 Hz samples. CSV column 1 is a block counter
# (+2048 per block, constant within it), so the tailer drops the copies at
# ingest and the DB, MQTT and every export hold real samples only (WOR-976).
ECG_PREFIX = "NOM_ECG_ELEC_POTL"
ECG_BLOCK_ROWS = 192
ECG_COPY_ROWS = 64

# EEG (WOR-1008): the MP50 exports its two EEG channels as one wave and one
# numerics set. Each 64-row col1 block of NOM_EEG_ELEC_POTL_CRTX is 32 rows of
# channel 1, then 32 of channel 2 (~125 Hz each), and every EEG numerics poll is
# two DataExportVSC.json lines with the same Relativetimestamp, channel 1 first.
# The tailer keeps the combined series as they were and adds per-channel ones
# alongside, named <PhysioID>_EEG1 / <PhysioID>_EEG2 (wave topics
# mp50/HF-EEG_ELEC_POTL_CRTX_EEG1 / _EEG2, numerics on mp50/VitalSigns).
EEG_PREFIX = "NOM_EEG"
EEG_WAVE_ID = "NOM_EEG_ELEC_POTL_CRTX"
EEG_CHANNELS = 2
EEG_CHANNEL_ROWS = 32


def eeg_channel_id(physio_id: str, channel: int) -> str:
    """NOM_EEG_PWR_SPEC_TOT, 2 -> NOM_EEG_PWR_SPEC_TOT_EEG2"""
    return f"{physio_id}_EEG{channel}"


def physio_id_from_wave_file(path: Path) -> str:
    """NOM_PLETHWaveExport.csv -> NOM_PLETH"""
    suffix = "WaveExport.csv"
    name = path.name
    return name[:-len(suffix)] if name.endswith(suffix) else path.stem


def wave_topic(physio_id: str) -> str:
    short = WAVE_TOPIC_ALIASES.get(physio_id)
    if short is None:
        base = physio_id[4:] if physio_id.startswith("NOM_") else physio_id
        short = "HF-" + base
    return f"mp50/{short}"


def wave_config(path: Path) -> dict[str, Any]:
    physio_id = physio_id_from_wave_file(path)
    return {"path": path, "type": "csv", "topic": wave_topic(physio_id),
            "physio_id": physio_id}

# Global batch buffers for TimescaleDB
numerics_buffer = []
waveforms_buffer = []
db_pool = None
# Newest data timestamp inserted this process-lifetime (data-time axis, UTC).
# Drives the auto-session manager.
last_data_time = None

# --- Observability state (process-lifetime, in-memory) ---
WORKER_START = None                                    # set in lifespan
inserted_totals = {"patient_numerics": 0, "patient_waveforms": 0}
# Per-source (DeviceID) integrity: clock offset, sequence tracking, liveness.
source_state: dict[str, dict[str, Any]] = {}
# Capture liveness thresholds (waveforms keep last_data_time sub-second fresh
# while capturing, so these detect a stalled/stopped capture regardless of the
# numerics interval).
CAPTURE_STALL_S = 15
CAPTURE_OFFLINE_S = 120

def _capture_state(now: datetime):
    if last_data_time is None:
        return "no_data", None
    age = (now - last_data_time).total_seconds()
    if age <= CAPTURE_STALL_S:
        return "live", age
    if age <= CAPTURE_OFFLINE_S:
        return "stalled", age
    return "offline", age

def _track_source_integrity(record: dict[str, Any]):
    """Per-source data-integrity signals, derived purely from the export record:
    - clock offset = host wall-clock stamp (SystemLocalTime) minus monitor
      device stamp (Timestamp): timestamp uncertainty between source and capture.
    - sequence regression = the monitor's monotonic Relativetimestamp going
      backwards, which flags a capture restart / new association."""
    device = record.get("DeviceID") or "unknown"
    st = source_state.setdefault(device, {
        "clock_offset_s": None, "sequence_regressions": 0,
        "last_relativetimestamp": None, "last_seen": None, "samples": 0})
    st["samples"] += 1
    st["last_seen"] = datetime.now(UTC)
    mono = parse_vsc_timestamp(record.get("Timestamp"))
    host = parse_vsc_timestamp(record.get("SystemLocalTime"))
    if mono and host:
        st["clock_offset_s"] = (host - mono).total_seconds()
    try:
        rel = int(record.get("Relativetimestamp"))
        prev = st["last_relativetimestamp"]
        if prev is not None and rel < prev:
            st["sequence_regressions"] += 1
        st["last_relativetimestamp"] = rel
    except (ValueError, TypeError):
        pass

SESSIONS_DIR = Path(os.getenv("SESSIONS_DIR", "/sessions"))
DEFAULT_SETTINGS = {
    "retention_hours": "12",
    "session_gap_minutes": "3",  # data silence that closes a session
}

# --- Utility Functions ---

# VSCapture timestamps are wall-clock time of the capture host, not UTC.
MONITOR_TZ = ZoneInfo(os.getenv("MONITOR_TZ", "America/Los_Angeles"))

# Timezone used ONLY to render the human-readable default session label
# (e.g. "Session 2026-06-13 11:10"). All stored timestamps stay UTC; this is
# cosmetic. Defaults to UTC so the public image is timezone-neutral; set
# SESSION_LABEL_TZ (e.g. America/Los_Angeles) to localize auto-session labels.
# The dashboard's "New session" button sends a browser-local label of its own,
# so this only governs the headless auto-session manager's default labels.
SESSION_LABEL_TZ = ZoneInfo(os.getenv("SESSION_LABEL_TZ", "UTC"))

def _default_session_label(now_utc: datetime) -> str:
    """Default 'Session <local date/time>' label, localized to SESSION_LABEL_TZ."""
    return f"Session {now_utc.astimezone(SESSION_LABEL_TZ).strftime('%Y-%m-%d %H:%M')}"

def parse_vsc_timestamp(raw_time: str) -> datetime | None:
    if not raw_time: return None
    try: return datetime.strptime(raw_time, "%d-%m-%Y %H:%M:%S.%f").replace(tzinfo=MONITOR_TZ).astimezone(UTC)
    except ValueError:
        try: return datetime.strptime(raw_time, "%d-%m-%Y %H:%M:%S").replace(tzinfo=MONITOR_TZ).astimezone(UTC)
        except ValueError: return None

# --- 1. The Database Batch Worker ---
async def batch_inserter():
    """Wakes up every 1 second, drains the buffers, and executes bulk inserts."""
    global numerics_buffer, waveforms_buffer
    while True:
        await asyncio.sleep(1.0)
        
        numerics_to_insert = numerics_buffer
        numerics_buffer = []
        waveforms_to_insert = waveforms_buffer
        waveforms_buffer = []

        if not numerics_to_insert and not waveforms_to_insert: continue

        try:
            async with db_pool.acquire() as connection:
                if numerics_to_insert:
                    await connection.executemany("INSERT INTO patient_numerics (time, physio_id, value) VALUES ($1, $2, $3)", numerics_to_insert)
                    inserted_totals["patient_numerics"] += len(numerics_to_insert)
                if waveforms_to_insert:
                    await connection.executemany("INSERT INTO patient_waveforms (time, physio_id, value) VALUES ($1, $2, $3)", waveforms_to_insert)
                    inserted_totals["patient_waveforms"] += len(waveforms_to_insert)
            global last_data_time
            newest = max((row[0] for row in numerics_to_insert + waveforms_to_insert), default=None)
            if newest and (last_data_time is None or newest > last_data_time):
                last_data_time = newest
        except Exception as e:
            print(f"Database batch insert error: {e}")

# --- 2. The Generic Async File Tailer ---
async def tail_file(config: dict[str, Any], client: aiomqtt.Client):
    # `client` is the process-wide MqttPublisher in production (a reconnecting
    # handle whose broker client is swapped underneath on every reconnect), so
    # this tailer survives a broker restart without being restarted. Tests pass a
    # fake with the same async publish(topic, payload, qos) shape.
    file_path, file_type, topic = config["path"], config["type"], config["topic"]
    ecg = file_type == "csv" and (config["physio_id"] or "").startswith(ECG_PREFIX)
    eeg = file_type == "csv" and config["physio_id"] == EEG_WAVE_ID
    eeg_topics = {ch: (eeg_channel_id(EEG_WAVE_ID, ch), wave_topic(eeg_channel_id(EEG_WAVE_ID, ch)))
                  for ch in range(1, EEG_CHANNELS + 1)}
    print(f"Waiting for file: {file_path}...")
    while not file_path.exists() or not file_path.is_file(): await asyncio.sleep(1)
    print(f"File found: {file_path}. Tailing live data for topic {topic}...")

    disconnected_sent = False
    loop = asyncio.get_event_loop()

    while True:
        if not file_path.exists():
            await asyncio.sleep(1)
            continue

        try:
            async with aiofiles.open(file_path, encoding="utf-8", errors="ignore") as f:
                await f.seek(0, os.SEEK_END)
                last_size = os.path.getsize(file_path)
                last_ino = os.stat(file_path).st_ino
                # NOTE: monotonic clock, function-LOCAL — deliberately NOT the
                # module-global `last_data_time` (UTC datetime, which drives
                # sessions/capture-state). Distinct name so the two never cross.
                last_read_monotonic = loop.time()
                # ECG block state, fresh on every (re)open: the block this open
                # joins mid-way is dropped whole, its copy rows can't be told apart.
                blk_id, blk_ok, blk_i = None, False, 0
                # EEG numerics poll state, same rule: the poll this open joins
                # mid-way gets no per-channel rows (its first line may be channel 2).
                eeg_rel, eeg_ok, eeg_n = None, False, 0

                while True:
                    line = await f.readline()

                    # EOF reached; reading doesn't block, it just returns ""
                    if not line:
                        current_time = loop.time()
                        
                        # 1. Check for Disconnects (Lead Off)
                        if current_time - last_read_monotonic > WAVEFORM_DISCONNECT_TIMEOUT:
                            if file_type == "csv" and not disconnected_sent:
                                print(f"Timeout on {file_path.name}. Sending disconnect signal to {topic}.")
                                null_payload = json.dumps({"value": None, "physio_id": config["physio_id"], "time": datetime.now(UTC).timestamp()})
                                await client.publish(topic, payload=null_payload, qos=0)
                                for ch_id, ch_topic in eeg_topics.values() if eeg else ():
                                    await client.publish(ch_topic, payload=json.dumps({"value": None, "physio_id": ch_id, "time": datetime.now(UTC).timestamp()}), qos=0)
                                disconnected_sent = True
                        
                        # 2. Check for File Rotation (vscc-file-cleanup.py)
                        try:
                            current_size = os.path.getsize(file_path)
                            current_ino = os.stat(file_path).st_ino
                        except OSError:
                            break # File likely deleted, break to re-open loop
                        
                        if current_size < last_size or current_ino != last_ino:
                            print(f"File {file_path.name} rotated or truncated. Re-opening...")
                            break # Break out of inner loop to re-open the fresh file
                            
                        last_size = current_size
                        await asyncio.sleep(0.05) # Prevent CPU spinning
                        continue

                    # We successfully read a line
                    last_read_monotonic = loop.time()
                    disconnected_sent = False
                    line = line.strip()
                    if not line:
                        continue

                    if file_type == "json":
                        try:
                            data_array = json.loads(line)
                            if isinstance(data_array, dict): data_array = [data_array]
                            ch = None
                            if data_array and all(str(r.get("PhysioID", "")).startswith(EEG_PREFIX) for r in data_array):
                                rel = data_array[0].get("Relativetimestamp")
                                if rel is not None:
                                    if rel != eeg_rel: eeg_ok, eeg_rel, eeg_n = eeg_rel is not None, rel, 0
                                    eeg_n += 1
                                    if eeg_ok and eeg_n <= EEG_CHANNELS: ch = eeg_n
                            for record in data_array:
                                _track_source_integrity(record)
                                val_str = record.get("Value", "-")
                                if val_str == "-": continue
                                try: value_float = float(val_str)
                                except (ValueError, TypeError): continue
                                physio_id = record.get("PhysioID")
                                parsed_time = parse_vsc_timestamp(record.get("SystemLocalTime", record.get("Timestamp")))
                                if not physio_id or not parsed_time: continue
                                numerics_buffer.append((parsed_time, physio_id, value_float))
                                payload = json.dumps({"time": parsed_time.timestamp(), "physio_id": physio_id, "value": value_float})
                                await client.publish(topic, payload=payload, qos=0)
                                if ch is not None:
                                    ch_id = eeg_channel_id(physio_id, ch)
                                    numerics_buffer.append((parsed_time, ch_id, value_float))
                                    payload = json.dumps({"time": parsed_time.timestamp(), "physio_id": ch_id, "value": value_float})
                                    await client.publish(topic, payload=payload, qos=0)
                        except Exception as e:
                            print(f"Skipped bad JSON line on {topic}: {e} | {line[:120]!r}")
                    elif file_type == "csv":
                        try:
                            parts = line.split(',')
                            if len(parts) < 4: continue
                            if ecg or eeg:  # rows counted per col1 block, from the first full block on
                                if parts[1] != blk_id: blk_ok, blk_id, blk_i = blk_id is not None, parts[1], 0
                                blk_i += 1
                            if ecg and (not blk_ok or blk_i <= ECG_COPY_ROWS): continue  # keep rows 65..192
                            parsed_time = parse_vsc_timestamp(parts[2])
                            if not parsed_time: continue
                            try: value_float = float(parts[3])
                            except (ValueError, TypeError): continue
                            physio_id = config["physio_id"]
                            waveforms_buffer.append((parsed_time, physio_id, value_float))
                            payload = json.dumps({"time": parsed_time.timestamp(), "physio_id": physio_id, "value": value_float})
                            await client.publish(topic, payload=payload, qos=0)
                            if eeg and blk_ok and blk_i <= EEG_CHANNELS * EEG_CHANNEL_ROWS:  # rows 1..32 -> EEG1, 33..64 -> EEG2
                                ch_id, ch_topic = eeg_topics[(blk_i - 1) // EEG_CHANNEL_ROWS + 1]
                                waveforms_buffer.append((parsed_time, ch_id, value_float))
                                payload = json.dumps({"time": parsed_time.timestamp(), "physio_id": ch_id, "value": value_float})
                                await client.publish(ch_topic, payload=payload, qos=0)
                        except Exception as e:
                            print(f"Skipped bad CSV line on {topic}: {e} | {line[:120]!r}")

        except Exception as e:
            print(f"Error tailing {file_path.name}: {e}")
            await asyncio.sleep(1)

# --- 2b. Waveform Auto-Discovery ---
async def wave_discovery_loop(client: aiomqtt.Client, tailed_paths: set):
    """Periodically scan the data dir for NEW wave-export files (e.g. a module
    like BIS connected mid-session) and launch a tailer for each. Each file is
    tailed once; tail_file itself survives truncation/rotation, so we only spawn
    for paths not already running."""
    while True:
        try:
            for path in sorted(BASE_DIR.glob(WAVE_GLOB)):
                if path in tailed_paths:
                    continue
                tailed_paths.add(path)
                config = wave_config(path)
                print(f"Discovered waveform: {path.name} -> {config['topic']} ({config['physio_id']})")
                asyncio.create_task(tail_file(config, client))
        except Exception as e:
            print(f"Wave discovery error: {e}")
        await asyncio.sleep(10)

# --- 2c. MQTT publisher resilience (WOR-840) ---
class MqttPublisher:
    """A stable publish handle the tailers hold for their whole lifetime.

    The connection manager owns the underlying aiomqtt client and swaps a fresh
    one in here on every (re)connect, so the tailers keep publishing across a
    broker restart WITHOUT being cancelled and restarted. Restarting a tailer
    would re-seek its file to EOF and drop the rows written during the outage;
    here the tail loops never stop, so the DB ingest path (which buffers a row
    BEFORE publishing it) keeps running throughout. While disconnected, publish()
    is a no-op -- only the live MQTT frames are dropped, never the DB rows.
    """

    def __init__(self) -> None:
        self._client: aiomqtt.Client | None = None
        self.connected: bool = False
        self.connects: int = 0           # successful (re)connects this process-lifetime
        self.last_connect: datetime | None = None
        self.last_error: str | None = None

    def bind(self, client: aiomqtt.Client) -> None:
        self._client = client
        self.connected = True
        self.connects += 1
        self.last_connect = datetime.now(UTC)
        self.last_error = None

    def unbind(self, error: BaseException | None = None) -> None:
        self._client = None
        self.connected = False
        if error is not None:
            self.last_error = f"{type(error).__name__}: {error}"

    async def publish(self, topic: str, payload: Any = None, qos: int = 0) -> None:
        client = self._client
        if client is None:
            return  # disconnected: drop the live frame, the DB ingest already has the row
        try:
            await client.publish(topic, payload=payload, qos=qos)
        except aiomqtt.MqttError as e:
            # Trip the manager into reconnecting and flip /api/status to 503.
            self.unbind(e)


# Process-wide publisher handle. Created at import so /api/status works before
# the lifespan starts and under test; the manager (re)binds its client.
mqtt_publisher = MqttPublisher()


async def mqtt_connection_manager(publisher: MqttPublisher) -> None:
    """Own the single publishing client for the whole process: connect, and on
    ANY disconnection recreate the client and rebind `publisher`, with capped
    backoff. The keepalive publish makes a silent broker drop surface within
    MQTT_PROBE_INTERVAL so /api/status (and the container health check) go red."""
    attempt = 0
    while True:
        try:
            async with aiomqtt.Client(MQTT_BROKER, port=MQTT_PORT) as client:
                publisher.bind(client)
                attempt = 0
                print(f"Connected to MQTT broker at {MQTT_BROKER}:{MQTT_PORT} "
                      f"(connection #{publisher.connects}).")
                while publisher.connected:
                    await asyncio.sleep(MQTT_PROBE_INTERVAL)
                    if not publisher.connected:
                        break  # a data publish already detected the drop
                    await client.publish(
                        MQTT_STATUS_TOPIC,
                        payload=json.dumps({"worker": "up", "time": datetime.now(UTC).timestamp()}),
                        qos=0)
        except asyncio.CancelledError:
            publisher.unbind()
            raise
        except Exception as e:
            publisher.unbind(e)
            print(f"MQTT connection lost: {e!r}.")
        else:
            publisher.unbind()
        attempt += 1
        delay = min(MQTT_RECONNECT_MAX, MQTT_RECONNECT_BASE * attempt)
        print(f"Reconnecting to MQTT in {delay:.0f}s...")
        await asyncio.sleep(delay)


# --- 3. Schema bootstrap, App Lifespan & FastAPI ---

# Mirrors vscc-init-timescaledb.sql so the stack also runs without the init.sql
# bind mount (single-file `docker compose up` install). Every statement is
# idempotent; on an already-initialized database this is a no-op.
SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS patient_numerics (
        time TIMESTAMPTZ NOT NULL,
        physio_id TEXT NOT NULL,
        value DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS patient_waveforms (
        time TIMESTAMPTZ NOT NULL,
        physio_id TEXT NOT NULL,
        value DOUBLE PRECISION NOT NULL
    )""",
    "SELECT create_hypertable('patient_numerics', 'time', if_not_exists => TRUE)",
    "SELECT create_hypertable('patient_waveforms', 'time', if_not_exists => TRUE)",
    # 1-day chunks (new chunks only): a kept session pins about a day of chunk
    # instead of a week, since retention drops and keeps whole chunks.
    "SELECT set_chunk_time_interval('patient_numerics', INTERVAL '1 day')",
    "SELECT set_chunk_time_interval('patient_waveforms', INTERVAL '1 day')",
    """CREATE MATERIALIZED VIEW IF NOT EXISTS patient_waveforms_1min
       WITH (timescaledb.continuous) AS
       SELECT physio_id,
              time_bucket('1 minute', time) AS bucket,
              AVG(value) AS avg_value,
              MIN(value) AS min_value,
              MAX(value) AS max_value
       FROM patient_waveforms
       GROUP BY physio_id, bucket""",
    """SELECT add_continuous_aggregate_policy('patient_waveforms_1min',
        start_offset => INTERVAL '1 hour',
        end_offset   => INTERVAL '1 minute',
        schedule_interval => INTERVAL '5 minutes',
        if_not_exists => TRUE)""",
    # No stock retention policy here: apply_retention() installs the keep-aware
    # retention job once the sessions table below exists.
    # Sessions: time-range metadata over the data axis (no per-row tagging).
    """CREATE TABLE IF NOT EXISTS sessions (
        id SERIAL PRIMARY KEY,
        label TEXT NOT NULL DEFAULT '',
        subject_code TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        started_at TIMESTAMPTZ NOT NULL,
        ended_at TIMESTAMPTZ
    )""",
    # keep = true exempts the chunks under a session from retention.
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS keep BOOLEAN NOT NULL DEFAULT FALSE",
    """CREATE TABLE IF NOT EXISTS vscc_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    # Annotations: timestamped event markers (e.g. "intubation", "drug given")
    # on the data-time axis, optionally tied to a session.
    """CREATE TABLE IF NOT EXISTS annotations (
        id SERIAL PRIMARY KEY,
        time TIMESTAMPTZ NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        session_id INTEGER REFERENCES sessions(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS annotations_time_idx ON annotations (time)",
]

async def ensure_schema(pool):
    failures = 0
    async with pool.acquire() as connection:
        for stmt in SCHEMA_STATEMENTS:
            try:
                await connection.execute(stmt)
            except Exception as e:
                failures += 1
                print(f"Schema bootstrap statement failed (continuing): {e}")
    if failures:
        print(f"Database schema bootstrap finished with {failures}/{len(SCHEMA_STATEMENTS)} "
              f"statement(s) failing — see errors above.")
    else:
        print("Database schema verified.")

@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_pool, WORKER_START
    WORKER_START = datetime.now(UTC)
    while True:
        try:
            db_pool = await asyncpg.create_pool(DB_DSN)
            print("Connected to TimescaleDB.")
            break
        except Exception as e:
            print(f"Database connection failed: {e}. Retrying in 5s...")
            await asyncio.sleep(5)
    await ensure_schema(db_pool)
    # Apply persisted settings (e.g. user-configured retention) on every boot.
    try:
        await apply_retention(int((await get_settings())["retention_hours"]))
    except Exception as e:
        print(f"Could not apply persisted retention setting: {e}")
    # Mirror persisted capture settings to the shared config file (survives
    # volume recreation; no-op while the user never changed capture settings).
    try:
        if any(k.startswith("capture_") for k in await get_settings()):
            _write_capture_config_file(await _capture_settings())
    except Exception as e:
        print(f"Could not write capture config file: {e}")
    
    # The tailers publish through a stable handle (mqtt_publisher); the broker
    # client behind it is owned and (re)connected by mqtt_connection_manager, so
    # the tailers are started ONCE and survive a broker restart (WOR-840). We no
    # longer gate startup on the first MQTT connect: the worker serves HTTP
    # immediately, and /api/status reports mqtt_connected=false (HTTP 503, which
    # trips the container health check) until the broker is reachable. At boot
    # EMQX can take ~15s longer than this container; the compose health check's
    # start_period covers that window.
    tasks = [
        asyncio.create_task(batch_inserter()),
        asyncio.create_task(session_manager()),
        asyncio.create_task(gap_watchdog()),
        asyncio.create_task(mqtt_connection_manager(mqtt_publisher)),
        # Numerics: one fixed JSON tailer (carries every parameter PhysioID).
        asyncio.create_task(tail_file(NUMERICS_CONFIG, mqtt_publisher)),
        # Waveforms: discovered dynamically so new modules stream with no code change.
        asyncio.create_task(wave_discovery_loop(mqtt_publisher, set())),
    ]
    print("Launched MQTT connection manager + numerics tailer + waveform "
          "auto-discovery + DB batch worker + watchdog.")
    try:
        yield
    finally:
        print("Shutting down... Cancelling background tasks.")
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if db_pool: await db_pool.close()

app = FastAPI(lifespan=lifespan)
# allow_credentials stays False: the API uses no cookies/auth, and "*" origins
# with credentials is both an invalid combination and a needless exposure for a
# service the README flags as PHI-bearing.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])

@app.get("/api/historic/{range_minutes}")
async def get_historic_data(range_minutes: int):
    """
    The React UI hits this when zooming out past the live window.
    range_minutes is coerced to int by FastAPI, so it is safe to inline.
    """
    # Clamp to a sane window: negatives produce a future (empty) window, and an
    # unbounded value would full-scan the whole hypertable on an open endpoint.
    range_minutes = max(1, min(int(range_minutes), 10080))  # 1 minute .. 7 days
    query = f"""
        SELECT time, physio_id, value
        FROM patient_numerics
        WHERE time >= NOW() - INTERVAL '{range_minutes} minutes'
        ORDER BY time ASC
    """

    async with db_pool.acquire() as connection:
        records = await connection.fetch(query)

    # Format for the React charting engine
    history = {}
    for r in records:
        pid = r['physio_id']
        if pid not in history:
            history[pid] = []
        # Standardize on Unix Epoch Seconds (Float)
        history[pid].append({"time": r['time'].timestamp(), "value": r['value']})

    return history

# --- 4. Settings ---

async def get_settings() -> dict[str, str]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT key, value FROM vscc_settings")
    settings = dict(DEFAULT_SETTINGS)
    settings.update({r["key"]: r["value"] for r in rows})
    return settings

# Keep-aware retention. Timescale's stock retention policy drops every chunk past
# the window, kept recordings included, so it is replaced by one daily job that
# drops whole chunks past the window unless a kept session overlaps them.
# vscc_retention_plan() is the decision rule: the job executes its 'drop' rows,
# and calling it by hand is the dry run, e.g.
#   SELECT * FROM vscc_retention_plan('72 hours', now() + interval '1 day');
# Whole chunks only, never row deletes (row order inside a chunk is preserved).
RETENTION_TABLES = ("patient_numerics", "patient_waveforms")
RETENTION_PROC = "vscc_retention_job"

RETENTION_PLAN_SQL = """
CREATE OR REPLACE FUNCTION vscc_retention_plan(drop_after interval, as_of timestamptz DEFAULT now())
RETURNS TABLE (hypertable text, chunk text, range_start timestamptz, range_end timestamptz,
               action text, reason text)
LANGUAGE sql STABLE AS $$
    SELECT c.hypertable_name::text,
           format('%I.%I', c.chunk_schema, c.chunk_name),
           c.range_start, c.range_end,
           CASE WHEN c.range_end <= as_of - drop_after
                THEN CASE WHEN k.ids IS NULL THEN 'drop' ELSE 'keep' END
                ELSE 'in-window' END,
           CASE WHEN c.range_end <= as_of - drop_after
                THEN CASE WHEN k.ids IS NULL THEN 'older than the retention window, no kept session'
                          ELSE 'overlaps kept session ' || k.ids END
                ELSE 'ends inside the retention window' END
    FROM timescaledb_information.chunks c
    -- Kept sessions overlapping [range_start, range_end). ended_at is inclusive
    -- (the last row sits at ended_at). A session still recording (ended_at null)
    -- runs on, which for any droppable chunk is the same as running to now().
    LEFT JOIN LATERAL (
        SELECT string_agg(s.id::text, ',' ORDER BY s.id) AS ids
        FROM sessions s
        WHERE s.keep
          AND s.started_at < c.range_end
          AND COALESCE(s.ended_at, 'infinity') >= c.range_start
    ) k ON TRUE
    WHERE c.hypertable_schema = 'public'
      AND c.hypertable_name IN ('patient_numerics', 'patient_waveforms')
    ORDER BY c.hypertable_name, c.range_start
$$
"""

RETENTION_JOB_SQL = """
CREATE OR REPLACE PROCEDURE vscc_retention_job(job_id int, config jsonb)
LANGUAGE plpgsql AS $$
DECLARE
    drop_after interval := (config->>'drop_after')::interval;
    p record;
BEGIN
    IF drop_after IS NULL OR drop_after <= interval '0' THEN
        RAISE EXCEPTION 'vscc_retention_job: config drop_after must be a positive interval, got %', config;
    END IF;
    FOR p IN SELECT * FROM vscc_retention_plan(drop_after) WHERE action = 'drop' LOOP
        -- Exactly this chunk: drop_chunks takes chunks lying wholly inside the bounds.
        PERFORM drop_chunks(format('public.%I', p.hypertable)::regclass, older_than => p.range_end, newer_than => p.range_start);
        RAISE LOG 'vscc_retention_job: dropped % [%, %)', p.chunk, p.range_start, p.range_end;
    END LOOP;
    -- Then the 1-minute aggregate (WOR-1021). It runs after the raw drops, so
    -- its "raw chunk still holds it" test sees what this run left.
    PERFORM vscc_cagg_retention(drop_after);
END
$$
"""

# Keep-aware retention for the continuous aggregate patient_waveforms_1min
# (WOR-1021). Dropping raw chunks leaves the aggregate's rows in place (its
# refresh window is now-1h..now-1min), so without this it grows forever. Its
# materialization chunks span weeks, so whole-chunk drops would keep nearly
# everything: the rule works per 1-minute bucket instead. A bucket past the
# window goes unless a kept session overlaps it or a raw waveform chunk still
# holds its source rows (so the aggregate never has less than the raw data it
# summarises). Dry run, read only:
#   SELECT action, count(*), sum(rows) FROM vscc_cagg_retention_plan('72 hours') GROUP BY 1;
CAGG_NAME = "patient_waveforms_1min"

CAGG_RETENTION_PLAN_SQL = """
CREATE OR REPLACE FUNCTION vscc_cagg_retention_plan(drop_after interval, as_of timestamptz DEFAULT now())
RETURNS TABLE (bucket timestamptz, rows bigint, action text, reason text)
LANGUAGE sql STABLE AS $$
    WITH raw AS (
        SELECT c.range_start, c.range_end FROM timescaledb_information.chunks c
        WHERE c.hypertable_schema = 'public' AND c.hypertable_name = 'patient_waveforms'
    ), b AS (
        SELECT a.bucket, count(*) AS rows FROM public.patient_waveforms_1min a GROUP BY a.bucket
    )
    SELECT b.bucket, b.rows,
           CASE WHEN b.bucket + interval '1 minute' > as_of - drop_after THEN 'in-window'
                WHEN k.ids IS NOT NULL OR r.held THEN 'keep'
                ELSE 'drop' END,
           CASE WHEN b.bucket + interval '1 minute' > as_of - drop_after THEN 'ends inside the retention window'
                WHEN k.ids IS NOT NULL THEN 'overlaps kept session ' || k.ids
                WHEN r.held THEN 'raw chunk still holds it'
                ELSE 'older than the retention window, no kept session, raw gone' END
    FROM b
    -- Same overlap rule as vscc_retention_plan, on [bucket, bucket + 1 minute).
    LEFT JOIN LATERAL (
        SELECT string_agg(s.id::text, ',' ORDER BY s.id) AS ids
        FROM sessions s
        WHERE s.keep
          AND s.started_at < b.bucket + interval '1 minute'
          AND COALESCE(s.ended_at, 'infinity') >= b.bucket
    ) k ON TRUE
    LEFT JOIN LATERAL (
        SELECT TRUE AS held FROM raw
        WHERE raw.range_start < b.bucket + interval '1 minute' AND raw.range_end > b.bucket
        LIMIT 1
    ) r ON TRUE
    ORDER BY b.bucket
$$
"""

CAGG_RETENTION_SQL = """
CREATE OR REPLACE FUNCTION vscc_cagg_retention(drop_after interval)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    mat regclass;
    deleted bigint;
    c record;
    empty boolean;
BEGIN
    IF drop_after IS NULL OR drop_after <= interval '0' THEN
        RAISE EXCEPTION 'vscc_cagg_retention: drop_after must be a positive interval, got %', drop_after;
    END IF;
    SELECT format('%I.%I', a.materialization_hypertable_schema, a.materialization_hypertable_name)::regclass
      INTO STRICT mat
      FROM timescaledb_information.continuous_aggregates a
     WHERE a.view_schema = 'public' AND a.view_name = 'patient_waveforms_1min';
    -- Rows of 'drop' buckets only. Deleting from the materialization hypertable
    -- logs no invalidation, so no later refresh brings them back.
    EXECUTE format('DELETE FROM %s m WHERE m.bucket IN '
                   '(SELECT p.bucket FROM vscc_cagg_retention_plan($1) p WHERE p.action = ''drop'')', mat)
      USING drop_after;
    GET DIAGNOSTICS deleted = ROW_COUNT;
    RAISE LOG 'vscc_cagg_retention: deleted % aggregate rows', deleted;
    -- Then hand back materialization chunks past the window that are now empty.
    FOR c IN SELECT ch.range_start, ch.range_end FROM timescaledb_information.chunks ch
              WHERE format('%I.%I', ch.hypertable_schema, ch.hypertable_name)::regclass = mat
                AND ch.range_end <= now() - drop_after LOOP
        EXECUTE format('SELECT NOT EXISTS (SELECT 1 FROM %s WHERE bucket >= $1 AND bucket < $2)', mat)
          INTO empty USING c.range_start, c.range_end;
        IF empty THEN
            PERFORM drop_chunks('public.patient_waveforms_1min', older_than => c.range_end, newer_than => c.range_start);
            RAISE LOG 'vscc_cagg_retention: dropped empty aggregate chunk [%, %)', c.range_start, c.range_end;
        END IF;
    END LOOP;
    RETURN deleted;
END
$$
"""

# Manual-refresh guard (WOR-1021). refresh_continuous_aggregate over a range whose
# raw chunks were dropped DELETES the aggregate rows there (tested: 205 rows
# became 104), because it recomputes them from raw data that is gone. Refresh by
# hand only through this procedure, outside a transaction:
#   CALL vscc_refresh_cagg('2026-11-01 00:00+00', '2026-11-02 00:00+00');
# It refuses when any aggregate row in the window has no raw chunk under it.
CAGG_REFRESH_GUARD_SQL = """
CREATE OR REPLACE PROCEDURE vscc_refresh_cagg(window_start timestamptz, window_end timestamptz)
LANGUAGE plpgsql AS $$
DECLARE
    orphan timestamptz;
BEGIN
    IF window_start IS NULL OR window_end IS NULL OR window_start >= window_end THEN
        RAISE EXCEPTION 'vscc_refresh_cagg: need window_start < window_end, got [%, %)', window_start, window_end;
    END IF;
    SELECT min(a.bucket) INTO orphan
      FROM public.patient_waveforms_1min a
     WHERE a.bucket >= window_start AND a.bucket < window_end
       AND NOT EXISTS (
           SELECT 1 FROM timescaledb_information.chunks c
            WHERE c.hypertable_schema = 'public' AND c.hypertable_name = 'patient_waveforms'
              AND c.range_start <= a.bucket AND c.range_end >= a.bucket + interval '1 minute');
    IF orphan IS NOT NULL THEN
        RAISE EXCEPTION 'vscc_refresh_cagg: refused, raw data under the aggregate is gone from % on; '
                        'a refresh would delete those aggregate rows (WOR-1021)', orphan;
    END IF;
    CALL refresh_continuous_aggregate('public.patient_waveforms_1min', window_start, window_end);
END
$$
"""

async def apply_retention(hours: int):
    """Install keep-aware retention for `hours`: the plan function, the job
    procedure and exactly one daily job, with the stock retention policies
    removed. Idempotent and all-or-nothing, so on any error the previous setup
    stays in place. The job is replaced on every call, which runs it once now."""
    hours = int(hours)
    if hours <= 0:
        raise ValueError("retention hours must be positive")
    config = json.dumps({"drop_after": f"{hours} hours"})
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(RETENTION_PLAN_SQL)
            await conn.execute(RETENTION_JOB_SQL)
            await conn.execute(CAGG_RETENTION_PLAN_SQL)
            await conn.execute(CAGG_RETENTION_SQL)
            await conn.execute(CAGG_REFRESH_GUARD_SQL)
            for table in RETENTION_TABLES:
                await conn.execute(f"SELECT remove_retention_policy('{table}', if_exists => TRUE)")
            await conn.execute(
                "SELECT delete_job(job_id) FROM timescaledb_information.jobs "
                "WHERE proc_schema = 'public' AND proc_name = $1", RETENTION_PROC)
            await conn.execute(
                f"SELECT add_job('{RETENTION_PROC}', INTERVAL '1 day', config => $1::jsonb)", config)

@app.get("/api/settings")
async def read_settings():
    settings = await get_settings()
    async with db_pool.acquire() as conn:
        db_bytes = await conn.fetchval("SELECT pg_database_size('telemetry')")
    disk = {}
    try:
        usage = shutil.disk_usage(SESSIONS_DIR if SESSIONS_DIR.exists() else "/")
        disk = {"total_bytes": usage.total, "free_bytes": usage.free}
    except Exception:
        pass
    return {**settings, "db_size_bytes": db_bytes, "disk": disk,
            "sessions_dir": str(SESSIONS_DIR), "parquet_available": _parquet_available()}

@app.put("/api/settings")
async def write_settings(payload: dict[str, Any]):
    allowed = {k: str(v) for k, v in payload.items() if k in DEFAULT_SETTINGS}
    # Validate numeric settings BEFORE persisting — a non-numeric value would
    # otherwise be stored and then break the session manager / retention loop on
    # every tick (it reads these back) until the row is hand-fixed.
    if "retention_hours" in allowed:
        try:
            if int(allowed["retention_hours"]) <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return {"ok": False, "error": "retention_hours must be a positive integer"}
    if "session_gap_minutes" in allowed:
        try:
            if float(allowed["session_gap_minutes"]) <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return {"ok": False, "error": "session_gap_minutes must be a positive number"}
    async with db_pool.acquire() as conn:
        for k, v in allowed.items():
            await conn.execute(
                "INSERT INTO vscc_settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", k, v)
    if "retention_hours" in allowed:
        try:
            await apply_retention(int(allowed["retention_hours"]))
        except Exception as e:
            return {"ok": False, "error": f"settings saved but retention not applied: {e}"}
    return {"ok": True, **allowed}

# --- 4b. Capture service configuration ---
#
# The dashboard edits these; the worker persists them in vscc_settings and
# mirrors them to a plain key=value file on the shared /data volume. The
# capture container re-reads the file before every launch and recycles the
# running capture when it changes (data resumes within ~2 minutes: change
# detection plus the monitor's association cool-down). The file is key=value
# rather than JSON because the capture image only ships python3-minimal,
# which has no json module — plain lines parse with sed/grep.

CAPTURE_CONFIG_FILE = BASE_DIR / "vscc-capture-config.conf"
CAPTURE_DEFAULTS = {
    "monitor_ip": "",     # empty = keep the capture container's MONITOR_IP env
    "interval": "1",      # numerics export interval, seconds
    "waveset": "12",      # VSCapture waveform set (12 = all waves)
    "scale": "2",
    "devid": "mp50",      # device id used in export file names / MQTT topics
}
_IP_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

def _validate_capture(key: str, value: str) -> str | None:
    """Returns an error message, or None when the value is acceptable."""
    if key == "monitor_ip":
        if value == "":
            return None
        m = _IP_RE.match(value)
        return None if m and all(int(o) <= 255 for o in m.groups()) else "monitor_ip must be an IPv4 address"
    if key == "interval":
        return None if value in ("1", "10", "60", "300") else "interval must be 1, 10, 60 or 300 (seconds)"
    if key == "waveset":
        return None if value.isdigit() and 0 <= int(value) <= 12 else "waveset must be 0-12"
    if key == "scale":
        return None if value in ("1", "2") else "scale must be 1 or 2"
    if key == "devid":
        return None if re.match(r"^[A-Za-z0-9_-]{1,32}$", value) else "devid must be 1-32 chars of [A-Za-z0-9_-]"
    return "unknown key"

async def _capture_settings() -> dict[str, str]:
    stored = await get_settings()
    return {k: stored.get(f"capture_{k}", v) for k, v in CAPTURE_DEFAULTS.items()}

def _write_capture_config_file(cfg: dict[str, str]):
    """Atomic write (tmp + rename) so the capture's watcher never sees a torn file."""
    content = "".join(f"{k}={v}\n" for k, v in cfg.items() if v != "")
    CAPTURE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CAPTURE_CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(content)
    os.replace(tmp, CAPTURE_CONFIG_FILE)

@app.get("/api/capture-config")
async def read_capture_config():
    cfg = await _capture_settings()
    return {**cfg, "config_file": str(CAPTURE_CONFIG_FILE)}

@app.put("/api/capture-config")
async def write_capture_config(payload: dict[str, Any]):
    updates = {k: str(payload[k]).strip() for k in CAPTURE_DEFAULTS if k in payload}
    if not updates:
        return {"ok": False, "error": "nothing to update"}
    for k, v in updates.items():
        err = _validate_capture(k, v)
        if err:
            return {"ok": False, "error": err}
    async with db_pool.acquire() as conn:
        for k, v in updates.items():
            await conn.execute(
                "INSERT INTO vscc_settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", f"capture_{k}", v)
    cfg = await _capture_settings()
    try:
        _write_capture_config_file(cfg)
    except Exception as e:
        return {"ok": False, "error": f"settings saved but config file not written: {e}"}
    return {"ok": True, **cfg}

# --- 4c. Observability: status, Prometheus metrics, integrity report ---

METRICS = CollectorRegistry()
def _G(name, doc, labels=None): return Gauge(name, doc, labels or [], registry=METRICS)
M_last_age   = _G("vscc_last_data_age_seconds", "Seconds since the newest data point ingested")
M_db_lag     = _G("vscc_db_lag_seconds", "Seconds between now and the newest row in patient_numerics")
M_db_size    = _G("vscc_db_size_bytes", "TimescaleDB 'telemetry' database size")
M_capture_up = _G("vscc_capture_up", "1 when capture is live (data within the stall threshold)")
M_uptime     = _G("vscc_worker_uptime_seconds", "Worker process uptime")
M_buffer     = _G("vscc_buffer_backlog_rows", "Rows buffered awaiting insert", ["kind"])
M_inserted   = _G("vscc_inserted_rows_total", "Cumulative rows inserted this process-lifetime", ["table"])
M_offset     = _G("vscc_source_clock_offset_seconds", "Host stamp minus monitor stamp, per source", ["device"])
M_seq        = _G("vscc_source_sequence_regressions_total", "Monitor Relativetimestamp regressions, per source", ["device"])

async def _refresh_metrics():
    now = datetime.now(UTC)
    state, age = _capture_state(now)
    M_last_age.set(age if age is not None else -1)
    M_capture_up.set(1 if state == "live" else 0)
    M_uptime.set((now - WORKER_START).total_seconds() if WORKER_START else 0)
    M_buffer.labels(kind="numerics").set(len(numerics_buffer))
    M_buffer.labels(kind="waveforms").set(len(waveforms_buffer))
    for table, n in inserted_totals.items():
        M_inserted.labels(table=table).set(n)
    for dev, s in source_state.items():
        if s["clock_offset_s"] is not None:
            M_offset.labels(device=dev).set(s["clock_offset_s"])
        M_seq.labels(device=dev).set(s["sequence_regressions"])
    try:
        async with db_pool.acquire() as conn:
            db_max = await conn.fetchval("SELECT max(time) FROM patient_numerics")
            db_size = await conn.fetchval("SELECT pg_database_size('telemetry')")
        M_db_lag.set((now - db_max).total_seconds() if db_max else -1)
        M_db_size.set(db_size or 0)
    except Exception as e:
        print(f"metrics db refresh failed: {e}")

@app.get("/metrics")
async def metrics():
    """Prometheus exposition — scrape target for capture state, last-data age,
    DB lag/size, per-source clock offset and sequence regressions."""
    await _refresh_metrics()
    return Response(generate_latest(METRICS), media_type=CONTENT_TYPE_LATEST)

def _sources_view(now: datetime) -> dict[str, Any]:
    return {dev: {
        "clock_offset_seconds": s["clock_offset_s"],
        "sequence_regressions": s["sequence_regressions"],
        "samples_seen": s["samples"],
        "last_seen_age_seconds": (now - s["last_seen"]).total_seconds() if s["last_seen"] else None,
    } for dev, s in source_state.items()}

@app.get("/api/status")
async def status(response: Response):
    """Health snapshot for dashboards/monitoring: capture state, last-data age,
    DB lag, buffer backlog, per-source integrity, MQTT connection state.

    When MQTT is disconnected the worker cannot publish (even though DB ingest
    continues), so this returns HTTP 503 -- that is what flips the container
    health check red while the broker is down (WOR-840). The JSON body is
    unchanged apart from the added `mqtt_connected` field, so dashboards that read
    the body still get every field; only strict HTTP-status consumers react."""
    now = datetime.now(UTC)
    state, age = _capture_state(now)
    db_lag = db_size = None
    try:
        async with db_pool.acquire() as conn:
            db_max = await conn.fetchval("SELECT max(time) FROM patient_numerics")
            db_size = await conn.fetchval("SELECT pg_database_size('telemetry')")
        db_lag = (now - db_max).total_seconds() if db_max else None
    except Exception as e:
        print(f"status db query failed: {e}")
    if not mqtt_publisher.connected:
        response.status_code = 503
    return {
        "capture_state": state,
        "last_data_age_seconds": age,
        "db_lag_seconds": db_lag,
        "db_size_bytes": db_size,
        "worker_uptime_seconds": (now - WORKER_START).total_seconds() if WORKER_START else None,
        "buffer_backlog": {"numerics": len(numerics_buffer), "waveforms": len(waveforms_buffer)},
        "inserted_total": dict(inserted_totals),
        "mqtt_connected": mqtt_publisher.connected,
        "mqtt_reconnects": max(0, mqtt_publisher.connects - 1),
        "mqtt_last_error": mqtt_publisher.last_error,
        "sources": _sources_view(now),
        "thresholds": {"stall_s": CAPTURE_STALL_S, "offline_s": CAPTURE_OFFLINE_S},
    }

@app.get("/api/integrity")
async def integrity_report():
    """Live per-source data-integrity report: clock offset (host SystemLocalTime
    minus monitor Timestamp — timestamp uncertainty between source and capture)
    and sequence regressions (monitor counter going backwards = capture restart).
    Per-session data-loss statistics live under /api/sessions/{id}/quality."""
    now = datetime.now(UTC)
    return {
        "generated_at": now.isoformat(),
        "clock_offset_note": "host SystemLocalTime minus monitor Timestamp, seconds",
        "sources": _sources_view(now),
    }

# --- 5. Sessions: auto-managed recording ranges over the data-time axis ---

# Set by POST /api/sessions/{id}/stop (WOR-1035): an explicit stop must not be
# undone by the auto-session manager reopening a session on the next tick while
# the monitor keeps sending. The hold lasts until the capture goes quiet for a
# full session gap (the case is over) or a manual start (POST /api/sessions).
# In-memory only: a worker restart drops it and auto-sessions resume.
_manual_stop_hold = False

def _session_action(now: datetime, last_data: datetime, gap: timedelta,
                    has_open: bool, hold: bool) -> tuple[str | None, bool]:
    """Pure decision for one session_manager tick (data seen this process).
    Returns (action, new_hold): action is "open", "close" or None."""
    quiet = now - last_data > gap
    if quiet:
        # A full data gap ends the case: release any manual-stop hold.
        return ("close" if has_open else None), False
    if not has_open and not hold:
        return "open", hold
    return None, hold

async def session_manager():
    """Opens a session when data starts flowing, closes it after a configurable
    silence (monitor off / case over). Runs forever; survives DB hiccups."""
    global _manual_stop_hold
    while True:
        await asyncio.sleep(10)
        try:
            settings = await get_settings()
            gap = timedelta(minutes=float(settings["session_gap_minutes"]))
            now = datetime.now(UTC)
            async with db_pool.acquire() as conn:
                open_row = await conn.fetchrow("SELECT id, started_at FROM sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1")
                if last_data_time is None:
                    # No data this process-lifetime; close any stale open session at its last known data.
                    if open_row:
                        last = await conn.fetchval("SELECT max(time) FROM patient_numerics") or open_row["started_at"]
                        await conn.execute("UPDATE sessions SET ended_at = GREATEST($1, started_at) WHERE id=$2", last, open_row["id"])
                        print(f"[Sessions] Closed stale session #{open_row['id']}")
                    continue
                action, _manual_stop_hold = _session_action(
                    now, last_data_time, gap, open_row is not None, _manual_stop_hold)
                if action == "open":
                    row = await conn.fetchrow(
                        "INSERT INTO sessions (label, started_at) VALUES ($1, $2) RETURNING id",
                        _default_session_label(now), last_data_time)
                    print(f"[Sessions] Opened session #{row['id']}")
                elif action == "close" and open_row is not None:
                    await conn.execute("UPDATE sessions SET ended_at = GREATEST($1, started_at) WHERE id=$2", last_data_time, open_row["id"])
                    print(f"[Sessions] Closed session #{open_row['id']} (data gap)")
        except Exception as e:
            print(f"[Sessions] manager error: {e}")

async def gap_watchdog():
    """Logs capture-liveness transitions (live → stalled → offline and back).
    Notification = log + reflected in /api/status; this never alarms (the system
    is research/education only and must not be used for clinical alerting)."""
    prev = "init"
    while True:
        await asyncio.sleep(10)
        now = datetime.now(UTC)
        state, age = _capture_state(now)
        if state != prev:
            detail = f" (no data for {age:.0f}s)" if age is not None else ""
            print(f"[Watchdog] capture {prev} -> {state}{detail}")
            prev = state

def _session_dict(r) -> dict[str, Any]:
    return {"id": r["id"], "label": r["label"], "subject_code": r["subject_code"],
            "notes": r["notes"], "started_at": r["started_at"].timestamp(),
            "ended_at": r["ended_at"].timestamp() if r["ended_at"] else None,
            "recording": r["ended_at"] is None, "keep": bool(r.get("keep", False))}

@app.get("/api/sessions")
async def list_sessions():
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 200")
    return [_session_dict(r) for r in rows]

@app.patch("/api/sessions/{session_id}")
async def update_session(session_id: int, payload: dict[str, Any]):
    fields: dict[str, Any] = {k: str(payload[k]) for k in ("label", "subject_code", "notes") if k in payload}
    # keep = true exempts the session's chunks from retention; false hands them back.
    if "keep" in payload:
        if not isinstance(payload["keep"], bool):
            return {"ok": False, "error": "keep must be true or false"}
        fields["keep"] = payload["keep"]
    if not fields:
        return {"ok": False, "error": "nothing to update"}
    sets = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(fields))
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow(f"UPDATE sessions SET {sets} WHERE id = $1 RETURNING *",
                                session_id, *fields.values())
    return _session_dict(r) if r else {"ok": False, "error": "not found"}

@app.delete("/api/sessions/{session_id}")
async def delete_session(session_id: int, purge_data: bool = True):
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"ok": False, "error": "not found"}
        if r["ended_at"] is None:
            return {"ok": False, "error": "session is recording — cannot delete a live session"}
        if r.get("keep"):
            return {"ok": False, "error": "session is kept — clear keep before deleting it"}
        deleted_rows = 0
        if purge_data:
            for table in ("patient_numerics", "patient_waveforms"):
                res = await conn.execute(f"DELETE FROM {table} WHERE time >= $1 AND time <= $2",
                                         r["started_at"], r["ended_at"])
                deleted_rows += int(res.split()[-1])
        await conn.execute("DELETE FROM sessions WHERE id = $1", session_id)
    return {"ok": True, "deleted_data_rows": deleted_rows}

def _series_rows(rows) -> list[dict]:
    """DB rows -> replay points. Aggregated waveform rows also carry the bucket's
    min/max, so the client can draw the envelope (an averaged ECG is a flat line)."""
    out = []
    for x in rows:
        p = {"time": x["time"].timestamp(), "physio_id": x["physio_id"], "value": float(x["value"])}
        if "min" in x.keys():
            p["min"] = None if x["min"] is None else float(x["min"])
            p["max"] = None if x["max"] is None else float(x["max"])
        out.append(p)
    return out

@app.get("/api/sessions/{session_id}/data")
async def session_data(session_id: int, agg: str = "auto", max_raw_minutes: int = 15,
                       from_ts: float | None = None, to_ts: float | None = None):
    """Session data for chart replay. `agg` selects the resolution:
      raw   — every sample
      1min  — 1-minute averages (waveforms from the continuous aggregate)
      5min  — 5-minute averages (re-bucketed on the fly from the 1-min aggregate)
      auto  — raw for spans <= max_raw_minutes, else 1-min (default; back-compat)
    Numerics are bucketed to the same width for 1min/5min; raw otherwise.

    Optional from_ts/to_ts (epoch seconds) load only that window of the session
    instead of the whole thing — the basis for windowed / level-of-detail loading
    of long recordings. The window is clamped to the session's own range."""
    # Clamp the raw ceiling: it's unauthenticated query input and is the sole gate
    # on the raw-waveform path, so without this an explicit agg=raw with a huge
    # max_raw_minutes would still pull millions of rows (the OOM/DoS the agg cap
    # closes). 60 min of raw is already more than a chart can render.
    max_raw_minutes = max(1, min(int(max_raw_minutes), 60))
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"error": "not found"}
        sess_start = r["started_at"]
        sess_end = r["ended_at"] or datetime.now(UTC)
        # Optional [from_ts, to_ts] window, clamped to the session range. Lets the
        # client load only the visible span + margin of a long recording.
        try:
            win_start = sess_start if from_ts is None else max(sess_start, datetime.fromtimestamp(float(from_ts), UTC))
            win_end = sess_end if to_ts is None else min(sess_end, datetime.fromtimestamp(float(to_ts), UTC))
        except (ValueError, TypeError, OverflowError, OSError):
            return {"error": "from_ts/to_ts must be epoch seconds"}
        if win_end < win_start:
            win_start = win_end  # inverted window -> empty result rather than an error
        span_min = (win_end - win_start).total_seconds() / 60
        # Resolve the effective waveform bucket: explicit for 1min/5min, span-based for auto.
        # asyncpg encodes an interval param from a timedelta (a str raises DataError).
        bucket_td = {"1min": timedelta(minutes=1), "5min": timedelta(minutes=5)}.get(agg)
        # Any request that didn't resolve to an explicit bucket (raw, auto, OR an
        # unknown/typo'd agg) downshifts to 1-min beyond max_raw_minutes, so no
        # request — UI, direct, or malformed — can pull millions of raw rows into
        # one response (an OOM/DoS of the worker). aggregated_waveforms reports it.
        if bucket_td is None and span_min > max_raw_minutes:
            bucket_td = timedelta(minutes=1)
        aggregated = bucket_td is not None

        # Numerics: bucket them to match an explicit 1min/5min request; raw otherwise.
        if agg in ("1min", "5min"):
            numerics = await conn.fetch(
                "SELECT time_bucket($3, time) AS time, physio_id, avg(value) AS value "
                "FROM patient_numerics WHERE time BETWEEN $1 AND $2 GROUP BY 1, physio_id ORDER BY 1",
                win_start, win_end, bucket_td)
        else:
            numerics = await conn.fetch(
                "SELECT time, physio_id, value FROM patient_numerics WHERE time BETWEEN $1 AND $2 ORDER BY time",
                win_start, win_end)

        # Waveforms: 5min re-buckets the 1-min aggregate; 1min/auto read it directly; raw reads samples.
        if agg == "5min":
            waveforms = await conn.fetch(
                "SELECT time_bucket('5 minutes', bucket) AS time, physio_id, avg(avg_value) AS value, "
                "min(min_value) AS min, max(max_value) AS max FROM patient_waveforms_1min WHERE bucket BETWEEN $1 AND $2 GROUP BY 1, physio_id ORDER BY 1",
                win_start, win_end)
        elif aggregated:
            waveforms = await conn.fetch(
                "SELECT bucket AS time, physio_id, avg_value AS value, min_value AS min, max_value AS max "
                "FROM patient_waveforms_1min "
                "WHERE bucket BETWEEN $1 AND $2 ORDER BY bucket", win_start, win_end)
        else:
            waveforms = await conn.fetch(
                "SELECT time, physio_id, value FROM patient_waveforms WHERE time BETWEEN $1 AND $2 ORDER BY time, ctid",
                win_start, win_end)
    # Build the (potentially large) row lists off the event loop so a raw replay
    # doesn't block telemetry ingest and other requests during serialization.
    num_out, wave_out = await asyncio.gather(
        asyncio.to_thread(_series_rows, numerics), asyncio.to_thread(_series_rows, waveforms))
    return {"session": _session_dict(r), "aggregated_waveforms": aggregated,
            "numerics": num_out, "waveforms": wave_out}

def _parquet_available() -> bool:
    try:
        import pyarrow  # noqa: F401
        return True
    except ImportError:
        return False

EXPORT_BATCH = 50_000  # rows per cursor prefetch / parquet batch

def _session_package_dir(r, deidentify: bool = False) -> Path:
    if deidentify:
        # No label (user free-text, may carry PHI) and no date in the name.
        return SESSIONS_DIR / f"deid-session-{r['id']}"
    slug = "".join(c if c.isalnum() or c in "-_" else "-" for c in (r["label"] or "session"))[:60].strip("-") or "session"
    return SESSIONS_DIR / f"{r['started_at'].strftime('%Y%m%d-%H%M')}_{r['id']}_{slug}"

def _refuse_overwrite(existing: Path, what: str) -> None:
    """A re-export after retention dropped rows would replace a complete package
    with a partial one (WOR-1011), so an existing package is never overwritten."""
    raise HTTPException(
        status_code=409,
        detail=f"{what} already exists at {existing}; refusing to overwrite it "
               "(rows may have been pruned since). Move or delete it to re-export.")

async def _export_session_files(session_id: int, deidentify: bool = False,
                                base_dir: Path | None = None,
                                reuse_existing: bool = False) -> dict[str, Any]:
    """Write session.json + numerics/waveforms CSV (and Parquet when pyarrow is
    present). Rows are streamed from the DB with a cursor in fixed-size batches,
    so multi-GB sessions export with flat memory. base_dir overrides SESSIONS_DIR
    (used by download-all to export into a throwaway temp dir).

    deidentify=True produces a share-safe package: timestamps become seconds
    relative to session start (no absolute wall-clock date/time), and the
    user-entered label/subject_code/notes + device context are stripped."""
    pa = pq = None
    if _parquet_available():
        import pyarrow as pa
        import pyarrow.parquet as pq

    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"ok": False, "error": "not found"}
        end = r["ended_at"] or datetime.now(UTC)
        t0 = r["started_at"]
        time_col = "time_rel_s" if deidentify else "time_utc"
        def rel(t): return round((t - t0).total_seconds(), 6)

        out = _session_package_dir(r, deidentify)
        if base_dir is not None:
            out = base_dir / out.name
        elif (out / "session.json").exists():
            if reuse_existing:
                return {"ok": True, "path": str(out), "reused": True}
            _refuse_overwrite(out, "export package")
        out.mkdir(parents=True, exist_ok=True)

        files, counts = [], {}
        for name, table in (("numerics", "patient_numerics"), ("waveforms", "patient_waveforms")):
            count = 0
            writer = None
            if pq:
                ttype = pa.float64() if deidentify else pa.timestamp("us", tz="UTC")
                schema = pa.schema([(time_col, ttype), ("physio_id", pa.string()), ("value", pa.float64())])
                writer = pq.ParquetWriter(out / f"{name}.parquet", schema)
            # Waveform frames share one millisecond stamp; ctid keeps intra-frame
            # samples in the order VSCapture wrote them (see EDF export note).
            order = "time, ctid" if table == "patient_waveforms" else "time"
            with open(out / f"{name}.csv", "w") as f:
                f.write(f"{time_col},physio_id,value\n")
                batch = []
                async with conn.transaction():
                    async for x in conn.cursor(
                            f"SELECT time, physio_id, value FROM {table} WHERE time BETWEEN $1 AND $2 ORDER BY {order}",
                            t0, end, prefetch=EXPORT_BATCH):
                        tcell = rel(x['time']) if deidentify else x['time'].isoformat()
                        f.write(f"{tcell},{x['physio_id']},{x['value']}\n")
                        count += 1
                        if writer:
                            batch.append(x)
                            if len(batch) >= EXPORT_BATCH:
                                writer.write_table(pa.table(
                                    {time_col: [(rel(b["time"]) if deidentify else b["time"]) for b in batch],
                                     "physio_id": [b["physio_id"] for b in batch],
                                     "value": [float(b["value"]) for b in batch]}, schema=schema))
                                batch = []
                if writer:
                    if batch:
                        writer.write_table(pa.table(
                            {time_col: [(rel(b["time"]) if deidentify else b["time"]) for b in batch],
                             "physio_id": [b["physio_id"] for b in batch],
                             "value": [float(b["value"]) for b in batch]}, schema=schema))
                    writer.close()
                    files.append(f"{name}.parquet")
            files.append(f"{name}.csv")
            counts[name] = count
        quality = await _compute_quality(conn, t0, end)
        # Retention truncation: if the earliest surviving row is later than the
        # session start, part of the session has aged out of the DB (retention
        # drops whole chunks oldest-first). Flag it so the package isn't silently
        # mistaken for the complete recording.
        min_surviving = await conn.fetchval(
            "SELECT min(t) FROM ("
            " SELECT min(time) AS t FROM patient_numerics WHERE time BETWEEN $1 AND $2"
            " UNION ALL SELECT min(time) FROM patient_waveforms WHERE time BETWEEN $1 AND $2) q",
            t0, end)
        # Threshold well above normal start-up / export-interval latency (so a
        # complete session isn't mislabelled) but far below the retention window
        # (a truncated session's first surviving row is hours after start).
        partial = bool(min_surviving and (min_surviving - t0).total_seconds() > 600.0)
        retained_from_s = rel(min_surviving) if (partial and min_surviving) else 0.0

    # The quality block carries absolute epoch first_sample/last_sample. In a
    # de-identified package those would recover the exact wall-clock recording
    # time, so relativize them to seconds-from-start like every other timestamp.
    if deidentify:
        t0_epoch = t0.timestamp()
        for grp in ("waveforms", "numerics"):
            for item in quality.get(grp, []):
                for k in ("first_sample", "last_sample"):
                    if item.get(k) is not None:
                        item[k] = round(item[k] - t0_epoch, 6)

    if deidentify:
        meta = {"id": r["id"], "deidentified": True, "duration_s": rel(end),
                "time_format": "seconds from session start"}
    else:
        meta = {**_session_dict(r), "time_format": "ISO 8601 UTC"}
    with open(out / "session.json", "w") as f:
        json.dump({**meta, "exported_at": datetime.now(UTC).isoformat(),
                   "partial": partial, "retained_from_s": retained_from_s,
                   "numeric_rows": counts["numerics"], "waveform_rows": counts["waveforms"],
                   "quality": quality}, f, indent=2)
    files.insert(0, "session.json")
    return {"ok": True, "path": str(out), "files": files, "deidentified": deidentify,
            "partial": partial, "numeric_rows": counts["numerics"], "waveform_rows": counts["waveforms"]}

@app.post("/api/sessions/{session_id}/export")
async def export_session(session_id: int, deidentify: bool = False):
    return await _export_session_files(session_id, deidentify)

@app.get("/api/sessions/{session_id}/download")
async def download_session(session_id: int, deidentify: bool = False):
    """Full data package as a zip, streamed — the browser saves it natively and
    GB-scale packages never have to fit in memory (fresh export to disk, then a
    chunked streaming zip of the directory). deidentify=1 → share-safe package
    (relative timestamps, stripped label/subject/notes)."""
    result = await _export_session_files(session_id, deidentify, reuse_existing=True)
    if not result.get("ok"):
        return result
    import zipfile as _zf

    from zipstream import ZipStream  # zipstream-ng
    out = Path(result["path"])
    zs = ZipStream.from_path(out, compress_type=_zf.ZIP_DEFLATED, compress_level=1)
    return StreamingResponse(iter(zs), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{out.name}.zip"'})

@app.get("/api/sessions/download-all")
async def download_all_sessions(deidentify: bool = False):
    """One zip of every session that still has data, each fresh-exported into a
    throwaway temp dir and only that dir is zipped. This honours `deidentify`
    for the whole bundle (so it can't silently leak PHI), and avoids both
    sweeping stale/leftover folders out of SESSIONS_DIR and clobbering existing
    complete packages with retention-truncated re-exports. The temp dir is
    removed once streaming finishes."""
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, started_at, ended_at FROM sessions ORDER BY id")
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=str(SESSIONS_DIR), prefix="download-all-"))
    try:
        for r in rows:
            end = r["ended_at"] or datetime.now(UTC)
            async with db_pool.acquire() as conn:
                has_data = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM patient_numerics WHERE time BETWEEN $1 AND $2 LIMIT 1)"
                    " OR EXISTS (SELECT 1 FROM patient_waveforms WHERE time BETWEEN $1 AND $2 LIMIT 1)",
                    r["started_at"], end)
            if has_data:
                await _export_session_files(r["id"], deidentify, base_dir=tmp)
        import zipfile as _zf

        from zipstream import ZipStream  # zipstream-ng
        zs = ZipStream(compress_type=_zf.ZIP_DEFLATED, compress_level=1)
        for child in sorted(tmp.iterdir()):
            zs.add_path(child, arcname=child.name)  # session folders at the zip root, no temp-dir prefix
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
        suffix = "-deid" if deidentify else ""

        def stream_then_cleanup():
            try:
                yield from zs
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        return StreamingResponse(stream_then_cleanup(), media_type="application/zip",
                                 headers={"Content-Disposition": f'attachment; filename="vscc-sessions-{stamp}{suffix}.zip"'})
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

@app.post("/api/sessions")
async def create_session(payload: dict[str, Any] | None = None):
    """Manual named 'Start session': closes any open session at the boundary and
    starts recording into a fresh one with optional metadata (label, subject_code,
    notes). Incoming data keeps flowing; only the session metadata boundary moves."""
    payload = payload or {}
    now = datetime.now(UTC)
    label = payload.get("label") or _default_session_label(now)
    subject = str(payload.get("subject_code", ""))
    notes = str(payload.get("notes", ""))
    global _manual_stop_hold
    _manual_stop_hold = False  # a manual start resumes auto-sessions after a stop
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE sessions SET ended_at = GREATEST($1, started_at) WHERE ended_at IS NULL", now)
        r = await conn.fetchrow(
            "INSERT INTO sessions (label, subject_code, notes, started_at) VALUES ($1, $2, $3, $4) RETURNING *",
            label, subject, notes, now)
    return _session_dict(r)

@app.post("/api/sessions/{session_id}/stop")
async def stop_session(session_id: int):
    """Explicit 'Stop recording': closes an open session now. Pairs with the
    named start above; auto-close on data silence still applies as a fallback.
    Holds the auto-session manager off until the next data gap or manual start,
    so a monitor that keeps sending does not reopen a session 10 s later."""
    global _manual_stop_hold
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"ok": False, "error": "not found"}
        if r["ended_at"] is not None:
            return {"ok": False, "error": "session already stopped"}
        r = await conn.fetchrow(
            "UPDATE sessions SET ended_at = GREATEST($1, started_at) WHERE id = $2 RETURNING *",
            now, session_id)
    _manual_stop_hold = True
    return _session_dict(r)

@app.get("/api/sessions/{session_id}/signals")
async def session_signals(session_id: int):
    """Distinct physio_ids in the session's range — drives the UI's metric legend."""
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"error": "not found"}
        end = r["ended_at"] or datetime.now(UTC)
        nums = await conn.fetch(
            "SELECT DISTINCT physio_id FROM patient_numerics WHERE time BETWEEN $1 AND $2 ORDER BY 1",
            r["started_at"], end)
        waves = await conn.fetch(
            "SELECT DISTINCT physio_id FROM patient_waveforms WHERE time BETWEEN $1 AND $2 ORDER BY 1",
            r["started_at"], end)
    return {"numerics": [x["physio_id"] for x in nums],
            "waveforms": [x["physio_id"] for x in waves]}

# --- 6. Capture quality / loss statistics ---
#
# Waveform timestamps arrive frame-stamped: a whole UDP frame of samples shares
# one millisecond stamp (e.g. ECG bursts of 192 rows per ms), so sub-second
# spacing carries no timing information. The IntelliVue sends each wave in
# frames of FRAME_PERIOD_S (1.024 s) of signal with a stable row count (ECG 768,
# Pleth 128, Resp 64 on the MP50), so a 1-second bucket holds one frame and the
# row rate is frame rows / 1.024 (ECG 750/s, Pleth 125/s, Resp 62.5/s). Loss is
# measured against that rate x active span; counting the frame rows per second
# instead read a complete recording as 97.6%. The 1.024 s cadence also leaves
# one 1-second bucket empty about every 42 s, so a gap is two or more empty
# seconds; shorter losses still show in completeness. Numerics get plain counts
# only — many are intermittent by design (NIBP only on inflation), so
# "expected" would be meaningless.

FRAME_PERIOD_S = 1.024

QUALITY_WAVE_SQL = """
WITH b AS (
    SELECT physio_id, time_bucket('1 second', time) AS sec, count(*) AS n
    FROM patient_waveforms WHERE time BETWEEN $1 AND $2
    GROUP BY 1, 2
), g AS (
    SELECT physio_id, sec, n,
           EXTRACT(EPOCH FROM sec - lag(sec) OVER (PARTITION BY physio_id ORDER BY sec)) AS step
    FROM b
)
SELECT physio_id,
       sum(n)::bigint                                     AS samples,
       count(*)::bigint                                   AS seconds_with_data,
       -- 90th percentile of per-second counts: the rows of one frame for any
       -- normal capture (most seconds hold one full frame) but, unlike mode(),
       -- is not thrown off by partial-second counts dominating a very short
       -- capture. The quality report divides it by FRAME_PERIOD_S for the
       -- row rate (ECG rows include the copy rows the EDF export drops).
       percentile_disc(0.9) WITHIN GROUP (ORDER BY n)     AS rate_hz,
       min(sec)                                           AS first_sec,
       max(sec)                                           AS last_sec,
       count(*) FILTER (WHERE step > 2)                   AS gap_count,
       COALESCE(max(step) FILTER (WHERE step > 2) - 1, 0) AS longest_gap_s
FROM g GROUP BY physio_id ORDER BY physio_id
"""

def _wave_quality(r) -> dict[str, Any]:
    """One QUALITY_WAVE_SQL row -> the waveform entry of the quality report."""
    span_s = int((r["last_sec"] - r["first_sec"]).total_seconds()) + 1
    frame_rows = int(r["rate_hz"])
    rate = frame_rows / FRAME_PERIOD_S
    expected = round(rate * span_s)
    samples = int(r["samples"])
    return {
        "physio_id": r["physio_id"],
        "rate_hz": round(rate, 2),
        "frame_rows": frame_rows,
        "samples": samples,
        "expected_samples": expected,
        "missing_samples": max(0, expected - samples),
        "completeness_pct": round(min(100.0, 100.0 * samples / expected), 2) if expected else None,
        "gap_count": int(r["gap_count"]),
        "longest_gap_s": float(r["longest_gap_s"]),
        "first_sample": r["first_sec"].timestamp(),
        "last_sample": r["last_sec"].timestamp() + 1,
    }

async def _compute_quality(conn, started_at, end) -> dict[str, Any]:
    waves = [_wave_quality(r) for r in await conn.fetch(QUALITY_WAVE_SQL, started_at, end)]
    nums = await conn.fetch(
        "SELECT physio_id, count(*) AS samples, min(time) AS first, max(time) AS last "
        "FROM patient_numerics WHERE time BETWEEN $1 AND $2 GROUP BY physio_id ORDER BY physio_id",
        started_at, end)
    return {"waveforms": waves,
            "numerics": [{"physio_id": x["physio_id"], "samples": int(x["samples"]),
                          "first_sample": x["first"].timestamp(), "last_sample": x["last"].timestamp()}
                         for x in nums]}

@app.get("/api/sessions/{session_id}/quality")
async def session_quality(session_id: int):
    """Loss statistics: per-waveform expected vs actual samples, gaps, rates."""
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"error": "not found"}
        end = r["ended_at"] or datetime.now(UTC)
        quality = await _compute_quality(conn, r["started_at"], end)
    return {"session": _session_dict(r), **quality}

# --- 7. EDF export ---
#
# One EDF channel per waveform signal and one EDF record per monitor frame.
# The IntelliVue sends each wave as a burst of rows about every 1.024 s (see
# section 6), stamped on arrival, so the record duration is the frame period
# measured over the session (stamp span / frames), written to the precision
# the 8-char header field allows, and the header rate (samples per record /
# duration) is the true sample rate. Frames go down in arrival order, one per
# record: stamps jitter by tens of ms and single frames arrive up to 0.7 s
# late, so a frame only skips a record when the frames after it agree that
# one is missing (the all-zero record then keeps the gap in place). A short
# frame is zero-padded to the record. The tailer drops the ECG copy rows (see
# ECG_BLOCK_ROWS) at ingest since WOR-976, but older data still holds them:
# each ECG burst is classed by its size (768 rows with copies, 512 without)
# and only in a burst with copies are rows 0..63 of each 192-row block,
# counted from the burst start, dropped. Either way the ECG channel holds real
# samples only (512 per frame, about 499.8 Hz). The EEG wave interleaves two
# channels (see EEG_WAVE_ID): where a session has the per-channel split (since
# WOR-1008) the EDF carries EEG1 and EEG2 instead of the combined wave, older
# sessions keep the combined one. Values are scaled symmetrically
# (digital 0 == physical 0) so the zero filler is honest. Channels stream from
# DB cursors into temp files, then interleave into EDF records, so memory
# stays flat for GB sessions. The export stats (period, rates, copy rows
# dropped, padded samples, all-zero records) also land in waveforms.edf.json.

EDF_DIG_MAX = 32767
EDF_BURST_GAP_S = 0.3   # a stamp step above this starts a new frame burst
EDF_LOOKAHEAD = 5       # frames a missing-frame check looks at
EDF_ECG_COPY_FRAME = 4 * ECG_BLOCK_ROWS                     # 768 rows: an ECG frame stored with its copy rows
EDF_ECG_REAL_FRAME = 4 * (ECG_BLOCK_ROWS - ECG_COPY_ROWS)   # 512: one stored copy-free (since WOR-976)
EDF_ECG_HOLD = 1 << 16  # ECG rows held back while no full burst has told copies from copy-free

def _edf_ascii(value, width: int) -> bytes:
    """Fixed-width space-padded ASCII header field."""
    s = str(value)[:width]
    return s.ljust(width).encode("ascii", "replace")

def _edf_num(value: float, width: int) -> bytes:
    """Numeric header field squeezed into width chars."""
    for fmt in ("%g", "%.5g", "%.4g", "%.3g", "%.2g"):
        s = fmt % value
        if len(s) <= width:
            return s.ljust(width).encode("ascii")
    return f"{value:.1e}"[:width].ljust(width).encode("ascii")

def _edf_duration(period: float) -> str:
    """Record duration for the 8-char header field, with as many decimals as fit."""
    for d in range(6, 0, -1):
        s = f"{period:.{d}f}"
        if len(s) <= 8:
            return s
    return f"{period:.0f}"

class _EdfChannel:
    """One waveform on its way into the EDF. Rows arrive in time order and are
    held a burst at a time; each closed burst's kept samples go to a temp file
    as int16, and its first stamp, row count and kept count are kept to lay the
    frames out once the channel is complete. An ECG burst of EDF_ECG_COPY_FRAME
    rows still carries the copy rows (stored before WOR-976), one of
    EDF_ECG_REAL_FRAME rows is copy-free; a burst of any other size follows the
    last full burst, and those before the first full one wait for it (copy-free
    if none comes within EDF_ECG_HOLD rows)."""

    def __init__(self, physio_id: str, pabs: float, f: BinaryIO):
        self.physio_id = physio_id
        self.pabs = pabs
        self.scale = EDF_DIG_MAX / pabs
        self.ecg = physio_id.startswith(ECG_PREFIX)
        self.f = f
        self.buf = array("h")
        self.burst = array("h")
        self.pending: list[array] = []
        self.copies: bool | None = None
        self.starts: list[float] = []
        self.rows: list[int] = []
        self.kept: list[int] = []
        self.last: float | None = None
        self.copy_rows = 0

    def add(self, t: float, value: float) -> None:
        if self.last is None or t - self.last > EDF_BURST_GAP_S:
            self._close()
            self.starts.append(t)
            self.rows.append(0)
        self.last = t
        self.rows[-1] += 1
        v = int(round(value * self.scale))
        self.burst.append(max(-EDF_DIG_MAX, min(EDF_DIG_MAX, v)))

    def _close(self, final: bool = False) -> None:
        """Pass the burst just ended on, with any held before it, once its class is known."""
        b, self.burst = self.burst, array("h")
        if b:
            if self.ecg and len(b) in (EDF_ECG_COPY_FRAME, EDF_ECG_REAL_FRAME):
                self.copies = len(b) == EDF_ECG_COPY_FRAME
            self.pending.append(b)
        if self.ecg and self.copies is None and not final and sum(map(len, self.pending)) < EDF_ECG_HOLD:
            return
        for p in self.pending:
            keep = p
            if self.ecg and self.copies:
                keep = array("h")
                for j in range(0, len(p), ECG_BLOCK_ROWS): keep.extend(p[j + ECG_COPY_ROWS:j + ECG_BLOCK_ROWS])
                self.copy_rows += len(p) - len(keep)
            self.kept.append(len(keep))
            self.buf.extend(keep)
        self.pending = []
        if final or len(self.buf) >= 1 << 16:
            self.f.write(self.buf.tobytes())
            self.buf = array("h")

    def flush(self) -> None:
        """Close the last burst and write out everything held; call once all rows are in."""
        self._close(final=True)

    def frames(self) -> tuple[int, int, list[float | None], list[int]]:
        """(rows per frame, samples per frame, stamp per frame, samples in each
        frame). Both sizes are the commonest burst size (ties to the larger), as
        stored and as kept; a burst holding more samples, two frames that arrived
        less than EDF_BURST_GAP_S apart, is cut into frames of that size, the
        later ones unstamped so they follow straight on. A burst that kept
        nothing still takes its record."""
        rows, kept = Counter(self.rows), Counter(self.kept)
        frame_rows = max(rows, key=lambda n: (rows[n], n))
        spr = max(1, max(kept, key=lambda n: (kept[n], n)))
        stamps: list[float | None] = []
        counts: list[int] = []
        for s, k in zip(self.starts, self.kept, strict=True):
            for a in range(0, max(k, 1), spr):
                stamps.append(s if a == 0 else None)
                counts.append(min(spr, k - a))
        return frame_rows, spr, stamps, counts

def _edf_place(stamps: list[float | None], r0: int, period: float) -> list[int]:
    """Record index of each frame, the first at r0. Frames take one record each,
    in order. A stamped frame skips records only when it and the frames after it
    all sit more than half a period behind the least-delayed of the frames before
    it (minimums over EDF_LOOKAHEAD frames each way), so a late arrival moves
    nothing while a lost frame leaves its record empty. Anchoring on the recent
    frames, not one grid from the first stamp, keeps a slightly-off period from
    adding up to phantom gaps over hours."""
    recs: list[int] = []
    base: list[float] = []   # stamp - record * period of each stamped frame so far
    r = r0 - 1
    for k, s in enumerate(stamps):
        r += 1
        if s is not None:
            if base:
                ref = min(base[-EDF_LOOKAHEAD:])
                late = min(x - ref - (r + j) * period
                           for j, x in enumerate(stamps[k:k + EDF_LOOKAHEAD]) if x is not None)
                if late > period / 2:
                    r += round(late / period)
            base.append(s - r * period)
        recs.append(r)
    return recs

def _edf_layout(stamps: list[list[float | None]]) -> tuple[float, float, list[list[int]]]:
    """(first frame stamp, frame period, record index per frame) for all channels.
    The period is the stamp span over the record span, pooled over the channels
    and refitted from the placement until that settles; the final placement uses
    the period as the header writes it."""
    firsts = [st[0] for st in stamps]   # a channel's first frame always starts a burst
    t0 = min(s for s in firsts if s is not None)

    def place(period: float) -> list[list[int]]:
        return [_edf_place(st, round(((s or t0) - t0) / period), period)
                for st, s in zip(stamps, firsts, strict=True)]

    def fit(recs: list[list[int]]) -> float:
        span = steps = 0.0
        for st, rc in zip(stamps, recs, strict=True):
            k = max(i for i, s in enumerate(st) if s is not None)
            span += (st[k] or 0.0) - (st[0] or 0.0)
            steps += rc[k] - rc[0]
        return span / steps if steps else FRAME_PERIOD_S

    period = FRAME_PERIOD_S
    recs = place(period)
    for _ in range(5):
        period = fit(recs)
        placed = place(period)
        if placed == recs:
            break
        recs = placed
    return t0, period, place(float(_edf_duration(period)))

def _edf_label(physio_id: str) -> str:
    if physio_id.startswith(EEG_WAVE_ID + "_"): return physio_id[len(EEG_WAVE_ID) + 1:]  # EEG1 / EEG2
    return physio_id[4:] if physio_id.startswith("NOM_") else physio_id

def _edf_physio_ids(ids: list[str]) -> list[str]:
    """The waveform ids an EDF carries: the combined EEG wave only where the
    session has no per-channel split (recorded before WOR-1008)."""
    split = eeg_channel_id(EEG_WAVE_ID, 1) in ids
    return [i for i in ids if not (split and i == EEG_WAVE_ID)]

def _edf_write(o: BinaryIO, chans: list[_EdfChannel], patient: str, recording: str) -> dict[str, Any]:
    """Lay the channels' frames onto records and write the EDF to o. Every channel
    must be flushed. Returns the export stats."""
    layouts = [c.frames() for c in chans]
    t0, period, recs = _edf_layout([st for _, _, st, _ in layouts])
    dur_s = _edf_duration(period)
    dur = float(dur_s)
    sprs = [spr for _, spr, _, _ in layouts]
    n_records = max(rc[-1] for rc in recs) + 1
    start = datetime.fromtimestamp(t0, UTC)
    ns = len(chans)

    o.write(_edf_ascii("0", 8))                                       # version
    o.write(_edf_ascii(patient, 80))                                  # patient (anonymous)
    o.write(_edf_ascii(recording, 80))
    o.write(_edf_ascii(start.strftime("%d.%m.%y"), 8))                # to the second: plain EDF has
    o.write(_edf_ascii(start.strftime("%H.%M.%S"), 8))                # no finer start (start_utc is exact)
    o.write(_edf_ascii(256 * (ns + 1), 8))                            # header bytes
    o.write(_edf_ascii("", 44))                                       # reserved (plain EDF)
    o.write(_edf_ascii(n_records, 8))
    o.write(_edf_ascii(dur_s, 8))                                     # record duration, s
    o.write(_edf_ascii(ns, 4))
    for c in chans: o.write(_edf_ascii(_edf_label(c.physio_id), 16))
    for _c in chans: o.write(_edf_ascii("", 80))                       # transducer
    for _c in chans: o.write(_edf_ascii("", 8))                        # physical dimension (monitor units)
    for c in chans: o.write(_edf_num(-c.pabs, 8))
    for c in chans: o.write(_edf_num(c.pabs, 8))
    for _c in chans: o.write(_edf_ascii(-EDF_DIG_MAX, 8))
    for _c in chans: o.write(_edf_ascii(EDF_DIG_MAX, 8))
    for _c in chans: o.write(_edf_ascii("", 80))                       # prefiltering
    for spr in sprs: o.write(_edf_ascii(spr, 8))
    for _c in chans: o.write(_edf_ascii("", 32))                       # reserved

    for c in chans:
        c.f.seek(0)
    nxt = [0] * ns
    for rec in range(n_records):
        for i, c in enumerate(chans):
            k, spr = nxt[i], sprs[i]
            if k < len(recs[i]) and recs[i][k] == rec:
                n = layouts[i][3][k]
                o.write(c.f.read(2 * n))
                o.write(bytes(2 * (spr - n)))
                nxt[i] = k + 1
            else:
                o.write(bytes(2 * spr))

    stats = []
    for c, (frame_rows, spr, _, counts), rc in zip(chans, layouts, recs, strict=True):
        samples, frames = sum(counts), len(counts)
        stats.append({
            "physio_id": c.physio_id,
            "label": _edf_label(c.physio_id),
            "rate_hz": round(spr / dur, 3),
            "samples_per_record": spr,
            "frame_rows": frame_rows,
            "source_rows": sum(c.rows),
            "copy_rows_dropped": c.copy_rows,
            "samples": samples,
            "padded_samples": frames * spr - samples,
            "flat_records": n_records - frames,
            "missing_frames": rc[-1] - rc[0] + 1 - frames,
            "frames": frames,
        })
    return {"n_records": n_records, "start_utc": start.isoformat(), "record_duration_s": dur,
            "frame_period_s": round(period, 7), "channels": stats}

async def _export_session_edf(session_id: int, reuse_existing: bool = False) -> dict[str, Any]:
    """Build <package>/waveforms.edf and its waveforms.edf.json stats. Never
    overwrites an existing EDF (409), or returns it when reuse_existing."""
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        if not r:
            return {"ok": False, "error": "not found"}
        out = _session_package_dir(r)
        edf_path = out / "waveforms.edf"
        if edf_path.exists():
            if reuse_existing:
                return {"ok": True, "path": str(edf_path), "reused": True}
            _refuse_overwrite(edf_path, "EDF export")
        end = r["ended_at"] or datetime.now(UTC)
        lims = await conn.fetch(
            "SELECT physio_id, min(value) AS vmin, max(value) AS vmax FROM patient_waveforms "
            "WHERE time BETWEEN $1 AND $2 GROUP BY physio_id ORDER BY physio_id",
            r["started_at"], end)
        if not lims:
            return {"ok": False, "error": "session has no waveform data"}
        keep = set(_edf_physio_ids([q["physio_id"] for q in lims]))
        lims = [q for q in lims if q["physio_id"] in keep]

        out.mkdir(parents=True, exist_ok=True)

        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(SESSIONS_DIR)) as tmpdir:
            chans: list[_EdfChannel] = []
            try:
                for i, q in enumerate(lims):
                    pabs = max(abs(q["vmin"]), abs(q["vmax"]), 1e-9)
                    ch = _EdfChannel(q["physio_id"], pabs, open(Path(tmpdir) / f"ch{i}.raw", "w+b"))
                    chans.append(ch)
                    async with conn.transaction():
                        # A whole VSCapture frame shares one millisecond stamp, so
                        # ORDER BY time alone leaves intra-frame sample order to the
                        # planner. ctid breaks ties in insertion order == the order
                        # VSCapture wrote the samples (rows are never updated).
                        async for x in conn.cursor(
                                "SELECT time, value FROM patient_waveforms "
                                "WHERE physio_id = $1 AND time BETWEEN $2 AND $3 ORDER BY time, ctid",
                                ch.physio_id, r["started_at"], end, prefetch=EXPORT_BATCH):
                            ch.add(x["time"].timestamp(), x["value"])
                    ch.flush()
                with open(edf_path, "wb") as o:
                    stats = _edf_write(o, chans, r["subject_code"] or "X",
                                       f"VSCC session {r['id']} (times UTC) {r['label']}")
            finally:
                for ch in chans:
                    ch.f.close()
    (out / "waveforms.edf.json").write_text(json.dumps(stats, indent=2))
    return {"ok": True, "path": str(edf_path), **stats}

@app.get("/api/sessions/{session_id}/edf")
async def download_session_edf(session_id: int):
    """Waveforms as EDF for EEG/biosignal toolchains (EDFbrowser, MNE, ...)."""
    result = await _export_session_edf(session_id, reuse_existing=True)
    if not result.get("ok"):
        return result
    path = Path(result["path"])

    def _iter():
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(_iter(), media_type="application/octet-stream",
                             headers={"Content-Disposition": f'attachment; filename="{path.parent.name}.edf"'})

# --- 9. Annotations: timestamped event markers ---

def _annotation_dict(r) -> dict[str, Any]:
    return {"id": r["id"], "time": r["time"].timestamp(), "label": r["label"],
            "session_id": r["session_id"]}

@app.post("/api/annotations")
async def create_annotation(payload: dict[str, Any]):
    """Add an event marker. `time` is epoch seconds (default: now). Optionally
    tie it to a session_id (deleted with the session)."""
    label = str(payload.get("label", "")).strip()
    if not label:
        return {"ok": False, "error": "label is required"}
    # Validate client-supplied time/session_id up front so malformed input returns
    # {ok:false} instead of surfacing as an unhandled 500.
    ts = payload.get("time")
    try:
        when = datetime.fromtimestamp(float(ts), UTC) if ts is not None else datetime.now(UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        return {"ok": False, "error": "time must be epoch seconds"}
    session_id = payload.get("session_id")
    try:
        sid = int(session_id) if session_id is not None else None
    except (ValueError, TypeError):
        return {"ok": False, "error": "session_id must be an integer"}
    try:
        async with db_pool.acquire() as conn:
            r = await conn.fetchrow(
                "INSERT INTO annotations (time, label, session_id) VALUES ($1, $2, $3) RETURNING *",
                when, label[:500], sid)
    except asyncpg.ForeignKeyViolationError:
        return {"ok": False, "error": f"session #{sid} does not exist"}
    return _annotation_dict(r)

@app.get("/api/annotations")
async def list_annotations(session_id: int | None = None,
                           from_ts: float | None = None, to_ts: float | None = None):
    """List event markers, newest first. Filter by session_id or a time window
    (from_ts/to_ts, epoch seconds)."""
    clauses, args = [], []
    if session_id is not None:
        args.append(session_id); clauses.append(f"session_id = ${len(args)}")
    if from_ts is not None:
        args.append(datetime.fromtimestamp(from_ts, UTC)); clauses.append(f"time >= ${len(args)}")
    if to_ts is not None:
        args.append(datetime.fromtimestamp(to_ts, UTC)); clauses.append(f"time <= ${len(args)}")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(f"SELECT * FROM annotations{where} ORDER BY time DESC LIMIT 500", *args)
    return [_annotation_dict(r) for r in rows]

@app.delete("/api/annotations/{annotation_id}")
async def delete_annotation(annotation_id: int):
    async with db_pool.acquire() as conn:
        res = await conn.execute("DELETE FROM annotations WHERE id = $1", annotation_id)
    return {"ok": res.split()[-1] != "0"}
