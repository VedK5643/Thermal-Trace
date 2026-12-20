import json
from collections import Counter
from typing import Annotated, Dict, Optional
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.db.models.hotspot import Hotspot
from app.db.models.alert import Alert
from app.core.redis import redis_manager
from app.core.config import settings

router = APIRouter()


def _persistent(hotspot, counts):
    if isinstance(hotspot, Hotspot) and "nearby_days" in hotspot.source_evidence:
        return hotspot.persistence_count >= 3
    return counts[_source_cell(hotspot)] >= 3


def _source_cell(hotspot: Hotspot) -> tuple[float, float]:
    return round(hotspot.latitude, 3), round(hotspot.longitude, 3)


@router.get("/analytics/summary")
async def get_analytics_summary(
    state: Optional[str] = None,
    classification: Optional[str] = None,
    severity: Optional[str] = None,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    db: AsyncSession = Depends(get_db),
):
    """
    Get top-level aggregated counts, classification distribution, alert statistics, and persistent anomaly metrics.
    Uses Redis canonical response caching with 300s TTL.
    """
    canonical_key = f"analytics:summary:v2:state={state or 'all'}:class={classification or 'all'}:sev={severity or 'all'}:days={days}"
    cached_payload = await redis_manager.get_cache(canonical_key)
    if cached_payload:
        try:
            return json.loads(cached_payload)
        except Exception:
            pass

    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    stmt = select(Hotspot).where(Hotspot.source != "DEMO")
    stmt = stmt.where(Hotspot.timestamp.between(since, now)).order_by(Hotspot.timestamp.desc(), Hotspot.id)
    if state:
        stmt = stmt.where(Hotspot.state == state)
    if classification:
        stmt = stmt.where(Hotspot.ml_type == classification)
    if severity:
        stmt = stmt.where(Hotspot.severity == severity)

    res = await db.execute(stmt)
    hotspots = res.scalars().all()

    counts = Counter(_source_cell(h) for h in hotspots)
    total_obs = len(hotspots)
    unique_sources_seen = set()
    class_counts: Dict[str, int] = {
        "industrial_thermal_source": 0,
        "mining_thermal_source": 0,
        "natural_fire": 0,
        "unknown": 0,
    }
    sev_counts: Dict[str, int] = {}
    high_frp_count = 0
    persistent_count = 0
    anomalous_count = 0

    for h in hotspots:
        source_id = _source_cell(h)
        is_new_source = source_id not in unique_sources_seen
        if is_new_source:
            unique_sources_seen.add(source_id)

        ml_t = getattr(h, "ml_type", "unknown") or "unknown"
        if is_new_source:
            class_counts[ml_t] = class_counts.get(ml_t, 0) + 1

        sev = h.severity or "medium"
        sev_counts[sev] = sev_counts.get(sev, 0) + 1

        high_frp = h.frp is not None and h.frp >= 35
        persistent = _persistent(h, counts)
        high_frp_count += high_frp
        persistent_count += persistent
        anomalous_count += high_frp or persistent

    total_unique = len(unique_sources_seen)
    industrial_total = class_counts["industrial_thermal_source"]
    industrial_pct = round((industrial_total / total_unique * 100), 1) if total_unique > 0 else 0.0

    # Query active alert counts
    alert_stmt = select(func.count()).select_from(Alert).outerjoin(
        Hotspot, Hotspot.id == Alert.hotspot_id
    ).where(
        Alert.timestamp.between(since, now),
        or_(Alert.hotspot_id.is_(None), Hotspot.source != "DEMO"),
        or_(Alert.severity.in_(["high", "critical"]),
            (Alert.severity == "warning") & (Hotspot.severity == "high")),
    )
    if state:
        alert_stmt = alert_stmt.where(Hotspot.state == state)
    if classification:
        alert_stmt = alert_stmt.where(Hotspot.ml_type == classification)
    if severity:
        alert_stmt = alert_stmt.where(Hotspot.severity == severity)
    alert_res = await db.execute(alert_stmt)
    high_critical_alerts = alert_res.scalar() or 0

    payload = {
        "totalObservations": total_obs,
        "uniqueSources": total_unique,
        "classificationDistribution": class_counts,
        "severityDistribution": sev_counts,
        "industrialSourcePercentage": industrial_pct,
        "highCriticalAlerts": high_critical_alerts,
        "persistentEvents": persistent_count,
        "highFrpEvents": high_frp_count,
        "anomalousEvents": anomalous_count,
        "modelVersion": "thermalwatch-v1",
        "benchmarkDisclosure": "Validated 4-class taxonomy. OpenStreetMap industrial infrastructure and ESA WorldCover land-use data provide corroborating geospatial evidence for spatial classification context.",
        "psCategoryCoverage": {
            "industrial_fires": {
                "psCategory": "Industrial Fires / Heat",
                "modelClass": "industrial_thermal_source",
                "coverageType": "classified",
                "description": "Mapped industrial infrastructure with supporting land cover, static-source evidence or repeated heat"
            },
            "gas_flares": {
                "psCategory": "Gas Flares",
                "modelClass": "industrial_thermal_source",
                "coverageType": "grouped",
                "description": "Subsumed under industrial process heat; persistent flaring at oil refineries & petrochemical complexes"
            },
            "mining_activity": {
                "psCategory": "Mining Activity",
                "modelClass": "mining_thermal_source",
                "coverageType": "classified",
                "description": "Mapped quarry with supporting bare ground, static-source evidence or repeated heat"
            },
            "agricultural_burning": {
                "psCategory": "Agricultural Burning",
                "modelClass": "natural_fire",
                "coverageType": "grouped",
                "description": "Seasonal non-industrial open fires in agricultural zones (crop residue / stubble burning)"
            },
            "wildfire_forest_fire": {
                "psCategory": "Wildfire / Forest Fire",
                "modelClass": "natural_fire",
                "coverageType": "grouped",
                "description": "Seasonal non-industrial open vegetation fires in forested & woodland regions"
            },
            "other_natural_fires": {
                "psCategory": "Other Natural Fires",
                "modelClass": "natural_fire",
                "coverageType": "grouped",
                "description": "Seasonal open fires across grasslands, shrublands, and non-crop vegetation"
            }
        }
    }

    await redis_manager.set_cache(canonical_key, json.dumps(payload), ttl_seconds=settings.analytics_cache_ttl_seconds)
    return payload


