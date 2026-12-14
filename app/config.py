from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str
    secret_key: str
    jwt_algorithm: str = "HS256"
    token_minutes: int = 60
    base_url: str = "http://127.0.0.1:8000"

    smtp_host: str = "localhost"
    smtp_port: int = 1025
    mail_from: str = "Snip <no-reply@snip.to>"

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://127.0.0.1:8000/auth/google/callback"

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent.parent / ".env",
    )


settings = Settings()
