from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth_helpers import consume_password_link, get_link_target, issue_session
from ..database import get_db
from ..schemas import ResetLinkIn, TokenOut

router = APIRouter()


@router.get("/invite/accept")
def check_invite_link(token: str, db: Session = Depends(get_db)):
    _, user = get_link_target(db, "invite_link", token, "Invite link", require_status="invited")
    return {"valid": True, "email": user.email, "name": user.name}


@router.post("/invite/accept", response_model=TokenOut)
def accept_invite_link(data: ResetLinkIn, db: Session = Depends(get_db)):
    user = consume_password_link(db, "invite_link", data, "Invite link", require_status="invited")
    return issue_session(db, user)
