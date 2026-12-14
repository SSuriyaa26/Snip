import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .models import OAuthState

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
SCOPES = "https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile"


def _redirect_uri() -> str:
    # Share the same registered callback URL as OIDC so Google Cloud Console only needs one redirect URI
    return settings.google_redirect_uri


def start_login(db: Session) -> str:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    db.add(OAuthState(
        provider="google_oauth2",
        state_hash=hashlib.sha256(state.encode()).hexdigest(),
        nonce="",
        code_verifier=verifier,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    ))
    db.commit()

    params = {
        "response_type": "code",
        "client_id": settings.google_client_id,
        "redirect_uri": _redirect_uri(),
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def verify_callback(db: Session, code: str, state: str) -> dict:
    now = datetime.now(timezone.utc)
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    row = db.query(OAuthState).filter(
        OAuthState.provider == "google_oauth2",
        OAuthState.state_hash == state_hash,
        OAuthState.used_at.is_(None),
    ).first()
    if row is None or row.expires_at < now:
        raise HTTPException(400, "Invalid or expired state")
    row.used_at = now
    db.commit()
    token_resp = requests.post(TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _redirect_uri(),
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "code_verifier": row.code_verifier,
    }, timeout=10)
    if token_resp.status_code != 200:
        raise HTTPException(400, "Google token exchange failed")

    access_token = token_resp.json()["access_token"]

    user_resp = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    if user_resp.status_code != 200:
        raise HTTPException(400, "Failed to fetch Google userinfo")

    profile = user_resp.json()
    if not profile.get("verified_email"):
        raise HTTPException(403, "Google email is not verified")

    return profile
