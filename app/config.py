from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str
    secret_key: str
    jwt_algorithm: str = "HS256"
    token_minutes: int = 60
    base_url: str = "http://127.0.0.1:8000"
    # Comes from SHORT_BASE_URL in .env (put your laptop IP here to test QR on your phone)
    short_base_url: str = "https://snip.to"

    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "snip-qr"
    minio_secure: bool = False

    reports_dir: str = "storage/reports"
    report_ttl_days: int = 7
    reports_queue_name: str = "reports.build"
    reports_dlq_name: str = "reports.build.dlq"
    report_max_attempts: int = 3

    share_events_queue_name: str = "links.shared"
    share_events_dlq_name: str = "links.shared.dlq"
    share_event_max_attempts: int = 3

    smtp_host: str = "localhost"
    smtp_port: int = 1025
    mail_from: str = "Snip <no-reply@snip.to>"

    redis_url: str = "redis://localhost:6379/0"
    redirect_rate_limit: int = 300
    redirect_rate_window_seconds: int = 60
    link_cache_ttl_seconds: int = 3600

    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"
    clicks_queue_name: str = "clicks.write"
    click_writer_batch_size: int = 200
    click_writer_flush_seconds: float = 0.5

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://127.0.0.1:8000/auth/google/callback"

    model_config = SettingsConfigDict(env_file=".env")

settings = Settings()
