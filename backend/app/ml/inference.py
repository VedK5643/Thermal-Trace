"""Classify FIRMS detections using the trained source model and observed site context."""
import json
import logging
from typing import Any, Dict, List, Optional
import numpy as np

from sqlalchemy.ext.asyncio import AsyncSession

from app.ml.source_features import (
    InsufficientHistoryError, MissingOSMDataError, SourceFeatureVector, build_source_features,
)
from app.ml.model import model_manager
from app.ml.schemas import MLPredictionOutput

logger = logging.getLogger(__name__)

# Minimum confidence threshold required for non-unknown classification
CONFIDENCE_ABSTENTION_THRESHOLD = 0.45


def recorded_static_source(explanation: Optional[str]) -> bool:
    """Recover the original VIIRS flag when reclassifying a stored observation."""
    try:
        value = json.loads(explanation) if explanation else {}
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get("firms_static_source") is True


# Screening rules for near-real-time feeds without a static-source flag.
# Distances are approximate. A single detection needs independent support.
INDUSTRIAL_SITES = {
    "power_plant", "man_made_works", "man_made_chimney", "industrial_refinery",
    "industrial_steelmaking", "industrial_oil", "industrial_chemical",
}
MINING_SITES = {"landuse_quarry", "industrial_mine", "industrial_mining"}
VEGETATION = {10, 20, 30, 40, 90, 95, 100}


def classify_source(
    features: SourceFeatureVector, model_class: str, score: float, *,
    land_cover: Optional[int], frp: Optional[float], confidence: Optional[float], static: bool,
) -> MLPredictionOutput:
    """Keep the independent model score separate from spatial rule decisions."""
    site = features.nearest_osm_type
    distance = features.site_distance_km
    if distance is None:
        distance = features.nearest_osm_distance_km
    mining = site in MINING_SITES
    specific = mining or site in INDUSTRIAL_SITES
    mapped = specific or site == "landuse_industrial"
    close = mapped and distance <= 0.375
    recurring = features.nearby_days >= 3 and features.nearby_span_days >= 7
    persistent = features.months_active >= 9 and features.monsoon_active
    reliable = confidence is not None and confidence >= 60 and frp is not None and frp > 0
    compatible = land_cover == (60 if mining else 50)
    evidence = {
        "obs_count": int(features.obs_count),
        "months_active": int(features.months_active),
        "nearby_days": features.nearby_days,
        "nearby_span_days": features.nearby_span_days,
        "nearest_osm_distance_km": round(distance, 3),
        "nearby_osm_type": site,
        "land_cover_class": land_cover,
        "firms_static_source": static,
        "model_class": model_class,
        "model_score": round(score, 3),
        "base_model": model_manager.model_version,
    }
    source = "mining_thermal_source" if mining else "industrial_thermal_source"
    decision = "model"
    result = model_class if score >= CONFIDENCE_ABSTENTION_THRESHOLD else "unknown"
    if specific and distance <= 0.2 and static:
        decision = "viirs-static-osm-v1"
        result = source
    elif mapped and distance <= 2 and persistent:
        decision = "persistence-osm-v1"
        result = source
    elif close and recurring and (compatible or (specific and not land_cover)):
        decision = "recurring-osm-v1"
        result = source
    elif close and reliable and compatible and (specific or distance <= 0.2):
        decision = "worldcover-osm-v1"
        result = source
    elif static or close or land_cover in {50, 60, 70, 80} or (recurring and not land_cover):
        # A weak seasonal prior cannot resolve conflicting surface evidence.
        if result != "unknown":
            decision = "conflicting-context-v1"
            result = "unknown"
    elif land_cover in VEGETATION and reliable and not recurring and features.months_active <= 3:
        if result == "unknown":
            decision = "worldcover-vegetation-v1"
            result = "natural_fire"

    if result == "natural_fire":
        if land_cover == 40:
            evidence["subtype"] = "cropland_fire"
        elif land_cover in {10, 95}:
            evidence["subtype"] = "tree_cover_fire"
        elif land_cover in VEGETATION:
            evidence["subtype"] = "vegetation_fire"
    elif result == "industrial_thermal_source":
        baseline = features.prior_daily_frp
        if baseline is not None and reliable and frp >= 3 * baseline and close:
            evidence["subtype"] = "industrial_fire_candidate"
            evidence["prior_daily_peak_median_mw"] = round(baseline, 3)
        elif recurring or persistent:
            evidence["subtype"] = "persistent_industrial_heat"
    elif result == "unknown" and distance <= 0.2 and specific:
        evidence["candidate_type"] = source

    return MLPredictionOutput(
        ml_type=result,
        ml_confidence=round(score, 3) if decision == "model" else None,
        model_version=model_manager.model_version if decision == "model" else decision,
        ml_explanation=evidence,
    )


