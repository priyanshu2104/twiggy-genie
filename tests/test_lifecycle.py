from datetime import datetime, timedelta, timezone

from app.domain.lifecycle import build_schedule, compute_status


def test_order_lifecycle_progression_from_timestamps():
    placed = datetime(2026, 12, 26, 7, 0, 0, tzinfo=timezone.utc)
    sched = build_schedule(prep_minutes=10, travel_minutes=10, accept_after_seconds=60, time_scale=1.0)
    assert (sched.accept_after_s, sched.prep_s, sched.travel_s) == (60, 600, 600)

    def at(sec: int):
        return compute_status(
            placed_at=placed,
            accept_after_s=sched.accept_after_s,
            prep_s=sched.prep_s,
            travel_s=sched.travel_s,
            cancelled_at=None,
            now=placed + timedelta(seconds=sec),
        )

    assert at(0).status == "PLACED" and at(0).cancellable is True
    assert at(59).status == "PLACED"
    assert at(60).status == "ACCEPTED" and at(60).cancellable is True
    assert at(150).status == "PREPARING" and at(150).cancellable is True
    assert at(660).status == "OUT_FOR_DELIVERY" and at(660).cancellable is False
    assert at(1260).status == "DELIVERED" and at(1260).cancellable is False
    assert at(1260).remaining_eta_minutes == 0


def test_cancelled_order_stays_cancelled():
    placed = datetime(2026, 12, 26, 7, 0, 0, tzinfo=timezone.utc)
    cancelled = placed + timedelta(seconds=30)
    snap = compute_status(
        placed_at=placed,
        accept_after_s=60,
        prep_s=600,
        travel_s=600,
        cancelled_at=cancelled,
        now=placed + timedelta(hours=2),
    )
    assert snap.status == "CANCELLED"
    assert snap.cancellable is False
    assert snap.remaining_eta_minutes == 0
