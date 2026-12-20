export type HotspotType =
  | 'industrial_thermal_source'
  | 'mining_thermal_source'
  | 'natural_fire'
  | 'unknown';

export type Severity = 'low' | 'medium' | 'high' | 'critical';

export type HotspotStatus = 'active' | 'resolved' | 'monitoring';

export interface Hotspot {
  id: string;
  latitude: number;
  longitude: number;
  type: HotspotType;  // Raw FIRMS telemetry type
  brightness: number;
  confidence: number; // NASA FIRMS confidence
  severity: Severity;
  timestamp: string;
  facilityId: string | null;
  status: HotspotStatus;
  frp?: number;
  // Phase 6 ML Prediction fields
  mlType?: HotspotType;
  mlConfidence?: number | null;
  modelVersion?: string;
  mlExplanation?: string | Record<string, unknown>;
  // ESA WorldCover 10m land-cover context
  landCoverClass?: number;
  landCoverName?: string;
}

export const HOTSPOT_COLORS: Record<HotspotType, string> = {
  industrial_thermal_source: '#FF4444',
  mining_thermal_source: '#FF8C00',
  natural_fire: '#3DB86B',
  unknown: '#4A5568',
};

export const HOTSPOT_LABELS: Record<HotspotType, string> = {
  industrial_thermal_source: 'Industrial Heat',
  mining_thermal_source: 'Mining',
  natural_fire: 'Vegetation Fire',
  unknown: 'Unclassified',
};


export function sourceEvidence(value: Hotspot['mlExplanation']): Record<string, unknown> {
  try {
    const parsed = typeof value === 'string' ? JSON.parse(value) : value;
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

export function hotspotLabel(h: Pick<Hotspot, 'type' | 'mlType' | 'mlExplanation' | 'landCoverClass'>): string {
  const category = h.mlType || h.type;
  const subtype = sourceEvidence(h.mlExplanation).subtype;
  if (category === 'industrial_thermal_source') {
    if (subtype === 'industrial_fire_candidate') return 'Possible Industrial Fire';
    if (subtype === 'persistent_industrial_heat') return 'Persistent Industrial Heat';
  }
  if (category === 'natural_fire') {
    if (subtype === 'cropland_fire' || h.landCoverClass === 40) return 'Cropland Fire';
    if (subtype === 'tree_cover_fire' || [10, 95].includes(h.landCoverClass ?? 0)) return 'Tree Cover Fire';
  }
  return HOTSPOT_LABELS[category] || 'Unclassified';
}
