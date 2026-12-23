from urllib.parse import urlencode

import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .google_auth import consume_oauth_state, create_pkce_state, exchange_auth_code

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
SCOPES = "https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile"


def start_login(db: Session) -> str:
    state, _, challenge = create_pkce_state(db, "google_oauth2", include_nonce=False)
    params = {
        "response_type": "code",
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def verify_callback(db: Session, code: str, state: str) -> dict:
    row = consume_oauth_state(db, "google_oauth2", state)
    tokens = exchange_auth_code(TOKEN_URL, code, row.code_verifier)

    user_resp = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        timeout=10,
    )
    if user_resp.status_code != 200:
        raise HTTPException(400, "Failed to fetch Google userinfo")

    profile = user_resp.json()
    if not profile.get("verified_email"):
        raise HTTPException(403, "Google email is not verified")

    return profile
