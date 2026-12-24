from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import tokens
from ..auth_helpers import (
    GENERIC_CODE_SENT,
    active_user,
    apply_new_password,
    check_passwords_match,
    consume_password_link,
    get_link_target,
    issue_session,
    send_otp,
    validate_password,
)
from ..database import get_db
from ..deps import get_current_user
from ..models import User
from ..schemas import ResetIn, ResetLinkIn, SetPasswordIn, TokenOut, EmailIn
from ..security import verify_password

router = APIRouter()


@router.post("/set-password", response_model=TokenOut)
def set_password(
    data: SetPasswordIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    check_passwords_match(data.new_password, data.confirm_password)
    if user.password_hash and verify_password(data.new_password, user.password_hash):
        raise HTTPException(400, "New password can't be the same as your current one")

    validate_password(data.new_password, user.name, user.email)
    apply_new_password(db, user, data.new_password)
    return issue_session(db, user)


@router.post("/forgot-password")
def forgot_password(data: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    user = active_user(db, data.email)
    if user and tokens.count_recent(db, user, "reset_otp", 60) < tokens.MAX_CODES_PER_HOUR:
        send_otp(db, background, user, "reset_otp", "Your Snip password reset code")
    return GENERIC_CODE_SENT


@router.post("/reset-password")
def reset_password(data: ResetIn, db: Session = Depends(get_db)):
    check_passwords_match(data.new_password, data.confirm_password)

    user = active_user(db, data.email)
    ok = bool(user and tokens.verify_otp(db, user, "reset_otp", data.code.strip()))
    if not ok:
        db.commit()
        raise HTTPException(400, "Code is incorrect or expired")

    # Check password rules only after OTP succeeds so callers cannot probe which emails exist.
    validate_password(data.new_password, user.name, user.email)
    apply_new_password(db, user, data.new_password)
    db.commit()
    return {"message": "Password updated. You can sign in now."}


@router.get("/reset-password/link")
def check_reset_link(token: str, db: Session = Depends(get_db)):
    _, user = get_link_target(db, "reset_link", token, "Reset link")
    return {"valid": True, "email": user.email}


@router.post("/reset-password/link")
def reset_password_with_link(data: ResetLinkIn, db: Session = Depends(get_db)):
    consume_password_link(db, "reset_link", data, "Reset link")
    db.commit()
    return {"message": "Password updated. You can sign in now."}
