from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from .auth_helpers import BLOCKED_SIGNIN_MESSAGES
from .database import get_db
from .models import User
from .security import decode_token_claims


def get_current_user(
    authorization: str | None = Header(default=None), db: Session = Depends(get_db)
) -> User:
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    claims = decode_token_claims(token) if scheme.lower() == "bearer" and token else None
    if claims is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    user_id, token_version = claims
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    if user.status in ("disabled", "invite_revoked"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, BLOCKED_SIGNIN_MESSAGES[user.status])
    if (user.token_version or 0) != token_version:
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
