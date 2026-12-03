"""Tests for geospatial math, bearing calculations, and geofence skip logic."""

from __future__ import annotations

import pytest

from sightseeing.geo import (
    bearing_to_cardinal,
    estimate_walking_minutes,
    haversine_distance_m,
    initial_bearing_deg,
    normalize_poi_name,
    relative_direction,
    should_skip_live_update,
)


def test_haversine_distance_known_landmarks() -> None:
    # Casa Rosada (-34.608056, -58.370278) to Cabildo (-34.608833, -58.373806) ~335 m
    dist = haversine_distance_m(-34.608056, -58.370278, -34.608833, -58.373806)
    assert 310.0 <= dist <= 360.0
    assert haversine_distance_m(-34.608, -58.371, -34.608, -58.371) == 0.0


def test_initial_bearing_and_cardinals() -> None:
    assert initial_bearing_deg(0.0, 0.0, 1.0, 0.0) == pytest.approx(0.0, abs=0.1)
    assert initial_bearing_deg(0.0, 0.0, 0.0, 1.0) == pytest.approx(90.0, abs=0.1)
    assert initial_bearing_deg(1.0, 0.0, 0.0, 0.0) == pytest.approx(180.0, abs=0.1)
    assert initial_bearing_deg(0.0, 1.0, 0.0, 0.0) == pytest.approx(270.0, abs=0.1)

    assert bearing_to_cardinal(0.0, "en") == "N"
    assert bearing_to_cardinal(225.0, "es") == "SO"
    assert bearing_to_cardinal(270.0, "es") == "O"


def test_relative_direction_en_and_es() -> None:
    assert relative_direction(None, 90.0, "en") is None
    assert relative_direction(90.0, 95.0, "en") == "ahead of you"
    assert relative_direction(90.0, 180.0, "en") == "to your right"
    assert relative_direction(90.0, 270.0, "en") == "behind you"
    assert relative_direction(90.0, 0.0, "en") == "to your left"
    assert relative_direction(180.0, 182.0, "es") == "justo delante de vos"
    assert relative_direction(0.0, 90.0, "es") == "a tu derecha"


def test_walking_minutes_and_normalization() -> None:
    assert estimate_walking_minutes(0.0) == 0.0
    assert estimate_walking_minutes(405.0) == pytest.approx(5.0, abs=0.1)
    assert normalize_poi_name("Pirámide de Mayo!") == "piramide de mayo"
    assert normalize_poi_name("Basílica  del  Pilar") == "basilica del pilar"


def test_should_skip_live_update_gates() -> None:
    skip_acc, reason_acc, _ = should_skip_live_update(
        -34.6080, -58.3710, -34.6070, -58.3700, accuracy_m=150.0, min_move_m=40.0, max_accuracy_m=80.0
    )
    assert skip_acc is True
    assert reason_acc == "low_accuracy"

    # Tiny movement (< 40m)
    skip_move, reason_move, dist = should_skip_live_update(
        -34.60800, -58.37100, -34.60808, -58.37100, accuracy_m=10.0, min_move_m=40.0, max_accuracy_m=80.0
    )
    assert skip_move is True
    assert reason_move == "insufficient_movement"
    assert dist < 40.0

    # Valid movement (~111m)
    skip_ok, reason_ok, dist_ok = should_skip_live_update(
        -34.60800, -58.37100, -34.60900, -58.37100, accuracy_m=12.0, min_move_m=40.0, max_accuracy_m=80.0
    )
    assert skip_ok is False
    assert reason_ok == ""
    assert dist_ok > 100.0
