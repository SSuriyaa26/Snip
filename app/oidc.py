from functools import lru_cache
from urllib.parse import urlencode

import jwt
import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .google_auth import consume_oauth_state, create_pkce_state, exchange_auth_code

DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"
VALID_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}


@lru_cache(maxsize=1)
def oidc_config() -> tuple[dict, jwt.PyJWKClient]:
    discovery_response = requests.get(DISCOVERY_URL, timeout=10)
    discovery_response.raise_for_status()
    config = discovery_response.json()
    return config, jwt.PyJWKClient(config["jwks_uri"])


def start_login(db: Session) -> str:
    cfg, _ = oidc_config()
    state, nonce, challenge = create_pkce_state(db, "google", include_nonce=True)
    params = {
        "response_type": "code",
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{cfg['authorization_endpoint']}?{urlencode(params)}"


def verify_callback(db: Session, code: str, state: str) -> dict:
    cfg, jwks_client = oidc_config()
    row = consume_oauth_state(db, "google", state)
    tokens = exchange_auth_code(cfg["token_endpoint"], code, row.code_verifier)

    id_token = tokens["id_token"]
    key = jwks_client.get_signing_key_from_jwt(id_token).key
    try:
        claims = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=settings.google_client_id,
            options={"require": ["iss", "sub", "aud", "exp", "iat"]},
            leeway=60,
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(400, f"Invalid ID token: {exc}") from exc

    if claims["iss"] not in VALID_ISSUERS or claims.get("nonce") != row.nonce:
        raise HTTPException(400, "Invalid token claims")
    if not claims.get("email_verified"):
        raise HTTPException(403, "Google email is not verified")

    return claims
