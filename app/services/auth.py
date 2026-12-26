"""Authentication, opaque bearer tokens, eval-user provisioning, and profile management."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.domain.errors import AuthError, ConflictError, ValidationError
from app.domain.vocab import (
    CITY_CENTRES,
    VocabularyError,
    normalise_allergens,
    normalise_city,
    normalise_diet,
)
from app.models import AuthToken, Profile, User

_hasher = PasswordHasher()


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token(prefix: str = "twg") -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


@dataclass(frozen=True)
class AuthenticatedUser:
    user: User
    profile: Profile
    token_id: uuid.UUID
    raw_token: str = ""


async def _issue_token(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    kind: str,
    ttl_days: int,
    now: datetime,
) -> str:
    raw = generate_token("twg_eval" if kind == "eval" else "twg_live")
    row = AuthToken(
        user_id=user_id,
        token_hash=hash_token(raw),
        kind=kind,
        expires_at=now + timedelta(days=ttl_days),
    )
    session.add(row)
    return raw


def _normalise_profile_fields(
    *,
    city: str,
    diet: str,
    allergens: list[str],
    budget: int | None,
    lat: float | None = None,
    lng: float | None = None,
) -> tuple[str, str, list[str], int | None, float, float]:
    try:
        norm_city = normalise_city(city)
        norm_diet = normalise_diet(diet)
    except VocabularyError as exc:
        raise ValidationError(str(exc)) from exc

    norm_allergens = normalise_allergens(allergens)
    if budget is not None and budget <= 0:
        raise ValidationError("Budget must be a positive integer in rupees.")

    default_lat, default_lng = CITY_CENTRES[norm_city]
    final_lat = default_lat if lat is None else float(lat)
    final_lng = default_lng if lng is None else float(lng)
    if not (-90 <= final_lat <= 90 and -180 <= final_lng <= 180):
        raise ValidationError("Latitude/longitude out of range.")

    return norm_city, norm_diet, norm_allergens, budget, final_lat, final_lng


async def signup(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    name: str = "",
    city: str = "Bengaluru",
    address_line: str = "",
    diet: str = "veg",
    allergens: list[str] | None = None,
    budget: int | None = None,
    lat: float | None = None,
    lng: float | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> tuple[User, Profile, str]:
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    clean_email = email.strip().lower()
    if "@" not in clean_email or len(clean_email) < 5:
        raise ValidationError("Please provide a valid email address.")
    if len(password) < 8:
        raise ValidationError("Password must be at least 8 characters.")

    existing = await session.scalar(select(User).where(func.lower(User.email) == clean_email))
    if existing is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    norm_city, norm_diet, norm_allergens, norm_budget, final_lat, final_lng = _normalise_profile_fields(
        city=city,
        diet=diet,
        allergens=allergens or [],
        budget=budget,
        lat=lat,
        lng=lng,
    )

    user = User(
        email=clean_email,
        password_hash=_hasher.hash(password),
        name=name.strip(),
        is_eval=False,
    )
    session.add(user)
    await session.flush()

    profile = Profile(
        user_id=user.id,
        address_line=address_line.strip() or f"Central {norm_city}",
        city=norm_city,
        lat=final_lat,
        lng=final_lng,
        diet=norm_diet,
        allergens=norm_allergens,
        budget=norm_budget,
    )
    session.add(profile)
    raw_token = await _issue_token(
        session,
        user_id=user.id,
        kind="session",
        ttl_days=settings.session_token_ttl_days,
        now=now,
    )
    await session.commit()
    await session.refresh(user)
    await session.refresh(profile)
    return user, profile, raw_token


async def login(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> tuple[User, Profile, str]:
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    clean_email = email.strip().lower()
    user = await session.scalar(select(User).where(func.lower(User.email) == clean_email))
    if user is None or not user.password_hash:
        raise AuthError("Invalid email or password.")
    try:
        _hasher.verify(user.password_hash, password)
    except (VerifyMismatchError, InvalidHashError) as exc:
        raise AuthError("Invalid email or password.") from exc

    raw_token = await _issue_token(
        session,
        user_id=user.id,
        kind="session",
        ttl_days=settings.session_token_ttl_days,
        now=now,
    )
    await session.commit()
    return user, user.profile, raw_token


async def logout(session: AsyncSession, *, token_id: uuid.UUID, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    await session.execute(
        update(AuthToken).where(AuthToken.id == token_id, AuthToken.revoked_at.is_(None)).values(revoked_at=now)
    )
    await session.commit()


async def create_eval_user(
    session: AsyncSession,
    *,
    diet: str,
    city: str,
    allergens: list[str] | None = None,
    budget: int | None = None,
    address_line: str = "",
    lat: float | None = None,
    lng: float | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> tuple[User, Profile, str]:
    """Provision a fresh isolated user + bearer token for automated evals/hidden tests."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    norm_city, norm_diet, norm_allergens, norm_budget, final_lat, final_lng = _normalise_profile_fields(
        city=city,
        diet=diet,
        allergens=allergens or [],
        budget=budget,
        lat=lat,
        lng=lng,
    )

    uid = uuid.uuid4()
    user = User(
        id=uid,
        email=f"eval-{uid.hex}@eval.twiggy.local",
        password_hash=None,
        name="Eval User",
        is_eval=True,
    )
    session.add(user)
    await session.flush()

    profile = Profile(
        user_id=user.id,
        address_line=address_line.strip() or f"Central {norm_city}",
        city=norm_city,
        lat=final_lat,
        lng=final_lng,
        diet=norm_diet,
        allergens=norm_allergens,
        budget=norm_budget,
    )
    session.add(profile)
    raw_token = await _issue_token(
        session,
        user_id=user.id,
        kind="eval",
        ttl_days=settings.eval_token_ttl_days,
        now=now,
    )
    await session.commit()
    await session.refresh(user)
    await session.refresh(profile)
    return user, profile, raw_token


