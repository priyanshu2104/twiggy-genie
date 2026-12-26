import pytest

from app.domain.geo import eta_minutes, haversine_km, travel_minutes


def test_haversine_known_distance():
    # One degree of latitude along a meridian is ~111.2 km on the mean-radius sphere.
    assert haversine_km(12.0, 77.0, 13.0, 77.0) == pytest.approx(111.2, abs=0.1)
    # Symmetric.
    assert haversine_km(12.9, 77.5, 13.0, 77.6) == pytest.approx(haversine_km(13.0, 77.6, 12.9, 77.5))
    assert haversine_km(12.97, 77.59, 12.97, 77.59) == 0


def test_travel_minutes_rounds_up_and_has_floor():
    # 5 km * 1.3 road factor / 20 km/h = 19.5 min -> 20
    assert travel_minutes(5, 1.3, 20) == 20
    assert travel_minutes(0, 1.3, 20) == 1


def test_eta_is_prep_plus_travel():
    assert eta_minutes(15, 5, 1.3, 20) == 35
