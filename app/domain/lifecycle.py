"""Timestamp-driven order lifecycle simulator.

Status is derived purely from (placed_at, accept_after_s, prep_s, travel_s, cancelled_at, now).
No mutable status column, no background worker -> survives restarts identically.

Lifecycle:
    PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED
    (or CANCELLED if cancelled_at is set; cancellation allowed only before OUT_FOR_DELIVERY)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ORDER_STAGES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
CANCELLABLE_STATUSES = ("PLACED", "ACCEPTED", "PREPARING")


@dataclass(frozen=True)
class OrderSchedule:
    accept_after_s: int
    prep_s: int
    travel_s: int


@dataclass(frozen=True)
class OrderStatusSnapshot:
    status: str
    elapsed_seconds: int
    remaining_eta_minutes: int
    cancellable: bool
    timeline: list[dict[str, str | None]]


def build_schedule(prep_minutes: int, travel_minutes: int, accept_after_seconds: int, time_scale: float) -> OrderSchedule:
    scale = max(time_scale, 0.01)
    accept_s = max(1, round(accept_after_seconds / scale))
    prep_s = max(1, round((prep_minutes * 60) / scale))
    travel_s = max(1, round((travel_minutes * 60) / scale))
    return OrderSchedule(accept_after_s=accept_s, prep_s=prep_s, travel_s=travel_s)


def compute_status(
    *,
    placed_at: datetime,
    accept_after_s: int,
    prep_s: int,
    travel_s: int,
    cancelled_at: datetime | None,
    now: datetime | None = None,
) -> OrderStatusSnapshot:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    # Stage transition timestamps:
    # PLACED:           t = 0
    # ACCEPTED:         t = accept_after_s
    # PREPARING:        t = accept_after_s + prep_start_offset (15% of prep, min 1s)
    # OUT_FOR_DELIVERY: t = accept_after_s + prep_s
    # DELIVERED:        t = accept_after_s + prep_s + travel_s
    prep_start_s = accept_after_s + max(1, min(prep_s - 1, round(prep_s * 0.15))) if prep_s > 1 else accept_after_s
    t_accepted = placed_at + timedelta(seconds=accept_after_s)
    t_preparing = placed_at + timedelta(seconds=prep_start_s)
    t_out = placed_at + timedelta(seconds=accept_after_s + prep_s)
    t_delivered = placed_at + timedelta(seconds=accept_after_s + prep_s + travel_s)

    elapsed = max(0, int((now - placed_at).total_seconds()))

    if cancelled_at is not None:
        return OrderStatusSnapshot(
            status="CANCELLED",
            elapsed_seconds=elapsed,
            remaining_eta_minutes=0,
            cancellable=False,
            timeline=[
                {"stage": "PLACED", "at": placed_at.isoformat()},
                {"stage": "CANCELLED", "at": cancelled_at.isoformat()},
            ],
        )

    total_s = accept_after_s + prep_s + travel_s
    if now >= t_delivered:
        status = "DELIVERED"
        rem_min = 0
    elif now >= t_out:
        status = "OUT_FOR_DELIVERY"
        rem_min = max(1, int(((t_delivered - now).total_seconds() + 59) // 60))
    elif now >= t_preparing:
        status = "PREPARING"
        rem_min = max(1, int(((t_delivered - now).total_seconds() + 59) // 60))
    elif now >= t_accepted:
        status = "ACCEPTED"
        rem_min = max(1, int(((t_delivered - now).total_seconds() + 59) // 60))
    else:
        status = "PLACED"
        rem_min = max(1, int(((total_s - elapsed) + 59) // 60))

    def _reached(ts: datetime) -> str | None:
        return ts.isoformat() if now >= ts else None

    timeline = [
        {"stage": "PLACED", "at": placed_at.isoformat()},
        {"stage": "ACCEPTED", "at": _reached(t_accepted)},
        {"stage": "PREPARING", "at": _reached(t_preparing)},
        {"stage": "OUT_FOR_DELIVERY", "at": _reached(t_out)},
        {"stage": "DELIVERED", "at": _reached(t_delivered)},
    ]
    return OrderStatusSnapshot(
        status=status,
        elapsed_seconds=elapsed,
        remaining_eta_minutes=rem_min,
        cancellable=status in CANCELLABLE_STATUSES,
        timeline=timeline,
    )
