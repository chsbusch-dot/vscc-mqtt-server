"""Timing tests for vscc-capture-entrypoint.sh (WOR-938).

The real entrypoint runs against stubbed ``ping``, ``script`` and ``dotnet``
binaries that simulate the MP50 and the Wi-Fi bridge in real time:

* ``net_up`` / ``monitor_on`` files in the sim dir are the link and the monitor
  power. ``ping`` succeeds only while both exist.
* the fake VSCapture (``dotnet``) associates (``ASSOC_DELAY`` s), then writes an
  export row every second while the link is up. The monitor holds an
  association for ``HOLD`` s after the last packet. If the link comes back
  after the monitor dropped it, the capture hangs alive with no data (what
  the watchdog has to catch); a new capture gets no data while another one
  still holds the association (the stale-association case).
* ``pkill`` is wrapped so it only reaches processes in this test's own session:
  the CI runners share a host with the production capture container.

Linux only (``stat -c``, ``pkill -s``); skipped elsewhere.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = ROOT / "vscc-capture-entrypoint.sh"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("pkill") is None,
    reason="entrypoint uses GNU stat -c and procps pkill (Linux)",
)

FAKE_DOTNET = r'''#!/usr/bin/env python3
# Fake VSCapture. Its command line contains VSCaptureCLI.dll, like the real one.
import os, sys, time
from pathlib import Path

sim = Path(os.environ["VSCC_SIM"])
data = Path(os.environ["VSCC_DATA_DIR"])
hold = float(os.environ["SIM_HOLD"])
assoc_delay = float(os.environ["SIM_ASSOC_DELAY"])
me = str(os.getpid())

def log(name, text):
    with open(sim / name, "a") as f:
        f.write(text + "\n")

def link_up():
    return (sim / "net_up").exists() and (sim / "monitor_on").exists()

def read_assoc():
    try:
        holder, last = (sim / "assoc").read_text().split()
        return holder, float(last)
    except (OSError, ValueError):
        return None, 0.0

def write_assoc(now):
    tmp = sim / f"assoc.{me}"
    tmp.write_text(f"{me} {now}")
    tmp.replace(sim / "assoc")

log("events.log", f"{time.time():.3f} launch {me}")
state = "connecting"      # connecting -> associating -> streaming | dead
data_from = 0.0
while True:
    now = time.time()
    if link_up():
        holder, last = read_assoc()
        held = holder is not None and now - last < hold
        if state == "connecting":
            if not held or holder == me:
                state, data_from = "associating", now + assoc_delay
                write_assoc(now)
        elif state in ("associating", "streaming"):
            if holder != me or not held:
                state = "dead"   # monitor dropped us while the link was down
                log("events.log", f"{now:.3f} dead {me}")
            elif now >= data_from:
                state = "streaming"
                (data / "DataExportVSC.json").open("a").write("[]\n")
                log("data.log", f"{now:.3f}")
                write_assoc(now)
            else:
                write_assoc(now)
    time.sleep(0.25 if state == "associating" else 1.0)
'''

FAKE_SCRIPT = """#!/bin/bash
# script -q -c CMD /dev/null  ->  run CMD
exec bash -c "$3"
"""

FAKE_PING = """#!/bin/bash
if [ -e "$VSCC_SIM/net_up" ] && [ -e "$VSCC_SIM/monitor_on" ]; then exit 0; fi
sleep 2
exit 1
"""

FAKE_PKILL = """#!/bin/bash
# Only ever signal processes in this test's own session.
sid=$(ps -o sid= -p $$ | tr -d ' ')
exec "{real}" -s "$sid" "$@"
"""


@dataclass
class Sim:
    sim: Path
    data: Path
    proc: subprocess.Popen[bytes]
    log_path: Path

    def set(self, name: str, on: bool) -> None:
        p = self.sim / name
        if on:
            p.touch()
        else:
            p.unlink(missing_ok=True)

    def data_times(self) -> list[float]:
        p = self.sim / "data.log"
        return [float(x) for x in p.read_text().split()] if p.exists() else []

    def launches(self) -> list[float]:
        p = self.sim / "events.log"
        if not p.exists():
            return []
        return [float(line.split()[0]) for line in p.read_text().splitlines() if " launch " in line]

    def output(self) -> str:
        return self.log_path.read_text(errors="replace")

    def wait_for(self, cond: Callable[[], bool], timeout: float, what: str) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.2)
        pytest.fail(f"timed out after {timeout}s waiting for {what}\n--- entrypoint log ---\n{self.output()}")


StartSim = Callable[..., Sim]


@pytest.fixture
def start_sim(tmp_path: Path) -> Iterator[StartSim]:
    sims: list[Sim] = []
    real_pkill = shutil.which("pkill")
    assert real_pkill

    def _start(*, hold: float, assoc_delay: float = 4.0, env: dict[str, str] | None = None,
               link: bool = True, preassoc: bool = False) -> Sim:
        sim, data, bins, empty = (tmp_path / n for n in ("sim", "data", "bin", "empty"))
        for d in (sim, data, bins, empty):
            d.mkdir()
        for name, body in (("dotnet", FAKE_DOTNET), ("script", FAKE_SCRIPT), ("ping", FAKE_PING),
                           ("pkill", FAKE_PKILL.replace("{real}", real_pkill))):
            (bins / name).write_text(body)
            (bins / name).chmod(0o755)
        if link:
            (sim / "net_up").touch()
            (sim / "monitor_on").touch()
        if preassoc:  # a previous capture still holds the association
            (sim / "assoc").write_text(f"1 {time.time()}")
        full_env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "MONITOR_IP": "192.0.2.15",
            "VSCC_DATA_DIR": str(data),
            "VSCC_BIN_DIR": str(empty),
            "VSCC_SIM": str(sim),
            "SIM_HOLD": str(hold),
            "SIM_ASSOC_DELAY": str(assoc_delay),
            **(env or {}),
        }
        log_path = tmp_path / "entrypoint.log"
        proc = subprocess.Popen(
            ["bash", str(ENTRYPOINT)], env=full_env, cwd=tmp_path,
            stdout=log_path.open("wb"), stderr=subprocess.STDOUT, start_new_session=True,
        )
        s = Sim(sim, data, proc, log_path)
        sims.append(s)
        return s

    yield _start
    for s in sims:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(s.proc.pid, sig)
            except ProcessLookupError:
                break
            time.sleep(0.5 if sig == signal.SIGTERM else 0)
        s.proc.wait(timeout=10)


def max_gap(times: list[float]) -> float:
    return max((b - a for a, b in zip(times, times[1:], strict=False)), default=0.0)


def test_30s_bridge_drop_costs_under_45s(start_sim: StartSim) -> None:
    """Default timings: a 30 s link drop leaves a data hole under 45 s.

    The monitor has dropped the association by the time the link is back
    (HOLD=20 s < 30 s), as the 2026-10-25 holes showed ("connection refused"
    to the stale association after the relaunch).
    """
    s = start_sim(hold=20)
    s.wait_for(lambda: len(s.data_times()) >= 3, 20, "first data")
    s.set("net_up", False)
    time.sleep(30)
    s.set("net_up", True)
    n = len(s.data_times())
    s.wait_for(lambda: len(s.data_times()) > n + 1, 60, "data after the drop")
    hole = max_gap(s.data_times())
    print(f"hole={hole:.1f}s\n{s.output()}")
    assert hole < 45, f"30 s drop cost a {hole:.1f}s hole\n{s.output()}"
    assert "Retrying in 2s" in s.output()


def test_monitor_off_idles_on_ping(start_sim: StartSim) -> None:
    s = start_sim(hold=20, link=False)
    time.sleep(10)
    assert s.launches() == []
    assert s.output().count("is OFFLINE") == 1  # logged once, not every poll
    s.set("net_up", True)
    s.set("monitor_on", True)
    s.wait_for(lambda: len(s.data_times()) >= 1, 20, "data once the monitor is on")


def test_settings_change_recycles_with_long_cooldown(start_sim: StartSim) -> None:
    s = start_sim(hold=4, assoc_delay=1, env={"ASSOC_TIMEOUT": "8"})
    s.wait_for(lambda: len(s.data_times()) >= 2, 15, "first data")
    time.sleep(1.1)  # the config mtime must differ by at least a second
    (s.data / "vscc-capture-config.conf").write_text("interval=1\n")
    s.wait_for(lambda: "settings changed" in s.output(), 15, "settings recycle")
    s.wait_for(lambda: len(s.launches()) >= 2, 20, "relaunch")
    out = s.output()
    assert "after a settings change. Cooling down 8s" in out
    kill_at = s.data_times()[-1]
    assert s.launches()[1] - kill_at >= 7, "relaunched before the association cooldown"
    n = len(s.data_times())
    s.wait_for(lambda: len(s.data_times()) > n, 15, "data after the recycle")


def test_stale_association_recovers(start_sim: StartSim) -> None:
    """A capture that gets no data (monitor holds an old association) is
    recycled by the watchdog and then waits the long cooldown, after which
    the association has expired and data flows."""
    s = start_sim(hold=8, assoc_delay=1, preassoc=True,
                  env={"ASSOC_TIMEOUT": "8", "NO_DATA_LIMIT": "3", "NO_DATA_CHECK": "1"})
    s.wait_for(lambda: len(s.data_times()) >= 1, 30, "data after the stale association expired")
    out = s.output()
    assert "no data for 3s" in out
    assert "without any data (stale association?). Cooling down 8s" in out
    assert "Retrying in" not in out