async def authenticate_token(
    session: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None = None,
) -> AuthenticatedUser:
    now = now or datetime.now(timezone.utc)
    if not raw_token:
        raise AuthError("Missing bearer token.")

    thash = hash_token(raw_token)
    token_row = await session.scalar(
        select(AuthToken).where(
            AuthToken.token_hash == thash,
            AuthToken.revoked_at.is_(None),
            AuthToken.expires_at > now,
        )
    )
    if token_row is None:
        raise AuthError("Invalid, revoked, or expired bearer token.")

    user = await session.get(User, token_row.user_id)
    if user is None or user.profile is None:
        raise AuthError("User account not found.")

    return AuthenticatedUser(user=user, profile=user.profile, token_id=token_row.id, raw_token=raw_token)


_UNSET = object()


async def update_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    address_line: str | object = _UNSET,
    city: str | object = _UNSET,
    lat: float | None | object = _UNSET,
    lng: float | None | object = _UNSET,
    diet: str | object = _UNSET,
    allergens: list[str] | object = _UNSET,
    budget: int | None | object = _UNSET,
) -> Profile:
    profile = await session.get(Profile, user_id)
    if profile is None:
        raise AuthError("Profile not found.")

    new_city = profile.city if city is _UNSET else str(city)
    new_diet = profile.diet if diet is _UNSET else str(diet)
    new_allergens = profile.allergens if allergens is _UNSET else list(allergens)  # type: ignore[arg-type]
    new_budget = profile.budget if budget is _UNSET else budget  # type: ignore[assignment]

    # If city changed and caller didn't explicitly supply new lat/lng, recenter on new city.
    city_changing = city is not _UNSET
    if lat is _UNSET:
        new_lat = None if city_changing else profile.lat
    else:
        new_lat = lat  # type: ignore[assignment]
    if lng is _UNSET:
        new_lng = None if city_changing else profile.lng
    else:
        new_lng = lng  # type: ignore[assignment]

    norm_city, norm_diet, norm_allergens, norm_budget, final_lat, final_lng = _normalise_profile_fields(
        city=new_city,
        diet=new_diet,
        allergens=new_allergens,
        budget=new_budget,
        lat=new_lat,
        lng=new_lng,
    )

    profile.city = norm_city
    profile.diet = norm_diet
    profile.allergens = norm_allergens
    profile.budget = norm_budget
    profile.lat = final_lat
    profile.lng = final_lng
    if address_line is not _UNSET:
        profile.address_line = str(address_line).strip()

    await session.commit()
    await session.refresh(profile)
    return profile
