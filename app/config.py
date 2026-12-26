"""Runtime configuration, read from environment variables (and an optional .env file)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


def to_async_url(url: str) -> str:
    """Neon and most hosts hand out ``postgresql://`` URLs; SQLAlchemy needs the driver named."""
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    raise ValueError("DATABASE_URL must be a postgres URL")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://twiggy@localhost:5433/twiggy"

    # Commerce rules. These are business rules, so they live in code/config, never in a prompt.
    high_value_threshold: int = 2000          # rupees; above this a second confirmation is required
    confirmation_ttl_seconds: int = 600       # a preview's confirmation id expires after this
    max_quantity_per_item: int = 50
    max_delivery_km: float = 15.0
    road_factor: float = 1.3                  # straight-line km -> road km
    rider_speed_kmph: float = 20.0
    delivery_fee: int = 0                     # flat, rupees. 0 keeps "under ₹300" == item total.
    default_budget: int | None = None         # no default budget unless user sets one

    # Order-status simulator. 1.0 = real time; 10.0 = ten times faster (demo).
    sim_time_scale: float = 1.0
    accept_after_seconds: int = 60

    session_token_ttl_days: int = 7
    eval_token_ttl_days: int = 30

    @property
    def async_database_url(self) -> str:
        return to_async_url(self.database_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
