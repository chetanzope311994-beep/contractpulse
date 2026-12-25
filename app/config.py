import logging
import secrets

from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("contractpulse")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PULSE_", env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./contractpulse.db"
    # Left empty, a random key is made at startup and logins end on restart.
    secret_key: str = ""
    # Turn on when served over HTTPS.
    cookie_secure: bool = False
    session_hours: int = 24 * 7

    scheduler_enabled: bool = True
    max_concurrent_checks: int = 10
    max_monitors_per_user: int = 25
    checks_kept_per_monitor: int = 500

    fetch_timeout_seconds: float = 10
    max_response_bytes: int = 1_000_000


settings = Settings()
if not settings.secret_key:
    settings.secret_key = secrets.token_hex(32)
    log.warning("PULSE_SECRET_KEY is not set: using a temporary key, so logins end when the server restarts")
