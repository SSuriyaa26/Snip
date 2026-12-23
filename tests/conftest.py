"""Shared pytest configuration, DB cleanup, and live-service availability helpers."""

import os
from pathlib import Path
import time

import pika
from pika.exceptions import AMQPError
import pytest
from redis.exceptions import RedisError

TEST_SUITE_DB = Path("test_suite.sqlite3")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_SUITE_DB}")

from app.config import settings
from app.database import engine


def require_redis(redis_client) -> None:
    """Skip live Redis tests gracefully when Redis is not running locally."""
    try:
        redis_client.ping()
    except (RedisError, OSError) as exc:
        pytest.skip(f"Redis unavailable ({settings.redis_url}): {exc}")


def require_rabbitmq() -> None:
    """Skip live RabbitMQ tests gracefully when RabbitMQ is not running locally."""
    try:
        conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url), timeout=1)
        conn.close()
    except (AMQPError, OSError, TimeoutError) as exc:
        pytest.skip(f"RabbitMQ unavailable ({settings.rabbitmq_url}): {exc}")


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_sqlite_files():
    """Dispose SQLAlchemy engine and remove temporary SQLite test DB files after the session."""
    yield
    engine.dispose()
    db_path = Path(engine.url.database) if engine.url.database else TEST_SUITE_DB
    for candidate in {db_path, TEST_SUITE_DB}:
        for _ in range(10):
            if not candidate.exists():
                break
            try:
                candidate.unlink()
                break
            except PermissionError:
                time.sleep(0.05)
