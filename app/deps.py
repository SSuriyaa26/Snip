from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from . import tokens
from .database import get_db
from .models import User
from .security import decode_session_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


def get_current_user(
    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
) -> User:
    parsed = decode_session_token(token)
    if parsed is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    user_id, jti = parsed
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    if user.status == "disabled":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your account is disabled")
    if user.status == "invite_revoked":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your invite has been revoked")
    if not tokens.is_session_active(db, user.id, jti):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return user


def get_active_user(user: User = Depends(get_current_user)) -> User:
    if user.status == "invited":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Set your own password first")
    if user.status == "pending":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verify your email first")
    return user


def require_admin_or_coordinator(user: User = Depends(get_active_user)) -> User:
    if user.role not in ("admin", "coordinator"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins and coordinators only")
    return user
