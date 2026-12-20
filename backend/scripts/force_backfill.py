"""Reclassify only unknown FIRMS detections using the standard backfill."""
import asyncio

if __package__:
    from .backfill_ml_predictions import run_backfill
else:
    from backfill_ml_predictions import run_backfill


async def run_force_backfill():
    await run_backfill(apply=True, unknown_only=True)


if __name__ == "__main__":
    asyncio.run(run_force_backfill())
