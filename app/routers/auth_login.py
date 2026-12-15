from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from .. import tokens
from ..auth_helpers import (
    GENERIC_CODE_SENT,
    active_user,
    ensure_can_sign_in,
    get_link_target,
    issue_session,
    send_otp,
    user_by_email,
    verify_otp_or_raise,
)
from ..config import settings
from ..database import get_db
from ..email import send_magic_link_email
from ..schemas import CodeIn, EmailIn, MagicLinkVerifyIn, TokenOut
from ..security import verify_password

router = APIRouter()


@router.post("/login", response_model=TokenOut)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = user_by_email(db, form.username)
    if user is None or not user.password_hash or not verify_password(form.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Email or password is incorrect")

    ensure_can_sign_in(user)
    return issue_session(db, user)


@router.post("/login/code/request")
def request_login_code(data: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    user = user_by_email(db, data.email)
    if (
        user
        and user.status in ("active", "invited")
        and tokens.count_recent(db, user, "email_otp", 60) < tokens.MAX_CODES_PER_HOUR
    ):
        send_otp(db, background, user, "email_otp", "Your Snip sign-in code")
    return GENERIC_CODE_SENT


@router.post("/login/code/verify", response_model=TokenOut)
def verify_login_code(data: CodeIn, db: Session = Depends(get_db)):
    user = user_by_email(db, data.email)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Code is incorrect or expired")
    ensure_can_sign_in(user)

    verify_otp_or_raise(db, user, "email_otp", data.code, error_status=status.HTTP_401_UNAUTHORIZED)
    return issue_session(db, user)


def _verify_magic_link(db: Session, token: str) -> TokenOut:
    row, user = get_link_target(db, "magic_link", token, "Sign-in link", invalid_status=401)
    tokens.consume_link(row)
    return issue_session(db, user)


@router.post("/magic-link/request")
def request_magic_link(data: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    user = active_user(db, data.email, require_password=False)
    if user and tokens.count_recent(db, user, "magic_link", 60) < tokens.MAX_CODES_PER_HOUR:
        raw = tokens.create_link(db, user, "magic_link")
        db.commit()
        url = f"{settings.base_url.rstrip('/')}/auth/magic-link/verify?token={raw}"
        background.add_task(send_magic_link_email, user.email, url)
    return {"message": "If that account exists, a sign-in link has been sent."}


@router.post("/magic-link/verify", response_model=TokenOut)
def verify_magic_link_post(data: MagicLinkVerifyIn, db: Session = Depends(get_db)):
    return _verify_magic_link(db, data.token)


@router.get("/magic-link/verify", response_model=TokenOut)
def verify_magic_link_get(token: str, db: Session = Depends(get_db)):
    return _verify_magic_link(db, token)


@router.post("/signout")
def signout():
    return {"message": "Signed out."}
