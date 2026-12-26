"""Cart operations, always scoped to the authenticated user and guarded in server code."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.domain.errors import ConflictError, GuardrailError, NotFoundError, ValidationError
from app.domain.geo import eta_minutes, haversine_km, travel_minutes
from app.domain.guards import DishCheckInput, check_dish_allowed
from app.domain.hours import is_open_now
from app.models import Cart, CartItem, Dish, Profile, Restaurant


async def _get_or_create_cart(session: AsyncSession, user_id: uuid.UUID) -> Cart:
    cart = await session.scalar(
        select(Cart)
        .options(selectinload(Cart.items).selectinload(CartItem.dish))
        .where(Cart.user_id == user_id)
    )
    if cart is None:
        cart = Cart(user_id=user_id, restaurant_id=None, version=0)
        session.add(cart)
        await session.flush()
        # Reload with items relationship initialised
        cart = await session.scalar(
            select(Cart)
            .options(selectinload(Cart.items).selectinload(CartItem.dish))
            .where(Cart.user_id == user_id)
        )
        assert cart is not None
    return cart


async def _serialize_cart(
    session: AsyncSession,
    *,
    cart: Cart,
    profile: Profile,
    settings: Settings,
    now: datetime,
) -> dict[str, Any]:
    if not cart.items or cart.restaurant_id is None:
        return {
            "restaurant": None,
            "items": [],
            "item_count": 0,
            "subtotal": 0,
            "delivery_fee": 0,
            "total": 0,
            "eta_minutes": None,
            "version": cart.version,
        }

    restaurant = await session.get(Restaurant, cart.restaurant_id)
    assert restaurant is not None

    dist_km = haversine_km(profile.lat, profile.lng, restaurant.lat, restaurant.lng)
    t_min = travel_minutes(dist_km, settings.road_factor, settings.rider_speed_kmph)
    max_prep = max(ci.dish.prep_minutes for ci in cart.items)
    eta = eta_minutes(max_prep, dist_km, settings.road_factor, settings.rider_speed_kmph)
    subtotal = sum(ci.dish.price * ci.quantity for ci in cart.items)
    delivery_fee = settings.delivery_fee
    total = subtotal + delivery_fee

    return {
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "is_open_now": is_open_now(restaurant.is_open, restaurant.open_time, restaurant.close_time, now),
            "distance_km": round(dist_km, 2),
        },
        "items": [
            {
                "dish_id": ci.dish.id,
                "name": ci.dish.name,
                "unit_price": ci.dish.price,
                "quantity": ci.quantity,
                "line_total": ci.dish.price * ci.quantity,
                "veg_type": ci.dish.veg_type,
                "jain_friendly": ci.dish.jain_friendly,
                "spice_level": ci.dish.spice_level,
                "allergens": list(ci.dish.allergens),
                "prep_minutes": ci.dish.prep_minutes,
            }
            for ci in cart.items
        ],
        "item_count": sum(ci.quantity for ci in cart.items),
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "total": total,
        "eta_minutes": eta,
        "version": cart.version,
    }


async def view_cart(
    session: AsyncSession,
    *,
    profile: Profile,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    cart = await _get_or_create_cart(session, profile.user_id)
    return await _serialize_cart(session, cart=cart, profile=profile, settings=settings, now=now)


async def add_to_cart(
    session: AsyncSession,
    *,
    profile: Profile,
    dish_id: str,
    quantity: int = 1,
    replace_cart: bool = False,
    remove_dish_id: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Add a dish to the user's cart after enforcing diet, allergen, and open-restaurant checks."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    if quantity < 1 or quantity > settings.max_quantity_per_item:
        raise ValidationError(f"Quantity must be between 1 and {settings.max_quantity_per_item}.")

    dish = await session.get(Dish, dish_id)
    if dish is None:
        raise NotFoundError(f"Dish {dish_id!r} not found.")

    restaurant = await session.get(Restaurant, dish.restaurant_id)
    assert restaurant is not None

    # 1. Closed-restaurant check (IST + dataset is_open).
    if not is_open_now(restaurant.is_open, restaurant.open_time, restaurant.close_time, now):
        raise GuardrailError(
            f"{restaurant.name} ({restaurant.id}) is currently closed and cannot take orders.",
            code="RESTAURANT_CLOSED",
            details={"restaurant_id": restaurant.id},
        )

    # 2. Diet & allergen guardrails (unknown means reject).
    check_dish_allowed(
        profile.diet,
        profile.allergens,
        DishCheckInput(
            id=dish.id,
            name=dish.name,
            veg_type=dish.veg_type,
            jain_friendly=dish.jain_friendly,
            allergens=dish.allergens,
        ),
    )

    cart = await _get_or_create_cart(session, profile.user_id)

    # 3. Single-restaurant cart enforcement, optional whole-cart replace, or single-item swap.
    if replace_cart and cart.items:
        cart.items.clear()
        await session.flush()
    else:
        if remove_dish_id:
            to_remove = next((ci for ci in cart.items if ci.dish_id == remove_dish_id), None)
            if to_remove is not None:
                cart.items.remove(to_remove)
                await session.flush()
                if not cart.items:
                    cart.restaurant_id = None
        if cart.restaurant_id is not None and cart.restaurant_id != restaurant.id and cart.items:
            raise ConflictError(
                f"Your cart already has items from restaurant {cart.restaurant_id}. "
                "Clear your cart or pass replace_cart=true to switch restaurants.",
                code="DIFFERENT_RESTAURANT",
                details={"current_restaurant_id": cart.restaurant_id, "new_restaurant_id": restaurant.id},
            )

    cart.restaurant_id = restaurant.id
    existing = next((ci for ci in cart.items if ci.dish_id == dish.id), None)
    if existing is not None:
        new_qty = existing.quantity + quantity
        if new_qty > settings.max_quantity_per_item:
            raise ValidationError(f"Quantity for a single dish cannot exceed {settings.max_quantity_per_item}.")
        existing.quantity = new_qty
    else:
        ci = CartItem(cart_id=cart.id, dish_id=dish.id, quantity=quantity)
        ci.dish = dish
        cart.items.append(ci)

    cart.version += 1
    await session.commit()
    return await _serialize_cart(session, cart=cart, profile=profile, settings=settings, now=now)


async def update_cart_item(
    session: AsyncSession,
    *,
    profile: Profile,
    dish_id: str,
    quantity: int,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Set exact quantity for a dish already in the cart (0 removes it)."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    if quantity < 0 or quantity > settings.max_quantity_per_item:
        raise ValidationError(f"Quantity must be between 0 and {settings.max_quantity_per_item}.")

    cart = await _get_or_create_cart(session, profile.user_id)
    existing = next((ci for ci in cart.items if ci.dish_id == dish_id), None)
    if existing is None:
        raise NotFoundError(f"Dish {dish_id!r} is not in your cart.")

    if quantity == 0:
        cart.items.remove(existing)
        if not cart.items:
            cart.restaurant_id = None
    else:
        existing.quantity = quantity

    cart.version += 1
    await session.commit()
    return await _serialize_cart(session, cart=cart, profile=profile, settings=settings, now=now)


async def clear_cart(
    session: AsyncSession,
    *,
    profile: Profile,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    cart = await _get_or_create_cart(session, profile.user_id)
    cart.items.clear()
    cart.restaurant_id = None
    cart.version += 1
    await session.commit()
    return await _serialize_cart(session, cart=cart, profile=profile, settings=settings, now=now)
