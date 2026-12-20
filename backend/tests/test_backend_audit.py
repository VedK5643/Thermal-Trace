from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.analytics import get_analytics_summary, get_temporal_analytics
from app.core.redis import redis_manager
from app.integrations.firms import service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_large_firms_response_accounts_for_all_records(monkeypatch):
    ingestion = service.FIRMSIngestionService(AsyncMock(), "fixture-key")
    records = [{"id": i, "timestamp": 5000 - i} for i in range(5001)]
    monkeypatch.setattr(ingestion._client, "fetch_csv", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(service, "parse_firms_csv", lambda *_: records)
    seen = []

    async def upsert(batch):
        seen.extend(batch)
        return len(batch) - 1, 1

    monkeypatch.setattr(ingestion, "_upsert_batch", upsert)
    result = await ingestion.ingest()
    assert [r["timestamp"] for r in seen] == list(range(5001))
    assert result["inserted"] + result["skipped"] == result["fetched"] == 5001


@pytest.mark.anyio
async def test_alert_attributes_scores_to_their_sources(monkeypatch):
    db = AsyncMock()
    db.execute.return_value = MagicMock()
    db.scalars.return_value = MagicMock()
    ingestion = service.FIRMSIngestionService(db, "fixture-key")
    pred = SimpleNamespace(ml_type="industrial_thermal_source", ml_confidence=0.62,
                           model_version="fixture", ml_explanation=None)
    monkeypatch.setattr(service.ml_inference_service, "predict_observation", AsyncMock(return_value=pred))
    monkeypatch.setattr("app.services.landcover.get_land_cover", lambda **kwargs: (0, "Unknown"))
    record = dict(id="fixture", latitude=22, longitude=70, confidence=90, severity="high",
                  timestamp=datetime.now(timezone.utc))
    assert await ingestion._upsert_batch([record]) == (1, 0)
    inputs = service.ml_inference_service.predict_observation.await_args.kwargs
    assert inputs["land_cover_class"] == 0
    assert inputs["confidence"] == 90
    message = db.execute.await_args.args[1]["message"]
    assert "Satellite detection confidence: 90/100" in message
    assert "Model classification score: 0.620" in message


@pytest.mark.anyio
async def test_repeat_ingestion_skips_enrichment(monkeypatch):
    db = AsyncMock()
    existing = MagicMock()
    existing.all.return_value = ["already-ingested"]
    db.scalars.return_value = existing
    ingestion = service.FIRMSIngestionService(db, "fixture-key")
    predict = AsyncMock()
    monkeypatch.setattr(service.ml_inference_service, "predict_observation", predict)
    assert await ingestion._upsert_batch([{"id": "already-ingested"}]) == (0, 1)
    predict.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_utc_week_buckets_at_year_boundary(monkeypatch):
    monkeypatch.setattr(redis_manager, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(redis_manager, "set_cache", AsyncMock())
    rows = [
        SimpleNamespace(timestamp=datetime.fromisoformat(ts), ml_type="unknown")
        for ts in ["2025-12-31T12:00:00+00:00", "2026-01-05T01:00:00+05:30",
                   "2026-01-05T01:00:00+00:00"]
    ]
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db = AsyncMock()
    db.execute.return_value = result
    response = await get_temporal_analytics(interval="week", db=db)
    assert [(r["date"], r["total"]) for r in response["series"]] == [
        ("2025-12-29", 2), ("2026-01-05", 1)
    ]


def test_legacy_seed_match_requires_original_id():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/3de470a6c120_identify_demo_history.py"
    spec = spec_from_file_location("demo_history", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    row = SimpleNamespace(latitude=22.1, longitude=71.2, timestamp=datetime(2026, 8, 21, tzinfo=timezone.utc))
    for prefix, index in [("", 164), ("strict-india-", 159)]:
        digest = hashlib.md5(f"{prefix}2026-08-21-22.1-71.2-{index}".encode()).hexdigest()
        row.id = "FIRMS-" + digest[:16]
        assert migration._is_demo(row)
    row.id = "FIRMS-0000000000000000"
    assert not migration._is_demo(row)


@pytest.mark.anyio
async def test_summary_filters_actual_rows_by_time_and_provenance(monkeypatch):
    from datetime import timedelta
    from app.db.models.hotspot import Hotspot

    engine = create_engine("sqlite://")
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(redis_manager, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(redis_manager, "set_cache", AsyncMock())
    with engine.begin() as conn:
        # This route only reads scalar columns. NULL geometry avoids a PostGIS dependency.
        conn.connection.driver_connection.create_function("AsEWKB", 1, lambda value: value)
        keys = ", ".join(column.name for column in Hotspot.__table__.columns)
        conn.exec_driver_sql(f"CREATE TABLE hotspots ({keys})")
        conn.exec_driver_sql("CREATE TABLE alerts (hotspot_id, timestamp, severity)")
        for i, (age, source) in enumerate([(0, "VIIRS"), (1, "VIIRS"), (2, "VIIRS"),
                                          (10, "VIIRS"), (1, "DEMO")]):
            ts = (now - timedelta(days=age, minutes=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
            conn.exec_driver_sql(
                "INSERT INTO hotspots (id, timestamp, latitude, longitude, ml_type, severity, source)"
                " VALUES (?, ?, 20.0, 73.0, 'unknown', 'high', ?)", (str(i), ts, source)
            )
            conn.exec_driver_sql("INSERT INTO alerts VALUES (?, ?, 'critical')", (str(i), ts))
        with Session(conn) as session:
            db = AsyncMock()
            db.execute.side_effect = session.execute
            for days, expected in [(7, 3), (14, 4)]:
                response = await get_analytics_summary(days=days, db=db)
                assert response["totalObservations"] == response["persistentEvents"] == expected
                assert response["highCriticalAlerts"] == expected


@pytest.mark.anyio
async def test_backfill_preview_and_apply(monkeypatch):
    from scripts import backfill_ml_predictions as backfill
    from app.db.models.hotspot import Hotspot

    row = Hotspot(id="observed", latitude=22.3, longitude=70.8, source="VIIRS_SNPP_NRT",
                  timestamp=datetime.now(timezone.utc), ml_type="unknown", confidence=90, frp=8.0)
    db = AsyncMock()
    db.__aenter__.return_value = db
    monkeypatch.setattr(backfill, "async_session_factory", lambda: db)
    monkeypatch.setattr(backfill, "get_land_cover_batch", lambda coords: [(50, "Built-up")])
    info = {"nearby_days": 3, "nearby_span_days": 10, "nearest_osm_distance_km": 0.15}
    prediction = SimpleNamespace(ml_type="industrial_thermal_source", ml_confidence=None,
                                 model_version="recurring-osm-v1", ml_explanation=info)
    predict = AsyncMock(return_value=prediction)
    monkeypatch.setattr(backfill.ml_inference_service, "predict_observation", predict)
    for apply in (False, True):
        page, empty = MagicMock(), MagicMock()
        page.all.return_value = [row]
        empty.all.return_value = []
        db.scalars.side_effect = [page, empty]
        await backfill.run_backfill(apply=apply)
        assert predict.await_args.kwargs["land_cover_class"] == 50
        if not apply:
            db.commit.assert_not_awaited()
            assert row.ml_type == "unknown"
            assert row.land_cover_class is None
    db.commit.assert_awaited_once()
    assert row.ml_type == "industrial_thermal_source"
    assert row.persistence_count == 3
    assert row.facility_dist_km == 0.15
