"""WOR-1011: a re-export must never replace an existing package.

Rows pruned by retention make a second export partial, so the second call is
refused with 409 and the first package stays byte-for-byte unchanged. Uses a
fake pool (no database)."""
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

import vscc_mqtt_timescale_worker as w

T0 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


class FakeConn:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    async def fetchrow(self, *_a: Any) -> dict[str, Any]:
        return self.store["session"]

    async def fetchval(self, *_a: Any) -> Any:
        rows = self.store["rows"]
        return rows[0]["time"] if rows else None

    async def fetch(self, *_a: Any) -> list[dict[str, Any]]:
        rows = self.store["rows"]
        if not rows:
            return []
        vals = [r["value"] for r in rows]
        return [{"physio_id": "NOM_ECG_ELEC_POTL_II", "vmin": min(vals), "vmax": max(vals)}]

    async def cursor(self, *_a: Any, **_k: Any):
        for r in list(self.store["rows"]):
            yield r

    def transaction(self):
        class _T:
            async def __aenter__(self) -> None: ...
            async def __aexit__(self, *_e: Any) -> None: ...
        return _T()


class FakePool:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    def acquire(self):
        conn = FakeConn(self.store)

        class _A:
            async def __aenter__(self) -> FakeConn:
                return conn
            async def __aexit__(self, *_e: Any) -> None: ...
        return _A()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    st: dict[str, Any] = {
        "session": {"id": 7, "label": "night", "started_at": T0,
                    "ended_at": T0 + timedelta(minutes=5), "subject_code": "X"},
        "rows": [{"time": T0 + timedelta(milliseconds=4 * i), "physio_id": "NOM_ECG_ELEC_POTL_II",
                  "value": (i % 50) / 100} for i in range(500)],
    }
    monkeypatch.setattr(w, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(w, "db_pool", FakePool(st))
    monkeypatch.setattr(w, "_parquet_available", lambda: False)

    async def _quality(*_a: Any) -> dict[str, Any]:
        return {"waveforms": [], "numerics": []}
    monkeypatch.setattr(w, "_compute_quality", _quality)
    monkeypatch.setattr(w, "_session_dict", lambda r: {"id": r["id"]})
    return st


def _digests(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


async def test_files_export_refuses_second_export_after_rows_dropped(store, tmp_path):
    first = await w._export_session_files(7)
    assert first["ok"]
    before = _digests(tmp_path)
    assert before
    store["rows"] = store["rows"][400:]  # retention dropped the early rows
    with pytest.raises(HTTPException) as exc:
        await w._export_session_files(7)
    assert exc.value.status_code == 409
    assert _digests(tmp_path) == before


async def test_edf_export_refuses_second_export_after_rows_dropped(store, tmp_path):
    first = await w._export_session_edf(7)
    assert first["ok"]
    before = _digests(tmp_path)
    assert any(k.endswith("waveforms.edf") for k in before)
    store["rows"] = []  # even with no rows left, the answer is 409, not "no data"
    with pytest.raises(HTTPException) as exc:
        await w._export_session_edf(7)
    assert exc.value.status_code == 409
    assert _digests(tmp_path) == before


async def test_download_paths_reuse_existing_package(store, tmp_path):
    await w._export_session_files(7)
    await w._export_session_edf(7)
    before = _digests(tmp_path)
    store["rows"] = store["rows"][400:]
    assert (await w._export_session_files(7, reuse_existing=True))["reused"]
    assert (await w._export_session_edf(7, reuse_existing=True))["reused"]
    assert _digests(tmp_path) == before
