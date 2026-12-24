from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import secrets
import time

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, paginate
from ..deps import get_active_user, get_current_user
from ..link_helpers import get_link_and_workspace
from ..models import IdempotencyRecord, Report, User
from ..report_queue import publish_report_job
from ..report_storage import REPORT_MEDIA_TYPES, read_report
from ..report_worker import run_report_with_retries
from ..schemas import PageOut, ReportCreateIn, ReportOut
from ..tokens import as_utc, utc_now
from .workspaces import get_accessible_workspace

router = APIRouter(prefix="/reports", tags=["reports"])

_report_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="report-worker")
IDEMPOTENCY_TTL_HOURS = 24
REPORT_CREATE_SCOPE = "POST /reports"


def _report_request_hash(workspace_id: int | None, link_id: int | None, fmt: str) -> str:
    payload = json.dumps(
        {
            "workspace_id": workspace_id,
            "link_id": link_id,
            "format": fmt,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_idempotent_report(
    db: Session,
    user: User,
    key: str,
    req_hash: str,
    now: datetime,
    *,
    delete_expired: bool = False,
) -> ReportOut | None:
    rec = (
        db.query(IdempotencyRecord)
        .filter(
            IdempotencyRecord.user_id == user.id,
            IdempotencyRecord.scope == REPORT_CREATE_SCOPE,
            IdempotencyRecord.key == key,
        )
        .first()
    )
    if rec is None:
        return None
    if as_utc(rec.expires_at) > now:
        if rec.request_hash != req_hash:
            raise HTTPException(422, "Idempotency-Key was already used with a different payload")
        if rec.report_id is not None:
            existing = db.get(Report, rec.report_id)
            if existing is not None:
                return _to_report_out(existing)
    if delete_expired:
        db.delete(rec)
        db.flush()
    return None


def _can_access_report(user: User, report: Report) -> bool:
    if report.tenant_id != user.tenant_id:
        return False
    if user.role in ("admin", "coordinator"):
        return True
    return report.created_by == user.id


def _to_report_out(report: Report) -> ReportOut:
    download_url = (
        f"/reports/{report.id}/download?token={report.download_token}"
        if report.status == "ready"
        else None
    )
    return ReportOut(
        id=report.id,
        workspace_id=report.workspace_id,
        link_id=report.link_id,
        format=report.format,
        status=report.status,
        attempts=report.attempts,
        download_url=download_url,
        error=report.error,
        created_at=report.created_at,
        started_at=report.started_at,
        completed_at=report.completed_at,
        expires_at=report.expires_at,
    )


@router.post("", response_model=ReportOut, status_code=202)
def create_report(
    response: Response,
    data: ReportCreateIn | None = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    req = data or ReportCreateIn()
    if req.workspace_id is not None:
        get_accessible_workspace(db, user, req.workspace_id)
    if req.link_id is not None:
        link, _ = get_link_and_workspace(db, user, req.link_id)
        if req.workspace_id is not None and link.workspace_id != req.workspace_id:
            raise HTTPException(404, "Link not found in workspace")

    now = utc_now()
    clean_key = idempotency_key.strip()[:128] if idempotency_key and idempotency_key.strip() else None
    req_hash = _report_request_hash(req.workspace_id, req.link_id, req.format) if clean_key else None

    if clean_key and req_hash is not None:
        replay = _resolve_idempotent_report(db, user, clean_key, req_hash, now, delete_expired=True)
        if replay is not None:
            response.headers["Location"] = f"/reports/{replay.id}"
            return replay

    report = Report(
        tenant_id=user.tenant_id,
        created_by=user.id,
        workspace_id=req.workspace_id,
        link_id=req.link_id,
        format=req.format,
        status="queued",
        attempts=0,
        download_token=secrets.token_urlsafe(32),
    )
    db.add(report)
    db.flush()

    if clean_key and req_hash is not None:
        db.add(
            IdempotencyRecord(
                user_id=user.id,
                scope=REPORT_CREATE_SCOPE,
                key=clean_key,
                request_hash=req_hash,
                report_id=report.id,
                expires_at=now + timedelta(hours=IDEMPOTENCY_TTL_HOURS),
            )
        )
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            for _ in range(5):
                replay = _resolve_idempotent_report(db, user, clean_key, req_hash, now)
                if replay is not None:
                    response.headers["Location"] = f"/reports/{replay.id}"
                    return replay
                time.sleep(0.01)
            raise

    db.commit()
    db.refresh(report)

    out = _to_report_out(report)
    response.headers["Location"] = f"/reports/{report.id}"
    if not publish_report_job(report.id):
        _report_executor.submit(run_report_with_retries, report.id)
    return out


@router.get("", response_model=PageOut[ReportOut])
def list_reports(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(Report).filter(Report.tenant_id == user.tenant_id)
    if user.role not in ("admin", "coordinator"):
        query = query.filter(Report.created_by == user.id)
    rows, total, pages = paginate(query.order_by(Report.id.desc()), page, page_size)
    return PageOut(
        items=[_to_report_out(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.get("/{report_id}", response_model=ReportOut)
def get_report(
    report_id: int,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    report = db.get(Report, report_id)
    if report is None or not _can_access_report(user, report):
        raise HTTPException(404, "Report not found")
    return _to_report_out(report)


@router.get("/{report_id}/download")
def download_report(
    report_id: int,
    token: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    report = db.get(Report, report_id)
    if token is not None:
        if report is None or not hmac.compare_digest(report.download_token, token):
            raise HTTPException(403, "Invalid download token")
    else:
        user = get_active_user(get_current_user(authorization=authorization, db=db))
        if report is None or not _can_access_report(user, report):
            raise HTTPException(404, "Report not found")

    if report.status in ("queued", "running"):
        raise HTTPException(409, "Report is not ready yet")
    if report.status != "ready":
        raise HTTPException(410, "Report is unavailable")

    expires_at = (
        as_utc(report.expires_at)
        if report.expires_at is not None
        else (
            as_utc(report.completed_at) + timedelta(days=settings.report_ttl_days)
            if report.completed_at is not None
            else None
        )
    )
    if expires_at is not None and utc_now() >= expires_at:
        raise HTTPException(410, "Report download link has expired")

    if not report.storage_key:
        raise HTTPException(410, "Report file is no longer available")
    data = read_report(report.storage_key)
    if data is None:
        raise HTTPException(410, "Report file is no longer available")

    return Response(
        content=data,
        media_type=REPORT_MEDIA_TYPES.get(report.format, "application/octet-stream"),
        headers={
            "Content-Disposition": f'attachment; filename="snip-report-{report.id}.{report.format}"',
            "Cache-Control": "no-store",
        },
    )
