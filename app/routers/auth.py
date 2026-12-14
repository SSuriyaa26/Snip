from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth_helpers import to_out
from ..database import get_db
from ..deps import get_active_user
from ..models import Tenant, User
from ..schemas import MeOut
from . import auth_google, auth_invites, auth_login, auth_password, auth_signup

router = APIRouter(prefix="/auth", tags=["auth"])

router.include_router(auth_signup.router)
router.include_router(auth_login.router)
router.include_router(auth_password.router)
router.include_router(auth_invites.router)
router.include_router(auth_google.router)


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    tenant = db.get(Tenant, user.tenant_id)
    out = to_out(user)
    return MeOut(**out.model_dump(), tenant_name=tenant.name, tenant_domain=tenant.domain)
