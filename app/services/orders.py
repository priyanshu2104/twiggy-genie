"""Order preview, confirmation, placement, tracking, and cancellation.

Every safety and commerce invariant is re-verified in server code at both preview_order and
place_order, regardless of whether the caller is REST, MCP, or the Genie agent.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.domain.errors import ConflictError, GuardrailError, NotFoundError, ValidationError
from app.domain.geo import eta_minutes, haversine_km, travel_minutes
from app.domain.guards import (
    DishCheckInput,
    cart_fingerprint,
    check_dish_allowed,
    compute_reconfirmation_reasons,
)
from app.domain.hours import is_open_now
from app.domain.lifecycle import build_schedule, compute_status
from app.models import Cart, CartItem, Order, OrderConfirmation, OrderItem, Profile, Restaurant


def _new_confirmation_id() -> str:
    return f"cnf_{secrets.token_urlsafe(18)}"


def _new_order_id() -> str:
    return f"ord_{secrets.token_urlsafe(12)}"


async def _load_non_empty_cart(session: AsyncSession, profile: Profile) -> tuple[Cart, Restaurant]:
    cart = await session.scalar(
        select(Cart)
        .options(selectinload(Cart.items).selectinload(CartItem.dish))
        .where(Cart.user_id == profile.user_id)
    )
    if cart is None or not cart.items or cart.restaurant_id is None:
        raise ValidationError("Your cart is empty.", code="EMPTY_CART")

    restaurant = await session.get(Restaurant, cart.restaurant_id)
    if restaurant is None:
        raise NotFoundError("Restaurant not found.")
    return cart, restaurant


def _validate_cart_guardrails(
    *,
    cart: Cart,
    restaurant: Restaurant,
    profile: Profile,
    max_total: int | None,
    settings: Settings,
    now: datetime,
) -> tuple[int, int, int, float, int, int, str]:
    """Re-verify open hours, diet, allergens, and max_total. Returns pricing + ETA + fingerprint."""
    if not is_open_now(restaurant.is_open, restaurant.open_time, restaurant.close_time, now):
        raise GuardrailError(
            f"{restaurant.name} ({restaurant.id}) is currently closed and cannot take orders.",
            code="RESTAURANT_CLOSED",
            details={"restaurant_id": restaurant.id},
        )

    for ci in cart.items:
        check_dish_allowed(
            profile.diet,
            profile.allergens,
            DishCheckInput(
                id=ci.dish.id,
                name=ci.dish.name,
                veg_type=ci.dish.veg_type,
                jain_friendly=ci.dish.jain_friendly,
                allergens=ci.dish.allergens,
            ),
        )

    subtotal = sum(ci.dish.price * ci.quantity for ci in cart.items)
    delivery_fee = settings.delivery_fee
    total = subtotal + delivery_fee

    if max_total is not None and total > max_total:
        raise GuardrailError(
            f"Order total ₹{total} exceeds your stated limit of ₹{max_total}.",
            code="OVER_MAX_TOTAL",
            details={"total": total, "max_total": max_total},
        )

    dist_km = haversine_km(profile.lat, profile.lng, restaurant.lat, restaurant.lng)
    t_min = travel_minutes(dist_km, settings.road_factor, settings.rider_speed_kmph)
    max_prep = max(ci.dish.prep_minutes for ci in cart.items)

    fp = cart_fingerprint(
        restaurant.id,
        [(ci.dish.id, ci.quantity, ci.dish.price) for ci in cart.items],
        profile.address_line,
        profile.lat,
        profile.lng,
    )
    return subtotal, delivery_fee, total, dist_km, max_prep, t_min, fp


async def preview_order(
    session: AsyncSession,
    *,
    profile: Profile,
    max_total: int | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate the user's cart and issue a single-use, expiring confirmation id."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    if max_total is not None and max_total <= 0:
        raise ValidationError("max_total must be a positive integer in rupees.")

    cart, restaurant = await _load_non_empty_cart(session, profile)
    subtotal, delivery_fee, total, dist_km, max_prep, t_min, fp = _validate_cart_guardrails(
        cart=cart,
        restaurant=restaurant,
        profile=profile,
        max_total=max_total,
        settings=settings,
        now=now,
    )
    eta = eta_minutes(max_prep, dist_km, settings.road_factor, settings.rider_speed_kmph)
    reasons = compute_reconfirmation_reasons(
        total=total,
        high_value_threshold=settings.high_value_threshold,
        profile_budget=profile.budget,
        max_total=max_total,
    )

    items_snapshot = [
        {
            "dish_id": ci.dish.id,
            "name": ci.dish.name,
            "unit_price": ci.dish.price,
            "quantity": ci.quantity,
            "line_total": ci.dish.price * ci.quantity,
        }
        for ci in cart.items
    ]
    expires_at = now + timedelta(seconds=settings.confirmation_ttl_seconds)
    conf = OrderConfirmation(
        id=_new_confirmation_id(),
        user_id=profile.user_id,
        restaurant_id=restaurant.id,
        fingerprint=fp,
        items=items_snapshot,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=total,
        eta_minutes=eta,
        second_confirmation_reasons=reasons,
        is_reconfirmation=False,
        parent_confirmation_id=None,
        max_total=max_total,
        created_at=now,
        expires_at=expires_at,
    )
    session.add(conf)
    await session.commit()

    return {
        "confirmation_id": conf.id,
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
        },
        "items": items_snapshot,
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "total": total,
        "eta_minutes": eta,
        "delivery_address": profile.address_line,
        "max_total": max_total,
        "profile_budget": profile.budget,
        "requires_reconfirmation": bool(reasons),
        "reconfirmation_reasons": reasons,
        "expires_at": expires_at.isoformat(),
    }


def _reconfirmation_message(total: int, reasons: list[str], profile_budget: int | None, threshold: int) -> str:
    parts: list[str] = []
    if "above_2000" in reasons:
        parts.append(f"exceeds ₹{threshold:,}")
    if "over_budget" in reasons and profile_budget is not None:
        parts.append(f"exceeds your profile budget of ₹{profile_budget:,}")
    detail = " and ".join(parts) if parts else "requires a second confirmation"
    return (
        f"This order total is ₹{total:,}, which {detail}. "
        "Please confirm with the user again, then call place_order with the new confirmation_id."
    )


async def place_order(
    session: AsyncSession,
    *,
    profile: Profile,
    confirmation_id: str,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Place an order using a valid, unexpired, single-use confirmation id.

    If the order exceeds ₹2,000 or the user's profile budget (when no request max_total overrides
    it) and this is the first confirmation, the order is NOT placed: this confirmation is consumed,
    a fresh reconfirmation id is issued, and status='needs_reconfirmation' is returned.
    """
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    conf = await session.scalar(
        select(OrderConfirmation).where(
            OrderConfirmation.id == confirmation_id,
            OrderConfirmation.user_id == profile.user_id,
        )
    )
    if conf is None:
        raise NotFoundError("Confirmation not found.", code="CONFIRMATION_NOT_FOUND")
    if conf.used_at is not None:
        raise ConflictError("This confirmation id has already been used.", code="CONFIRMATION_USED")
    if conf.expires_at <= now:
        raise GuardrailError("This confirmation id has expired. Please preview the order again.", code="CONFIRMATION_EXPIRED")

    cart, restaurant = await _load_non_empty_cart(session, profile)
    if restaurant.id != conf.restaurant_id:
        raise ConflictError("Your cart changed since the preview. Please preview the order again.", code="CART_CHANGED")

    subtotal, delivery_fee, total, dist_km, max_prep, t_min, fp = _validate_cart_guardrails(
        cart=cart,
        restaurant=restaurant,
        profile=profile,
        max_total=conf.max_total,
        settings=settings,
        now=now,
    )
    if fp != conf.fingerprint:
        raise ConflictError(
            "Your cart or delivery address changed since the preview. Please preview the order again.",
            code="CART_CHANGED",
        )

    reasons = compute_reconfirmation_reasons(
        total=total,
        high_value_threshold=settings.high_value_threshold,
        profile_budget=profile.budget,
        max_total=conf.max_total,
    )

    # Atomically mark this confirmation id as used so concurrent replays cannot pass.
    res = await session.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.id == conf.id,
            OrderConfirmation.user_id == profile.user_id,
            OrderConfirmation.used_at.is_(None),
            OrderConfirmation.expires_at > now,
        )
        .values(used_at=now)
    )
    if res.rowcount != 1:
        await session.rollback()
        raise ConflictError("Confirmation could not be redeemed (already used or expired).", code="CONFIRMATION_USED")

    # First place_order on a high-value or over-budget cart: do NOT place; issue a fresh
    # reconfirmation id bound to the exact same cart, user, and max_total.
    if reasons and not conf.is_reconfirmation:
        reconf_expires = now + timedelta(seconds=settings.confirmation_ttl_seconds)
        reconf = OrderConfirmation(
            id=_new_confirmation_id(),
            user_id=profile.user_id,
            restaurant_id=restaurant.id,
            fingerprint=fp,
            items=conf.items,
            subtotal=subtotal,
            delivery_fee=delivery_fee,
            total=total,
            eta_minutes=eta_minutes(max_prep, dist_km, settings.road_factor, settings.rider_speed_kmph),
            second_confirmation_reasons=reasons,
            is_reconfirmation=True,
            parent_confirmation_id=conf.id,
            max_total=conf.max_total,
            created_at=now,
            expires_at=reconf_expires,
        )
        session.add(reconf)
        await session.commit()
        return {
            "status": "needs_reconfirmation",
            "confirmation_id": reconf.id,
            "total": total,
            "reasons": reasons,
            "expires_at": reconf_expires.isoformat(),
            "message": _reconfirmation_message(total, reasons, profile.budget, settings.high_value_threshold),
        }

    # Place the order and clear the cart in the same transaction.
    schedule = build_schedule(
        prep_minutes=max_prep,
        travel_minutes=t_min,
        accept_after_seconds=settings.accept_after_seconds,
        time_scale=settings.sim_time_scale,
    )
    order = Order(
        id=_new_order_id(),
        user_id=profile.user_id,
        restaurant_id=restaurant.id,
        confirmation_id=conf.id,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=total,
        delivery_address=profile.address_line,
        delivery_lat=profile.lat,
        delivery_lng=profile.lng,
        distance_km=round(dist_km, 2),
        prep_minutes=max_prep,
        travel_minutes=t_min,
        placed_at=now,
        accept_after_s=schedule.accept_after_s,
        prep_s=schedule.prep_s,
        travel_s=schedule.travel_s,
    )
    for ci in cart.items:
        order.items.append(
            OrderItem(
                dish_id=ci.dish.id,
                name=ci.dish.name,
                unit_price=ci.dish.price,
                quantity=ci.quantity,
            )
        )
    session.add(order)

    cart.items.clear()
    cart.restaurant_id = None
    cart.version += 1

    await session.commit()
    await session.refresh(order)

    return {
        "status": "placed",
        "order": serialize_order(order, now=now),
    }


