from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import tokens
from ..auth_helpers import (
    ensure_can_sign_in,
    issue_session,
    send_otp,
    user_by_email,
    validate_password,
    verify_otp_or_raise,
)
from ..database import get_db
from ..models import Tenant, User
from ..schemas import CodeIn, EmailIn, SignupIn, SignupOut, TokenOut
from ..security import hash_password, tenant_domain_for_email

router = APIRouter()


@router.post("/signup", response_model=SignupOut, status_code=201)
def signup(data: SignupIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    if not data.accept_terms:
        raise HTTPException(400, "You must accept the Terms of Service")

    email = data.email.lower()
    tenant_domain = tenant_domain_for_email(email)
    if tenant_domain is None:
        raise HTTPException(400, "Personal email domains are not allowed")

    if user_by_email(db, email):
        raise HTTPException(409, "This email is already registered")
    if db.query(Tenant).filter(Tenant.domain == tenant_domain).first():
        raise HTTPException(409, "A company already exists for this domain. Ask your admin to invite you.")

    validate_password(data.password, data.name, email)

    tenant = Tenant(name=data.company_name, domain=tenant_domain)
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    admin = User(
        tenant_id=tenant.id,
        name=data.name,
        email=email,
        role="admin",
        status="pending",
        password_hash=hash_password(data.password),
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    send_otp(db, background, admin, "signup_otp", "Verify your Snip admin account")
    return SignupOut(email=admin.email)


@router.post("/signup/verify", response_model=TokenOut)
def verify_signup(data: CodeIn, db: Session = Depends(get_db)):
    user = user_by_email(db, data.email)
    if user is None:
        raise HTTPException(400, "Code is incorrect or expired")
    if user.status == "disabled":
        ensure_can_sign_in(user)
    if user.status == "active":
        raise HTTPException(400, "Account is already active")
    if user.status != "pending":
        raise HTTPException(400, "Code is incorrect or expired")

    verify_otp_or_raise(db, user, "signup_otp", data.code, error_status=400)
    user.status = "active"
    return issue_session(db, user)


@router.post("/signup/resend")
def resend_signup_code(data: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    user = user_by_email(db, data.email)
    if user and user.status == "pending":
        if tokens.count_recent(db, user, "signup_otp", 60) >= tokens.MAX_CODES_PER_HOUR:
            raise HTTPException(429, "Too many codes requested. Try again later.")
        send_otp(db, background, user, "signup_otp", "Verify your Snip admin account")
    return {"message": "If your account is awaiting verification, a new code has been sent."}
