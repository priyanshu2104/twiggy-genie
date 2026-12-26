"""REST routes for auth, eval token provisioning, profile, catalogue, cart, and orders.

Every route is a thin adapter over app.services.*.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SESSION_COOKIE_NAME, get_current_user, get_now
from app.config import get_settings
from app.api.schemas import (
    AddToCartRequest,
    CancelOrderRequest,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    PlaceOrderRequest,
    PreviewOrderRequest,
    ProfileUpdateRequest,
    SignupRequest,
    UpdateCartItemRequest,
)
from app.db import get_session
from app.models import Profile, User
from app.services import auth as auth_svc
from app.services import cart as cart_svc
from app.services import catalogue as cat_svc
from app.services import orders as order_svc
from app.services.auth import _UNSET, AuthenticatedUser

router = APIRouter(prefix="/api")


def _serialize_user_profile(user: User, profile: Profile) -> dict[str, Any]:
    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "is_eval": user.is_eval,
        },
        "profile": {
            "address_line": profile.address_line,
            "city": profile.city,
            "lat": float(profile.lat),
            "lng": float(profile.lng),
            "diet": profile.diet,
            "allergens": list(profile.allergens),
            "budget": profile.budget,
        },
    }


# ---------------------------------------------------------------------------------------------
# Auth & eval token
# ---------------------------------------------------------------------------------------------
def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    cfg = get_settings()
    secure = cfg.cookie_secure or request.url.scheme == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
        max_age=cfg.session_token_ttl_days * 86400,
    )


@router.post("/auth/signup", status_code=201)
async def signup_route(
    body: SignupRequest,
    request: Request,
    response: Response,
    x_twiggy_client: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    user, profile, token = await auth_svc.signup(
        session,
        email=body.email,
        password=body.password,
        name=body.name,
        city=body.city,
        address_line=body.address_line,
        diet=body.diet,
        allergens=body.allergens,
        budget=body.budget,
        lat=body.lat,
        lng=body.lng,
        now=now,
    )
    _set_session_cookie(response, request, token)
    payload = _serialize_user_profile(user, profile)
    if x_twiggy_client != "browser":
        payload["token"] = token
    return payload


@router.post("/auth/login")
async def login_route(
    body: LoginRequest,
    request: Request,
    response: Response,
    x_twiggy_client: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    user, profile, token = await auth_svc.login(
        session,
        email=body.email,
        password=body.password,
        now=now,
    )
    _set_session_cookie(response, request, token)
    payload = _serialize_user_profile(user, profile)
    if x_twiggy_client != "browser":
        payload["token"] = token
    return payload


@router.post("/auth/logout")
async def logout_route(
    response: Response,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, str]:
    await auth_svc.logout(session, token_id=current.token_id, now=now)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"status": "logged_out"}


@router.post("/eval/token", response_model=EvalTokenResponse)
async def eval_token_route(
    body: EvalTokenRequest,
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> EvalTokenResponse:
    _, _, token = await auth_svc.create_eval_user(
        session,
        diet=body.diet,
        allergens=body.allergens,
        city=body.city,
        budget=body.budget,
        address_line=body.address_line,
        lat=body.lat,
        lng=body.lng,
        now=now,
    )
    return EvalTokenResponse(token=token)


# ---------------------------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------------------------
@router.get("/profile")
async def get_profile_route(
    current: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _serialize_user_profile(current.user, current.profile)


@router.patch("/profile")
async def update_profile_route(
    body: ProfileUpdateRequest,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    sent = body.model_fields_set
    profile = await auth_svc.update_profile(
        session,
        user_id=current.user.id,
        address_line=body.address_line if "address_line" in sent else _UNSET,
        city=body.city if "city" in sent else _UNSET,
        lat=body.lat if "lat" in sent else _UNSET,
        lng=body.lng if "lng" in sent else _UNSET,
        diet=body.diet if "diet" in sent else _UNSET,
        allergens=body.allergens if "allergens" in sent else _UNSET,
        budget=body.budget if "budget" in sent else _UNSET,
    )
    return _serialize_user_profile(current.user, profile)


# ---------------------------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------------------------
@router.get("/restaurants")
async def search_restaurants_route(
    city: str | None = None,
    cuisine: str | None = None,
    query: str | None = None,
    veg: str | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    open_only: bool = True,
    safe_only: bool = True,
    limit: int = Query(default=20, ge=1, le=50),
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cat_svc.search_restaurants(
        session,
        profile=current.profile,
        city=city,
        cuisine=cuisine,
        query=query,
        veg=veg,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice=min_spice,
        max_spice=max_spice,
        open_only=open_only,
        safe_only=safe_only,
        limit=limit,
        now=now,
    )


@router.get("/restaurants/{restaurant_id}/menu")
async def get_menu_route(
    restaurant_id: str,
    veg: str | None = None,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    query: str | None = None,
    safe_only: bool = False,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cat_svc.get_menu(
        session,
        profile=current.profile,
        restaurant_id=restaurant_id,
        veg=veg,
        max_price=max_price,
        min_spice=min_spice,
        max_spice=max_spice,
        query=query,
        safe_only=safe_only,
        now=now,
    )


# ---------------------------------------------------------------------------------------------
# Cart
# ---------------------------------------------------------------------------------------------
@router.get("/cart")
async def view_cart_route(
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cart_svc.view_cart(session, profile=current.profile, now=now)


@router.post("/cart/items")
async def add_to_cart_route(
    body: AddToCartRequest,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cart_svc.add_to_cart(
        session,
        profile=current.profile,
        dish_id=body.dish_id,
        quantity=body.quantity,
        replace_cart=body.replace_cart,
        remove_dish_id=body.remove_dish_id,
        now=now,
    )


@router.patch("/cart/items/{dish_id}")
async def update_cart_item_route(
    dish_id: str,
    body: UpdateCartItemRequest,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cart_svc.update_cart_item(
        session,
        profile=current.profile,
        dish_id=dish_id,
        quantity=body.quantity,
        now=now,
    )


@router.delete("/cart")
async def clear_cart_route(
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await cart_svc.clear_cart(session, profile=current.profile, now=now)


# ---------------------------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------------------------
@router.post("/orders/preview")
async def preview_order_route(
    body: PreviewOrderRequest | None = None,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await order_svc.preview_order(
        session,
        profile=current.profile,
        max_total=body.max_total if body else None,
        now=now,
    )


@router.post("/orders")
async def place_order_route(
    body: PlaceOrderRequest,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await order_svc.place_order(
        session,
        profile=current.profile,
        confirmation_id=body.confirmation_id,
        now=now,
    )


@router.get("/orders")
async def list_orders_route(
    limit: int = Query(default=20, ge=1, le=50),
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await order_svc.list_orders(session, profile=current.profile, limit=limit, now=now)


@router.get("/orders/{order_id}")
async def track_order_route(
    order_id: str,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await order_svc.track_order(session, profile=current.profile, order_id=order_id, now=now)


@router.post("/orders/{order_id}/cancel")
async def cancel_order_route(
    order_id: str,
    body: CancelOrderRequest | None = None,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return await order_svc.cancel_order(
        session,
        profile=current.profile,
        order_id=order_id,
        reason=body.reason if body else "",
        now=now,
    )