class MLInferenceService:
    """Service executing real-time ML classification and explanation."""

    def __init__(self):
        # Ensure model is loaded into memory
        model_manager.load_model()

    async def predict_observation(
        self,
        db: AsyncSession,
        *,
        latitude: float,
        longitude: float,
        timestamp: Any,
        frp: Optional[float] = None,
        observation_id: Optional[str] = None,
        firms_static_source: bool = False,
        land_cover_class: Optional[int] = None,
        confidence: Optional[float] = None,
    ) -> MLPredictionOutput:
        """Runs ML inference on a single thermal observation using historical DB features."""
        if not model_manager.is_loaded:
            model_manager.load_model()

        # Fallback if model loading fails
        if not model_manager.is_loaded:
            return MLPredictionOutput(
                ml_type="unknown",
                ml_confidence=0.0,
                model_version="thermalwatch-v1",
                ml_explanation={"status": "Model uninitialized", "firms_static_source": firms_static_source}
            )

        try:
            # 1. Feature Extraction (Async DB query)
            feature_vector = await build_source_features(
                db=db,
                latitude=latitude,
                longitude=longitude,
                cutoff_ts=timestamp,
                current_frp=frp,
                observation_id=observation_id,
                allow_single_obs_fallback=True,
            )

            inputs = np.array([feature_vector.to_list()], dtype=np.float32)
            probabilities = model_manager.model.predict_proba(inputs)[0]
            best = int(np.argmax(probabilities))
            prediction = classify_source(
                feature_vector, model_manager.class_names[best], float(probabilities[best]),
                land_cover=land_cover_class, frp=frp, confidence=confidence, static=firms_static_source,
            )

            prediction.ml_explanation["class_scores"] = {
                name: round(float(value), 4)
                for name, value in zip(model_manager.class_names, probabilities)
            }
            return prediction

        except InsufficientHistoryError as e:
            logger.info(f"Insufficient history for inference: {e}")
            return MLPredictionOutput(
                ml_type="unknown",
                ml_confidence=0.0,
                model_version=model_manager.model_version,
                ml_explanation={"error": "Insufficient history", "firms_static_source": firms_static_source}
            )
        except MissingOSMDataError as e:
            logger.error(f"Missing OSM data: {e}")
            return MLPredictionOutput(
                ml_type="unknown",
                ml_confidence=0.0,
                model_version=model_manager.model_version,
                ml_explanation={"error": "Missing OSM data", "firms_static_source": firms_static_source}
            )
        except Exception as e:
            logger.error(f"ML inference error: {e}", exc_info=True)
            return MLPredictionOutput(
                ml_type="unknown",
                ml_confidence=0.0,
                model_version=model_manager.model_version,
                ml_explanation={"error": str(e), "firms_static_source": firms_static_source}
            )

    async def predict_batch(
        self,
        db: AsyncSession,
        observations: List[Dict[str, Any]]
    ) -> List[MLPredictionOutput]:
        """Runs ML inference on a list of thermal observation dicts."""
        results = []
        for obs in observations:
            res = await self.predict_observation(
                db=db,
                latitude=obs.get("latitude", 0.0),
                longitude=obs.get("longitude", 0.0),
                timestamp=obs.get("timestamp"),
                frp=obs.get("frp"),
                land_cover_class=obs.get("land_cover_class"),
                confidence=obs.get("confidence"),
                observation_id=obs.get("id"),
                firms_static_source=obs.get("firms_static_source") is True,
            )
            results.append(res)
        return results


ml_inference_service = MLInferenceService()
