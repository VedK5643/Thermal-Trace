# ThermalTrace

**AI-based detection and classification of industrial fires and persistent thermal sources**
Built for Smart India Hackathon 2026 — Problem Statement SIH26162

ThermalTrace classifies satellite thermal detections across India by combining NASA FIRMS satellite data, OpenStreetMap infrastructure, and an XGBoost classifier. A satellite hotspot only tells you something is hot — ThermalTrace analyzes persistence, thermal intensity, and nearby infrastructure to classify each source as **industrial, mining, agricultural fire, or unclassified**.

---

## How It Works

```
NASA FIRMS Observations → Normalization → Spatial Source Grouping
   → Temporal Persistence Analysis → OSM Context → Feature Engineering
   → XGBoost Classification → FastAPI Backend → React + MapLibre UI
```

**Weak supervision:** there's no large verified ground-truth dataset for this, so labels are derived from observable evidence — persistent sources near industrial/quarry OSM tags are labeled accordingly, and non-persistent sources with no nearby infrastructure are labeled agricultural fire. These are weak labels, not verified truth.

**Model:** XGBoost, trained on 8 features (persistence, thermal intensity/variability, temporal spread, distance to nearest infrastructure). Lat/long were deliberately excluded to stop the model from memorizing locations instead of learning generalizable patterns.

## Results

| Metric | Result |
|---|---|
| Test Accuracy | 95.93% |
| Balanced Accuracy | 89.20% |
| Macro ROC-AUC | 0.9932 |

Strongest on agricultural-fire and unclassified categories. Industrial vs. mining remains the hardest distinction, since both show similar persistent thermal behavior. (Metrics are against the weak-label framework, not independently verified ground truth.)

## Scale

- 5.7M+ raw VIIRS observations → 4.7M+ spatial source groups
- 41K+ supervised training source groups
- 80K+ OSM infrastructure features
- ~1 hour FIRMS sync interval

## Tech Stack

- **Frontend:** React, TypeScript, Vite, MapLibre, Zustand, TanStack Query
- **Backend:** Python, FastAPI, SQLAlchemy, asyncpg, GeoAlchemy2
- **Data:** PostgreSQL + PostGIS (Supabase), Redis (Upstash)
- **Deployment:** Vercel (frontend), Render (backend)

## Getting Started

### Backend
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Requires `DATABASE_URL`, `DATABASE_URL_SESSION`, `REDIS_URL`, `FIRMS_MAP_KEY`, `FRONTEND_ORIGIN`, `ENVIRONMENT`.

### Frontend
```bash
cd frontend
npm install
npm run dev
```
Requires `VITE_API_URL`, `VITE_SUPABASE_URL`, `VITE_SUPABASE_ANON_KEY`, `VITE_MAP_PROVIDER`.



## Team

- **Yash Pandey** — Frontend (React, TypeScript, MapLibre, UI/UX)
- **Vedagya** — Backend architecture, ML pipeline, data engineering, model integration

---

*Satellite Data → Geospatial Context → Machine Learning → Actionable Intelligence*
