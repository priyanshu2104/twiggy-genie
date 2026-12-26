"""Typed Pydantic output schemas for all 8 Twiggy MCP tools."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class SampleDishOut(BaseModel):
    id: str
    name: str
    price: int
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    prep_minutes: int
    eta_minutes: int
    rating: float


class RestaurantSummaryOut(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    description: str
    rating: float
    price_band: int
    open_hours: str
    is_open_now: bool
    distance_km: float
    travel_minutes: int
    eta_minutes: int
    matching_dish_count: int
    sample_dishes: list[SampleDishOut]


class SearchRestaurantsOutput(BaseModel):
    city: str
    count: int
    total_matches: int
    restaurants: list[RestaurantSummaryOut]


class MenuRestaurantOut(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    description: str
    rating: float
    price_band: int
    open_hours: str
    is_open_now: bool
    distance_km: float
    travel_minutes: int


class MenuDishOut(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    eta_minutes: int
    rating: float
    allowed_for_user: bool
    blocked_reason: str | None


class GetMenuOutput(BaseModel):
    restaurant: MenuRestaurantOut
    dish_count: int
    dishes: list[MenuDishOut]


class CartRestaurantOut(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    is_open_now: bool
    distance_km: float


class CartItemOut(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int
    line_total: int
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    prep_minutes: int


class CartOutput(BaseModel):
    restaurant: CartRestaurantOut | None
    items: list[CartItemOut]
    item_count: int
    subtotal: int
    delivery_fee: int
    total: int
    eta_minutes: int | None
    version: int


class OrderRestaurantOut(BaseModel):
    id: str
    name: str
    city: str


class OrderLineItemOut(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int
    line_total: int


class PreviewOrderOutput(BaseModel):
    confirmation_id: str
    restaurant: OrderRestaurantOut
    items: list[OrderLineItemOut]
    subtotal: int
    delivery_fee: int
    total: int
    eta_minutes: int
    delivery_address: str
    max_total: int | None
    profile_budget: int | None
    requires_reconfirmation: bool
    reconfirmation_reasons: list[str]
    expires_at: str


class OrderTimelineStepOut(BaseModel):
    stage: str
    at: str | None


class OrderOutput(BaseModel):
    id: str
    restaurant: OrderRestaurantOut
    status: str
    cancellable: bool
    items: list[OrderLineItemOut]
    subtotal: int
    delivery_fee: int
    total: int
    delivery_address: str
    distance_km: float
    prep_minutes: int
    travel_minutes: int
    eta_minutes: int
    remaining_eta_minutes: int
    placed_at: str
    cancelled_at: str | None
    cancel_reason: str | None
    timeline: list[OrderTimelineStepOut]


class PlaceOrderOutput(BaseModel):
    status: Literal["placed", "needs_reconfirmation"]
    order: OrderOutput | None = None
    confirmation_id: str | None = None
    total: int | None = None
    reasons: list[str] | None = None
    expires_at: str | None = None
    message: str | None = None