def serialize_order(order: Order, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    snap = compute_status(
        placed_at=order.placed_at,
        accept_after_s=order.accept_after_s,
        prep_s=order.prep_s,
        travel_s=order.travel_s,
        cancelled_at=order.cancelled_at,
        now=now,
    )
    return {
        "id": order.id,
        "restaurant": {
            "id": order.restaurant.id,
            "name": order.restaurant.name,
            "city": order.restaurant.city,
        },
        "status": snap.status,
        "cancellable": snap.cancellable,
        "items": [
            {
                "dish_id": oi.dish_id,
                "name": oi.name,
                "unit_price": oi.unit_price,
                "quantity": oi.quantity,
                "line_total": oi.unit_price * oi.quantity,
            }
            for oi in order.items
        ],
        "subtotal": order.subtotal,
        "delivery_fee": order.delivery_fee,
        "total": order.total,
        "delivery_address": order.delivery_address,
        "distance_km": float(order.distance_km),
        "prep_minutes": order.prep_minutes,
        "travel_minutes": order.travel_minutes,
        "eta_minutes": order.prep_minutes + order.travel_minutes,
        "remaining_eta_minutes": snap.remaining_eta_minutes,
        "placed_at": order.placed_at.isoformat(),
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
        "cancel_reason": order.cancel_reason,
        "timeline": snap.timeline,
    }


async def track_order(
    session: AsyncSession,
    *,
    profile: Profile,
    order_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .where(Order.id == order_id, Order.user_id == profile.user_id)
    )
    if order is None:
        raise NotFoundError(f"Order {order_id!r} not found.")
    return serialize_order(order, now=now)


async def list_orders(
    session: AsyncSession,
    *,
    profile: Profile,
    limit: int = 20,
    now: datetime | None = None,
) -> dict[str, Any]:
    rows = (
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.restaurant))
            .where(Order.user_id == profile.user_id)
            .order_by(Order.placed_at.desc())
            .limit(max(1, min(limit, 50)))
        )
    ).all()
    return {
        "count": len(rows),
        "orders": [serialize_order(o, now=now) for o in rows],
    }


async def cancel_order(
    session: AsyncSession,
    *,
    profile: Profile,
    order_id: str,
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .where(Order.id == order_id, Order.user_id == profile.user_id)
    )
    if order is None:
        raise NotFoundError(f"Order {order_id!r} not found.")

    snap = compute_status(
        placed_at=order.placed_at,
        accept_after_s=order.accept_after_s,
        prep_s=order.prep_s,
        travel_s=order.travel_s,
        cancelled_at=order.cancelled_at,
        now=now,
    )
    if order.cancelled_at is not None:
        raise ConflictError("Order is already cancelled.", code="ALREADY_CANCELLED")
    if not snap.cancellable:
        raise ConflictError(
            f"Cannot cancel order in status {snap.status}. Orders can only be cancelled before OUT_FOR_DELIVERY.",
            code="NOT_CANCELLABLE",
            details={"status": snap.status},
        )

    order.cancelled_at = now
    order.cancel_reason = reason.strip() or "Cancelled by user"
    await session.commit()
    await session.refresh(order)
    return serialize_order(order, now=now)
