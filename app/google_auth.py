"""Shared PKCE, OAuthState, and token-exchange helpers for Google login flows."""

import base64
import hashlib
import secrets
from datetime import timedelta

import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .models import OAuthState
from .tokens import as_utc, utc_now


def create_pkce_state(db: Session, provider: str, *, include_nonce: bool = False) -> tuple[str, str, str]:
    """Create and persist an OAuthState row with PKCE; return (state, nonce, code_challenge)."""
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32) if include_nonce else ""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    db.add(
        OAuthState(
            provider=provider,
            state_hash=hashlib.sha256(state.encode()).hexdigest(),
            nonce=nonce,
            code_verifier=verifier,
            expires_at=utc_now() + timedelta(minutes=10),
        )
    )
    db.commit()
    return state, nonce, challenge


def consume_oauth_state(db: Session, provider: str, state: str) -> OAuthState:
    """Look up, validate expiry (tz-safe), and mark an OAuthState row as used."""
    now = utc_now()
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    row = (
        db.query(OAuthState)
        .filter(
            OAuthState.provider == provider,
            OAuthState.state_hash == state_hash,
            OAuthState.used_at.is_(None),
        )
        .first()
    )
    if row is None or as_utc(row.expires_at) < now:
        raise HTTPException(400, "Invalid or expired state")
    row.used_at = now
    db.commit()
    return row


def exchange_auth_code(token_url: str, code: str, code_verifier: str) -> dict:
    """Exchange a Google authorization code with PKCE for tokens."""
    resp = requests.post(
        token_url,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.google_redirect_uri,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "code_verifier": code_verifier,
        },
        timeout=10,
    )
    if resp.status_code != 200:
        raise HTTPException(400, "Google token exchange failed")
    return resp.json()
