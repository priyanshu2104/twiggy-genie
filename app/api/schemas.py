"""Pydantic request and response schemas for the REST API."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class SignupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str
    name: str = ""
    city: str = "Bengaluru"
    address_line: str = ""
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    budget: int | None = None
    lat: float | None = None
    lng: float | None = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str


class EvalTokenRequest(BaseModel):
    """Exact contract for automated tests: POST /api/eval/token."""
    model_config = ConfigDict(extra="ignore")

    diet: str
    allergens: list[str] = Field(default_factory=list)
    city: str
    budget: int | None = None
    address_line: str = ""
    lat: float | None = None
    lng: float | None = None


class EvalTokenResponse(BaseModel):
    token: str


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address_line: str | None = None
    city: str | None = None
    lat: float | None = None
    lng: float | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    budget: int | None = None


class AddToCartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dish_id: str
    quantity: int = 1
    replace_cart: bool = False
    remove_dish_id: str | None = None


class UpdateCartItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: int


class PreviewOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_total: int | None = None


class PlaceOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: str


class CancelOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = ""
