"""Identify observations produced by the two historical August demo seeders."""
import hashlib
from datetime import timezone

from alembic import op
from sqlalchemy import text

revision = "3de470a6c120"
down_revision = "d1f7f4b25fe9"
branch_labels = None
depends_on = None


def _is_demo(row):
    day = row.timestamp.astimezone(timezone.utc).date()
    for prefix, limit in (("", 165), ("strict-india-", 160)):
        for index in range(limit):
            key = f"{prefix}{day}-{row.latitude}-{row.longitude}-{index}"
            digest = hashlib.md5(key.encode()).hexdigest()[:16]
            if row.id == f"FIRMS-{digest}":
                return True
    return False


def upgrade():
    db = op.get_bind()
    rows = db.execute(text("""
        SELECT id, timestamp, latitude, longitude FROM hotspots
        WHERE timestamp >= '2026-08-21 00:00:00+00'
          AND timestamp < '2026-08-23 00:00:00+00'
          AND id LIKE 'FIRMS-%'
          AND source IN ('VIIRS_SNPP_NRT', 'VIIRS_NOAA20_NRT', 'VIIRS_NOAA21_NRT')
    """))
    matched = [{"id": row.id} for row in rows if _is_demo(row)]
    if matched:
        db.execute(text("""
            UPDATE hotspots SET source = 'DEMO',
                ml_type = CASE
                    WHEN ml_type IN ('agricultural', 'wildfire') THEN 'natural_fire'
                    WHEN ml_type = 'gas_flare' THEN 'industrial_thermal_source'
                    ELSE ml_type
                END
            WHERE id = :id
        """), matched)


def downgrade():
    # Provenance correction only. Keep the accurate attribution on schema rollback.
    pass
