"""Geospatial math utilities: Haversine distance, bearings, geofencing, and name keys."""

from __future__ import annotations

import math
import re
import unicodedata

# Mean volumetric Earth radius (IUGG) in meters.
EARTH_RADIUS_M = 6_371_008.8

_CARDINALS_EN = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
_CARDINALS_ES = ("N", "NE", "E", "SE", "S", "SO", "O", "NO")

_RELATIVE_LABELS = {
    "en": (
        "ahead of you",
        "ahead to your right",
        "to your right",
        "behind to your right",
        "behind you",
        "behind to your left",
        "to your left",
        "ahead to your left",
    ),
    "es": (
        "justo delante de vos",
        "adelante a tu derecha",
        "a tu derecha",
        "atrás a tu derecha",
        "detrás tuyo",
        "atrás a tu izquierda",
        "a tu izquierda",
        "adelante a tu izquierda",
    ),
}


def haversine_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 points."""
    if lat1 == lat2 and lon1 == lon2:
        return 0.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    sin_half_phi = math.sin(d_phi / 2.0)
    sin_half_lambda = math.sin(d_lambda / 2.0)

    a = (
        sin_half_phi * sin_half_phi
        + math.cos(phi1) * math.cos(phi2) * sin_half_lambda * sin_half_lambda
    )
    a = min(1.0, max(0.0, a))
    central_angle = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_M * central_angle


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return initial forward azimuth from point 1 to point 2 in `[0, 360)` degrees."""
    if lat1 == lat2 and lon1 == lon2:
        return 0.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lambda = math.radians(lon2 - lon1)

    y = math.sin(d_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lambda)
    theta = math.atan2(y, x)
    return (math.degrees(theta) + 360.0) % 360.0


def bearing_to_cardinal(bearing_deg: float, lang: str = "en") -> str:
    """Convert an azimuth in degrees into an 8-point compass direction."""
    labels = _CARDINALS_ES if lang.lower().startswith("es") else _CARDINALS_EN
    index = int(((bearing_deg % 360.0) + 22.5) // 45.0) % 8
    return labels[index]


def relative_direction(
    user_heading_deg: float | None,
    target_bearing_deg: float,
    lang: str = "en",
) -> str | None:
    """Describe where a landmark sits relative to the user's travel heading."""
    if user_heading_deg is None:
        return None

    # Signed angular delta wrapped into [-180, 180)
    delta = (target_bearing_deg - user_heading_deg + 180.0) % 360.0 - 180.0
    normalized = (delta + 360.0) % 360.0
    index = int((normalized + 22.5) // 45.0) % 8
    key = "es" if lang.lower().startswith("es") else "en"
    return _RELATIVE_LABELS[key][index]


def estimate_walking_minutes(distance_m: float, speed_mps: float = 1.35) -> float:
    """Estimate pedestrian walking time in minutes (~4.86 km/h default)."""
    if distance_m <= 0.0 or speed_mps <= 0.0:
        return 0.0
    return round((distance_m / speed_mps) / 60.0, 1)


def should_skip_live_update(
    last_lat: float | None,
    last_lon: float | None,
    new_lat: float,
    new_lon: float,
    accuracy_m: float | None,
    min_move_m: float,
    max_accuracy_m: float,
) -> tuple[bool, str, float]:
    """Evaluate GPS accuracy and movement threshold for live-location throttling.

    Returns `(should_skip, reason, distance_moved_m)`.
    """
    distance = (
        haversine_distance_m(last_lat, last_lon, new_lat, new_lon)
        if last_lat is not None and last_lon is not None
        else float("inf")
    )

    if accuracy_m is not None and accuracy_m > max_accuracy_m:
        return True, "low_accuracy", 0.0 if distance == float("inf") else distance

    if last_lat is not None and last_lon is not None and distance < min_move_m:
        return True, "insufficient_movement", distance

    return False, "", 0.0 if distance == float("inf") else distance


def normalize_poi_name(name: str) -> str:
    """Normalize landmark names (NFKD accent strip + lowercase alphanumeric) for deduplication."""
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_text.lower()).strip()
    return cleaned
