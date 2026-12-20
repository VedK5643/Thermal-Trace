"""Preview stored FIRMS reclassification. Pass --apply to persist the reviewed changes."""
import argparse
from collections import Counter
import asyncio
import json
import os
import sys
import logging
from time import monotonic

# Add backend root to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import func, select, tuple_
from app.db.session import async_session_factory
from app.db.models import Hotspot
from app.ml.inference import ml_inference_service, recorded_static_source
from app.ml.model import model_manager
from app.services.landcover import _get_tile_id, get_land_cover_batch

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def load_cover(missing):
    groups = {}
    for row in missing:
        tile = _get_tile_id(row.latitude, row.longitude)
        groups.setdefault(tile, []).append(row)
    cover = {}
    for index, (tile, points) in enumerate(groups.items(), 1):
        logger.info("WorldCover tile %d/%d %s (%d locations)", index, len(groups), tile, len(points))
        values = await asyncio.to_thread(
            get_land_cover_batch, [(h.latitude, h.longitude) for h in points]
        )
        cover.update((h.id, value) for h, value in zip(points, values))
    return cover


async def run_backfill(*, apply=False, unknown_only=False, limit=None, stored_only=False):
    if apply and (limit is not None or stored_only):
        raise ValueError("Limited and stored-only runs are preview only")
    if limit is not None and limit < 1:
        raise ValueError("Limit must be positive")
    if not model_manager.load_model():
        raise RuntimeError("Cannot reclassify without the trained model")
    changes = Counter()
    processed = 0
    missing_count = 0
    started = monotonic()
    cursor = None
    query = select(Hotspot).where(
        Hotspot.source.startswith("VIIRS") | Hotspot.source.startswith("MODIS")
    )
    if unknown_only:
        query = query.where(Hotspot.ml_type == "unknown")
    # Keep nearby coordinates together for remote raster reads. A short
    # preview uses the ID index to sample across regions instead.
    tile_lat = func.floor(Hotspot.latitude / 3.0)
    tile_lon = func.floor(Hotspot.longitude / 3.0)
    by_tile = limit is None and not stored_only
    ordering = (tile_lat, tile_lon, Hotspot.id) if by_tile else (Hotspot.id,)
    logger.info("%s | %s | %s", "Apply" if apply else "Preview",
                f"up to {limit} records" if limit else "all FIRMS records",
                "stored land cover only" if stored_only else "fetch missing land cover")
    async with async_session_factory() as session:
        while limit is None or processed < limit:
            page = query
            if cursor is not None:
                if by_tile:
                    page = page.where(tuple_(*ordering) > cursor)
                else:
                    page = page.where(Hotspot.id > cursor)
            size = min(500, limit - processed) if limit is not None else 500
            logger.info("Reading up to %d rows after %d processed", size, processed)
            rows = (await session.scalars(page.order_by(*ordering).limit(size))).all()
            if not rows:
                break
            last = rows[-1]
            cursor = (last.latitude // 3, last.longitude // 3, last.id) if by_tile else last.id
            missing = [h for h in rows if not h.land_cover_class]
            cover = {} if stored_only else await load_cover(missing)
            logger.info("Classifying %d records", len(rows))
            for h in rows:
                code, name = cover.get(h.id, (h.land_cover_class, h.land_cover_name))
                missing_count += int(not code)
                prediction = await ml_inference_service.predict_observation(
                    db=session, latitude=h.latitude, longitude=h.longitude,
                    timestamp=h.timestamp, frp=h.frp, observation_id=h.id,
                    firms_static_source=recorded_static_source(h.ml_explanation),
                    confidence=h.confidence, land_cover_class=code,
                )
                evidence = prediction.ml_explanation or {}
                if "error" in evidence or "status" in evidence:
                    raise RuntimeError(f"Prediction failed for {h.id}. Rolling back the backfill.")
                changes[(h.ml_type, prediction.ml_type, evidence.get("subtype"))] += 1
                processed += 1
                if processed == 1 or processed % 10 == 0 or h is last:
                    logger.info("Processed %d | missing cover %d | %.1fs elapsed",
                                processed, missing_count, monotonic() - started)
                if apply:
                    if code:
                        h.land_cover_class, h.land_cover_name = code, name
                    h.ml_type = prediction.ml_type
                    h.ml_confidence = prediction.ml_confidence
                    h.model_version = prediction.model_version
                    h.ml_explanation = json.dumps(evidence)
        if apply:
            await session.commit()
        else:
            logger.info("Preview only. No database updates.")
    logger.info("Finished %d records. %d lacked land cover.", processed, missing_count)
    for (before, after, subtype), count in changes.items():
        logger.info("%s -> %s (%s): %d", before, after, subtype or "general", count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, help="Preview at most this many FIRMS records")
    parser.add_argument("--stored-only", action="store_true", help="Preview without raster downloads")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.apply and (args.stored_only or args.limit is not None):
        parser.error("--apply requires a full run with land-cover lookup")
    logging.getLogger("rasterio.session").setLevel(logging.WARNING)
    try:
        asyncio.run(run_backfill(apply=args.apply, limit=args.limit, stored_only=args.stored_only))
    except KeyboardInterrupt:
        logger.info("Stopped by user.")
