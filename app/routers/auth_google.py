import hashlib

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import oauth2, oidc, tokens
from ..auth_helpers import ensure_can_sign_in, issue_session, user_by_email
from ..config import settings
from ..database import get_db
from ..models import OAuthState, Tenant, User, UserIdentity
from ..schemas import TokenOut
from ..security import tenant_domain_for_email

router = APIRouter()


def _finish_google_login(db: Session, sub: str, profile: dict, request: Request | None = None):
    email = profile["email"].lower()
    name = profile.get("name") or email.split("@")[0]
    is_html = bool(request and "text/html" in (request.headers.get("accept") or ""))
    try:
        identity = (
            db.query(UserIdentity)
            .filter(UserIdentity.provider == "google", UserIdentity.provider_sub == sub)
            .first()
        )
        user = db.get(User, identity.user_id) if identity else user_by_email(db, email)

        if user is None:
            domain = tenant_domain_for_email(email)
            if domain is None:
                raise HTTPException(400, "Personal email domains are not allowed")
            tenant = db.query(Tenant).filter(Tenant.domain == domain).first()
            if tenant is not None:
                raise HTTPException(403, "Ask your workspace admin to invite you")
            tenant = Tenant(name=name if "@" in domain else domain, domain=domain)
            db.add(tenant)
            db.commit()
            db.refresh(tenant)
            user = User(tenant_id=tenant.id, name=name, email=email, role="admin", status="active")
            db.add(user)
            db.commit()
            db.refresh(user)

        if user.status in ("disabled", "invite_revoked"):
            ensure_can_sign_in(user)
        if user.status == "pending":
            tokens.revoke_live(db, user, "signup_otp")
            user.status = "active"
        elif user.status == "invited":
            tokens.revoke_live(db, user, "invite_link")
            user.status = "active"
        if identity is None:
            db.add(UserIdentity(user_id=user.id, provider="google", provider_sub=sub))

        tok = issue_session(db, user)
    except HTTPException as exc:
        if is_html:
            return RedirectResponse(
                url=f"{settings.base_url.rstrip('/')}/signin?error={quote(str(exc.detail))}",
                status_code=302,
            )
        raise
    if is_html:
        return RedirectResponse(url=f"{settings.base_url.rstrip('/')}/signin#token={tok.access_token}", status_code=302)
    return tok


@router.get("/google/login")
def google_login(db: Session = Depends(get_db)):
    return RedirectResponse(oidc.start_login(db), status_code=302)


@router.get("/google/callback", response_model=TokenOut)
def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    if error or not code or not state:
        raise HTTPException(400, error or "Missing code or state")

    # Dispatch by stored OAuthState.provider so OIDC and OAuth2 can share /auth/google/callback
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    row = db.query(OAuthState).filter(OAuthState.state_hash == state_hash).first()
    if row and row.provider == "google_oauth2":
        data = oauth2.verify_callback(db, code, state)
        sub = data["id"]
    else:
        data = oidc.verify_callback(db, code, state)
        sub = data["sub"]

    return _finish_google_login(db, sub, data, request)


@router.get("/google-oauth2/login")
def google_oauth2_login(db: Session = Depends(get_db)):
    return RedirectResponse(oauth2.start_login(db), status_code=302)


@router.get("/google-oauth2/callback", response_model=TokenOut)
def google_oauth2_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    if error or not code or not state:
        raise HTTPException(400, error or "Missing code or state")
    profile = oauth2.verify_callback(db, code, state)
    return _finish_google_login(db, profile["id"], profile, request)
