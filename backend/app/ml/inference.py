"""
Production ML Inference Service.
Runs real-time prediction on satellite observations and produces feature explanations (SHAP/Feature Importance).
"""
import json
import logging
from typing import Any, Dict, List, Optional
import numpy as np

from sqlalchemy.ext.asyncio import AsyncSession

from app.ml.source_features import build_source_features, InsufficientHistoryError, MissingOSMDataError
from app.ml.model import model_manager
from app.ml.schemas import MLPredictionOutput, HotspotMLType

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

            # The notebook used the OSM tag to split mines from industry.
            # That tag is absent from the frozen model's numeric input.
            site = feature_vector.nearest_osm_type
            nearby = feature_vector.nearest_osm_distance_km <= 2.0
            context = {
                "obs_count": int(feature_vector.obs_count),
                "months_active": int(feature_vector.months_active),
                "nearest_osm_distance_km": round(feature_vector.nearest_osm_distance_km, 3),
            }
            if firms_static_source:
                context["firms_static_source"] = True
            if nearby and site:
                context["nearby_osm_type"] = site
                if site == "landuse_quarry":
                    context["site_context"] = "Mapped quarry nearby"
                elif site in {"power_plant", "man_made_works", "man_made_chimney", "landuse_industrial"} or site.startswith("industrial_"):
                    context["site_context"] = "Mapped industrial site nearby"

            # For a single VIIRS observation, require both the provider's static
            # source flag and a specifically tagged site within 200 m (approx.).
            colocated_site = (
                feature_vector.nearest_osm_distance_km <= 0.2
                and site in {"landuse_quarry", "man_made_chimney", "man_made_works", "power_plant"}
            )
            static_match = firms_static_source and colocated_site
            persistent_match = (
                "site_context" in context
                and feature_vector.months_active >= 9
                and feature_vector.monsoon_active
            )
            if static_match or persistent_match:
                source_type = "mining_thermal_source" if site == "landuse_quarry" else "industrial_thermal_source"
                return MLPredictionOutput(
                    ml_type=source_type,
                    ml_confidence=None,
                    model_version="viirs-static-osm-v1" if static_match else "persistence-osm-v1",
                    ml_explanation=context,
                )

            X_val = np.array([feature_vector.to_list()], dtype=np.float32)

            # 2. XGBoost Predict Proba
            model = model_manager.model
            probabilities = model.predict_proba(X_val)[0]
            class_names = model_manager.class_names

            max_idx = int(np.argmax(probabilities))
            max_prob = float(probabilities[max_idx])
            pred_class = class_names[max_idx]

            # 3. Abstention Check (if confidence < 0.45, return 'unknown')
            if max_prob < CONFIDENCE_ABSTENTION_THRESHOLD:
                final_type: HotspotMLType = "unknown"
            else:
                final_type = pred_class if pred_class in ("industrial_thermal_source", "mining_thermal_source", "natural_fire", "unknown") else "unknown"

            if final_type == "unknown" and colocated_site:
                context["candidate_type"] = (
                    "mining_thermal_source" if site == "landuse_quarry" else "industrial_thermal_source"
                )

            return MLPredictionOutput(
                ml_type=final_type,
                ml_confidence=round(max_prob, 3),
                model_version=model_manager.model_version,
                ml_explanation=context
            )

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
                observation_id=obs.get("id"),
                firms_static_source=obs.get("firms_static_source") is True,
            )
            results.append(res)
        return results


ml_inference_service = MLInferenceService()
