"""Shared QA/test tool helpers for redirects, Mailpit, RabbitMQ, and RLS SQL checks."""

from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from app.config import settings

MAILPIT_API_URL = os.getenv("MAILPIT_API_URL", "http://127.0.0.1:8025").rstrip("/")
RABBITMQ_MGMT_URL = os.getenv("RABBITMQ_MGMT_URL", "http://127.0.0.1:15672").rstrip("/")
TEST_API_BASE_URL = os.getenv("TEST_API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

_OTP_RE = re.compile(r"\b(\d{6})\b")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def make_redirect_client(
    base_url: str = TEST_API_BASE_URL,
    *,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
) -> httpx.Client:
    """Create an httpx client configured with follow_redirects=False to assert 302 responses directly."""
    return httpx.Client(
        base_url=base_url,
        follow_redirects=False,
        timeout=timeout,
        headers=headers,
    )


class MailpitClient:
    """Thin client for the Mailpit HTTP API (/api/v1/messages)."""

    def __init__(self, base_url: str = MAILPIT_API_URL, timeout: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def list_messages(self, limit: int = 50) -> list[dict]:
        resp = httpx.get(f"{self.base_url}/api/v1/messages", params={"limit": limit}, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json().get("messages", [])

    def get_message(self, message_id: str) -> dict:
        resp = httpx.get(f"{self.base_url}/api/v1/message/{message_id}", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def clear_messages(self) -> None:
        resp = httpx.delete(f"{self.base_url}/api/v1/messages", timeout=self.timeout)
        resp.raise_for_status()

    def wait_for_message(
        self,
        *,
        to: str,
        subject_contains: str | None = None,
        timeout_seconds: float = 10.0,
        poll_interval: float = 0.25,
    ) -> dict:
        target = to.lower()
        subj = subject_contains.lower() if subject_contains else None
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            for item in self.list_messages():
                recipients = [r.get("Address", "").lower() for r in item.get("To", [])]
                if target not in recipients:
                    continue
                if subj and subj not in item.get("Subject", "").lower():
                    continue
                return self.get_message(item["ID"])
            time.sleep(poll_interval)
        raise TimeoutError(f"Timed out waiting for Mailpit message to={to} subject_contains={subject_contains!r}")

    @staticmethod
    def extract_otp(message: dict) -> str:
        body = message.get("Text") or message.get("HTML") or ""
        match = _OTP_RE.search(body)
        if not match:
            raise ValueError(f"No 6-digit OTP found in message {message.get('ID')}")
        return match.group(1)

    @staticmethod
    def extract_link(message: dict, path_contains: str) -> str:
        body = message.get("Text") or message.get("HTML") or ""
        for url in _URL_RE.findall(body):
            if path_contains in url:
                return url
        raise ValueError(f"No URL containing {path_contains!r} found in message {message.get('ID')}")


class RabbitMQMgmtClient:
    """Thin client for the RabbitMQ Management API queue-depth checks."""

    def __init__(
        self,
        base_url: str = RABBITMQ_MGMT_URL,
        *,
        auth: tuple[str, str] | None = None,
        vhost: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(settings.rabbitmq_url)
        self.auth = auth or (parsed.username or "guest", parsed.password or "guest")
        raw_vhost = vhost if vhost is not None else (parsed.path.lstrip("/") or "/")
        self.vhost = quote(raw_vhost, safe="")
        self.timeout = timeout

    def queue_info(self, queue_name: str) -> dict:
        q = quote(queue_name, safe="")
        resp = httpx.get(
            f"{self.base_url}/api/queues/{self.vhost}/{q}",
            auth=self.auth,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def queue_depth(self, queue_name: str) -> int:
        return int(self.queue_info(queue_name).get("messages", 0))

    def all_queue_depths(self) -> dict[str, int]:
        resp = httpx.get(
            f"{self.base_url}/api/queues/{self.vhost}",
            auth=self.auth,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return {q["name"]: int(q.get("messages", 0)) for q in resp.json()}


@contextmanager
def rls_session(
    user_id: int,
    company_id: int,
    *,
    database_url: str | None = None,
):
    """Open a raw SQL transaction with SET LOCAL app.user_id and app.company_id.

    Pass a non-superuser, NOBYPASSRLS database_url (e.g. RLS_DATABASE_URL) when
    verifying that PostgreSQL RLS rejects cross-tenant reads/writes on its own.
    """
    target_url = database_url or os.getenv("RLS_DATABASE_URL") or settings.database_url
    eng = create_engine(target_url, pool_pre_ping=True)
    try:
        with eng.begin() as conn:  # type: Connection
            conn.execute(text("SELECT set_config('app.user_id', :uid, true)"), {"uid": str(user_id)})
            conn.execute(text("SELECT set_config('app.company_id', :cid, true)"), {"cid": str(company_id)})
            yield conn
    finally:
        eng.dispose()
