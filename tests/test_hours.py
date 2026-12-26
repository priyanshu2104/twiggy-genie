from datetime import datetime, time, timezone

import pytest

from app.domain.hours import IST, is_open_now, parse_hours, within_hours


def ist(h, m=0):
    return datetime(2026, 12, 26, h, m, tzinfo=IST)


def test_parse_hours():
    assert parse_hours("10:00-23:00") == (time(10), time(23))
    assert parse_hours("18:00-02:00") == (time(18), time(2))
    for bad in ("10-23", "10:00", "10:00-10:00"):
        with pytest.raises(ValueError):
            parse_hours(bad)


@pytest.mark.parametrize("h,m,expected", [(9, 59, False), (10, 0, True), (22, 59, True), (23, 0, False)])
def test_day_window_half_open(h, m, expected):
    assert within_hours(time(10), time(23), ist(h, m)) is expected


@pytest.mark.parametrize("h,expected", [(17, False), (18, True), (23, True), (0, True), (1, True), (2, False), (12, False)])
def test_overnight_window(h, expected):
    assert within_hours(time(18), time(2), ist(h)) is expected


def test_evaluated_in_ist_not_utc():
    # 04:00 UTC is 09:30 IST: closed for a 10:00 opening, even though 04:00 < 10:00 either way.
    # 05:00 UTC is 10:30 IST: open. A UTC-naive implementation would say closed.
    assert within_hours(time(10), time(23), datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)) is False
    assert within_hours(time(10), time(23), datetime(2026, 12, 26, 5, 0, tzinfo=timezone.utc)) is True


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        within_hours(time(10), time(23), datetime(2026, 12, 26, 12, 0))


def test_listed_closed_is_never_open():
    assert is_open_now(False, time(10), time(23), ist(12)) is False
    assert is_open_now(True, time(10), time(23), ist(12)) is True
