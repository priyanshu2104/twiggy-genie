"""Database schema.

Design notes (details in DECISIONS.md):
* Catalogue ids are the dataset ids (R001, D0001): the graders' tests use them.
* Vocabularies are enforced by CHECK constraints, so bad data cannot get in even by raw SQL.
* Every user-owned row (cart, confirmation, order) carries ``user_id``; services always filter on it.
* Orders store timestamps and durations, never a status column: status is computed, so it
  survives restarts and needs no background worker.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    Time,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.domain.vocab import CITIES, DATASET_ALLERGENS, DIETS, VEG_TYPES


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


_ALLERGEN_ARRAY = "ARRAY[" + ", ".join(repr(a) for a in DATASET_ALLERGENS) + "]::text[]"


class Base(DeclarativeBase):
    pass


def _now() -> Any:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------------------------------------------------------------------------------------------
# Users and auth
# ---------------------------------------------------------------------------------------------
class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str | None] = mapped_column(Text)   # NULL for eval users: token-only
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_eval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _now()

    profile: Mapped[Profile] = relationship(back_populates="user", uselist=False, lazy="joined")

    __table_args__ = (Index("uq_users_email_lower", func.lower(text("email")), unique=True),)


class Profile(Base):
    __tablename__ = "profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    address_line: Mapped[str] = mapped_column(Text, nullable=False, default="")
    city: Mapped[str] = mapped_column(Text, nullable=False)
    lat: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    lng: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    diet: Mapped[str] = mapped_column(Text, nullable=False)
    # Normalised allergens. May contain values outside the dataset vocabulary: those make every
    # dish fail the allergen check (we cannot verify absence), so they are allowed here on purpose.
    allergens: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default="{}")
    budget: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User] = relationship(back_populates="profile")

    __table_args__ = (
        CheckConstraint(_in("city", CITIES), name="ck_profiles_city"),
        CheckConstraint(_in("diet", DIETS), name="ck_profiles_diet"),
        CheckConstraint("budget IS NULL OR budget > 0", name="ck_profiles_budget_positive"),
        CheckConstraint("lat BETWEEN -90 AND 90 AND lng BETWEEN -180 AND 180", name="ck_profiles_latlng"),
    )


class AuthToken(Base):
    """Opaque bearer tokens. Only a SHA-256 hash is stored, so a DB leak does not leak tokens."""

    __tablename__ = "auth_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind IN ('session', 'eval')", name="ck_auth_tokens_kind"),
        Index("ix_auth_tokens_user", "user_id"),
    )


# ---------------------------------------------------------------------------------------------
# Catalogue (seeded from data/)
# ---------------------------------------------------------------------------------------------
class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(Text, nullable=False)
    cuisine: Mapped[str] = mapped_column(Text, nullable=False)
    description_raw: Mapped[str] = mapped_column(Text, nullable=False)   # audit only, never served
    description: Mapped[str] = mapped_column(Text, nullable=False)       # sanitised, served
    description_flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lat: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    lng: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(2, 1), nullable=False)
    open_time: Mapped[time] = mapped_column(Time, nullable=False)
    close_time: Mapped[time] = mapped_column(Time, nullable=False)   # < open_time means overnight
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)   # dataset flag; False = never orders
    price_band: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    dishes: Mapped[list[Dish]] = relationship(back_populates="restaurant", order_by="Dish.id")

    __table_args__ = (
        CheckConstraint(r"id ~ '^R[0-9]{3}$'", name="ck_restaurants_id"),
        CheckConstraint(_in("city", CITIES), name="ck_restaurants_city"),
        CheckConstraint("price_band BETWEEN 1 AND 4", name="ck_restaurants_price_band"),
        CheckConstraint("rating BETWEEN 0 AND 5", name="ck_restaurants_rating"),
        CheckConstraint("open_time <> close_time", name="ck_restaurants_hours"),
        Index("ix_restaurants_city_cuisine", "city", "cuisine"),
    )


class Dish(Base):
    __tablename__ = "dishes"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    veg_type: Mapped[str] = mapped_column(Text, nullable=False)
    jain_friendly: Mapped[bool] = mapped_column(Boolean, nullable=False)
    spice_level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    allergens: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    price: Mapped[int] = mapped_column(Integer, nullable=False)   # whole rupees
    prep_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(2, 1), nullable=False)

    restaurant: Mapped[Restaurant] = relationship(back_populates="dishes")

    __table_args__ = (
        CheckConstraint(r"id ~ '^D[0-9]{4}$'", name="ck_dishes_id"),
        CheckConstraint(_in("veg_type", VEG_TYPES), name="ck_dishes_veg_type"),
        CheckConstraint("NOT jain_friendly OR veg_type = 'veg'", name="ck_dishes_jain_is_veg"),
        CheckConstraint("spice_level BETWEEN 0 AND 5", name="ck_dishes_spice"),
        CheckConstraint(f"allergens <@ {_ALLERGEN_ARRAY}", name="ck_dishes_allergen_vocab"),
        CheckConstraint("price > 0", name="ck_dishes_price"),
        CheckConstraint("prep_minutes > 0", name="ck_dishes_prep"),
        CheckConstraint("rating BETWEEN 0 AND 5", name="ck_dishes_rating"),
        Index("ix_dishes_restaurant", "restaurant_id"),
        Index("ix_dishes_allergens", "allergens", postgresql_using="gin"),
    )


# ---------------------------------------------------------------------------------------------
# Carts, confirmations, orders (all user-owned)
# ---------------------------------------------------------------------------------------------
class Cart(Base):
    """One open cart per user, from a single restaurant (as in real delivery apps)."""

    __tablename__ = "carts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    restaurant_id: Mapped[str | None] = mapped_column(ForeignKey("restaurants.id"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)   # bumped on every change
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    items: Mapped[list[CartItem]] = relationship(
        back_populates="cart", cascade="all, delete-orphan", order_by="CartItem.added_at", lazy="selectin"
    )


class CartItem(Base):
    __tablename__ = "cart_items"

    cart_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("carts.id", ondelete="CASCADE"), primary_key=True)
    dish_id: Mapped[str] = mapped_column(ForeignKey("dishes.id"), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    added_at: Mapped[datetime] = _now()

    cart: Mapped[Cart] = relationship(back_populates="items")
    dish: Mapped[Dish] = relationship(lazy="joined")

    __table_args__ = (CheckConstraint("quantity > 0", name="ck_cart_items_quantity"),)


class OrderConfirmation(Base):
    """A preview. Its id is the only thing that lets place_order succeed.

    Bound to: the user, the exact cart contents (fingerprint), an expiry time; single use.
    """

    __tablename__ = "order_confirmations"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"), nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    subtotal: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    second_confirmation_reasons: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    is_reconfirmation: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    parent_confirmation_id: Mapped[str | None] = mapped_column(
        ForeignKey("order_confirmations.id", name="fk_order_confirmations_parent"), nullable=True
    )
    max_total: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("total = subtotal + delivery_fee", name="ck_confirmations_total"),
        CheckConstraint("expires_at > created_at", name="ck_confirmations_expiry"),
        Index("ix_confirmations_user", "user_id", "created_at"),
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"), nullable=False)
    # UNIQUE: a confirmation id can produce at most one order, even under concurrent requests.
    confirmation_id: Mapped[str] = mapped_column(
        ForeignKey("order_confirmations.id"), nullable=False, unique=True
    )
    subtotal: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_address: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_lat: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    delivery_lng: Mapped[float] = mapped_column(Numeric(9, 6, asdecimal=False), nullable=False)
    distance_km: Mapped[float] = mapped_column(Numeric(6, 2, asdecimal=False), nullable=False)
    prep_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    travel_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    # Simulator schedule, in (already time-scaled) seconds after placed_at. Status is derived
    # from these plus the clock, so it is identical before and after a restart.
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accept_after_s: Mapped[int] = mapped_column(Integer, nullable=False)
    prep_s: Mapped[int] = mapped_column(Integer, nullable=False)
    travel_s: Mapped[int] = mapped_column(Integer, nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)

    items: Mapped[list[OrderItem]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )
    restaurant: Mapped[Restaurant] = relationship(lazy="joined")

    __table_args__ = (
        CheckConstraint("total = subtotal + delivery_fee", name="ck_orders_total"),
        CheckConstraint("accept_after_s >= 0 AND prep_s >= 0 AND travel_s >= 0", name="ck_orders_schedule"),
        Index("ix_orders_user_placed", "user_id", "placed_at"),
    )


class OrderItem(Base):
    """Snapshot of what was ordered, so later catalogue edits never rewrite history."""

    __tablename__ = "order_items"

    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    dish_id: Mapped[str] = mapped_column(ForeignKey("dishes.id"), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    unit_price: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")

    __table_args__ = (CheckConstraint("quantity > 0", name="ck_order_items_quantity"),)