@router.get("/analytics/temporal")
async def get_temporal_analytics(
    state: Optional[str] = None,
    classification: Optional[str] = None,
    interval: Annotated[str, Query(pattern="^(day|week)$")] = "day",
    db: AsyncSession = Depends(get_db),
):
    """
    Get time-series observation trends aggregated by date and ML classification.
    Uses Redis canonical response caching with 300s TTL.
    """
    canonical_key = f"analytics:temporal:v2:state={state or 'all'}:class={classification or 'all'}:interval={interval}"
    cached_payload = await redis_manager.get_cache(canonical_key)
    if cached_payload:
        try:
            return json.loads(cached_payload)
        except Exception:
            pass

    stmt = select(Hotspot).where(Hotspot.source != "DEMO")
    if state:
        stmt = stmt.where(Hotspot.state == state)
    if classification:
        stmt = stmt.where(Hotspot.ml_type == classification)

    res = await db.execute(stmt)
    hotspots = res.scalars().all()

    buckets: Dict[str, Dict[str, int]] = {}
    for h in hotspots:
        if not h.timestamp:
            continue
        bucket = h.timestamp.astimezone(timezone.utc).date()
        if interval == "week":
            bucket -= timedelta(days=bucket.weekday())
        date_str = bucket.isoformat()
        if date_str not in buckets:
            buckets[date_str] = {
                "industrial_thermal_source": 0,
                "mining_thermal_source": 0,
                "natural_fire": 0,
                "unknown": 0,
                "total": 0,
            }
        ml_t = getattr(h, "ml_type", "unknown") or "unknown"
        buckets[date_str][ml_t] = buckets[date_str].get(ml_t, 0) + 1
        buckets[date_str]["total"] += 1

    series = []
    for date_key in sorted(buckets.keys()):
        item = {"date": date_key, **buckets[date_key]}
        series.append(item)

    payload = {
        "interval": interval,
        "totalDataPoints": len(series),
        "series": series
    }

    await redis_manager.set_cache(canonical_key, json.dumps(payload), ttl_seconds=settings.analytics_cache_ttl_seconds)
    return payload


@router.get("/analytics/regional")
async def get_regional_analytics(
    db: AsyncSession = Depends(get_db),
):
    """
    Get state-level aggregation of total observations, industrial thermal source predictions, active alerts, and persistent events across India.
    Uses Redis canonical response caching with 300s TTL.
    """
    canonical_key = "analytics:regional:v2:all"
    cached_payload = await redis_manager.get_cache(canonical_key)
    if cached_payload:
        try:
            return json.loads(cached_payload)
        except Exception:
            pass

    stmt = select(Hotspot).where(Hotspot.source != "DEMO")
    res = await db.execute(stmt)
    hotspots = res.scalars().all()

    counts = Counter(_source_cell(h) for h in hotspots)
    states: Dict[str, Dict[str, int]] = {}
    for h in hotspots:
        st = getattr(h, "state", None) or "Unknown State"
        if st not in states:
            states[st] = {
                "totalObservations": 0,
                "industrialObservations": 0,
                "miningObservations": 0,
                "naturalFires": 0,
                "persistentEvents": 0,
            }
        states[st]["totalObservations"] += 1
        ml_t = getattr(h, "ml_type", "unknown") or "unknown"
        if ml_t == "industrial_thermal_source":
            states[st]["industrialObservations"] += 1
        elif ml_t == "mining_thermal_source":
            states[st]["miningObservations"] += 1
        elif ml_t == "natural_fire":
            states[st]["naturalFires"] += 1

        if _persistent(h, counts):
            states[st]["persistentEvents"] += 1

    result = []
    for st, metrics in sorted(states.items(), key=lambda x: x[1]["totalObservations"], reverse=True):
        result.append({"state": st, **metrics})

    payload = {
        "totalStatesRepresented": len(result),
        "states": result
    }

    await redis_manager.set_cache(canonical_key, json.dumps(payload), ttl_seconds=settings.analytics_cache_ttl_seconds)
    return payload
