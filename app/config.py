import os
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str = "sqlite:///./tomato.db"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "local-dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 1440
    webhook_secret: str = "whsec_aiopen_r2_test"
    admin_id: str = ""
    admin_password: str = ""
    enable_eval_actors: bool = False
    dispatch_radius_km: float = 5.0
    offer_timeout_seconds: int = 30
    location_ttl_seconds: int = 60
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

settings = Settings()
