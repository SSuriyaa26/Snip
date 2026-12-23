from datetime import datetime
import smtplib
from email.message import EmailMessage

from .config import settings


def send_email_with_response(
    to: str,
    subject: str,
    body: str,
    *,
    timeout: float | None = None,
) -> str:
    """Send an email over SMTP and return a concise SMTP status summary."""
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    smtp_timeout = settings.email_smtp_timeout_seconds if timeout is None else timeout
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=smtp_timeout) as server:
        refused = server.send_message(msg)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
        code, resp = server.noop()
        text = resp.decode(errors="replace") if isinstance(resp, bytes) else str(resp)
        return f"{code} {text}".strip()[:500] if code else "250 OK"


def send_email(to: str, subject: str, body: str) -> None:
    send_email_with_response(to, subject, body)


def build_otp_email(code: str, purpose: str) -> tuple[str, str]:
    return (
        f"{code} is your Snip code",
        (
            f"{purpose}\n\n"
            f"Your code: {code}\n\n"
            "It expires in 10 minutes and works once.\n"
            "Never share this code. Snip staff will never ask you for it."
        ),
    )


def build_temp_password_email(
    name: str,
    inviter: str,
    workspace: str,
    temp_password: str,
    invite_url: str | None = None,
) -> tuple[str, str]:
    invite_section = (
        f"\nOr use this single-use invite link to set your password:\n{invite_url}\n"
        if invite_url
        else ""
    )
    return (
        f"{inviter} added you to {workspace} on Snip",
        (
            f"Hi {name},\n\n"
            f"{inviter} added you to {workspace} on Snip.\n\n"
            f"Temporary password: {temp_password}\n"
            f"{invite_section}\n"
            "Sign in with your email and this password. "
            "You will be asked to choose your own password.\n"
        ),
    )


def build_user_link_email(name: str, subject: str, intro: str, url: str, footer: str) -> tuple[str, str]:
    return subject, f"Hi {name},\n\n{intro}\n\n{url}\n\n{footer}"


def build_invite_link_email(name: str, inviter: str, workspace: str, url: str) -> tuple[str, str]:
    return build_user_link_email(
        name,
        subject=f"Your {workspace} invite link on Snip",
        intro=f"{inviter} invited you to join {workspace} on Snip.\n\nAccept your invite and set your password using this single-use link:",
        url=url,
        footer="This link works once. If you didn't expect this, ignore this email.",
    )


def build_magic_link_email(url: str) -> tuple[str, str]:
    return (
        "Your Snip sign-in link",
        (
            "Click this link to sign in to Snip:\n\n"
            f"{url}\n\n"
            "It expires in 15 minutes and works once.\n"
            "Never share this link."
        ),
    )


def build_reset_link_email(name: str, admin_name: str, workspace: str, url: str) -> tuple[str, str]:
    return build_user_link_email(
        name,
        subject=f"Reset your {workspace} password on Snip",
        intro=f"{admin_name} sent you a link to reset your {workspace} password on Snip:",
        url=url,
        footer="It expires in 30 minutes and works once.\nIf you didn't expect this, contact your workspace admin.",
    )


def build_link_shared_email(
    name: str,
    sharer_name: str,
    link_code: str,
    link_title: str | None,
    link_url: str,
    expires_at: datetime | None = None,
) -> tuple[str, str]:
    label = f"{link_title} (/{link_code})" if link_title else f"/{link_code}"
    expiry_note = (
        f"Access ends on {expires_at.date().isoformat()}."
        if expires_at is not None
        else "Access has no expiration date."
    )
    return (
        f"{sharer_name} shared {label} with you on Snip",
        (
            f"Hi {name},\n\n"
            f"{sharer_name} shared the link {label} with you on Snip.\n\n"
            f"View link: {link_url}\n\n"
            f"{expiry_note}\n"
        ),
    )


def send_link_shared_email(
    to: str,
    name: str,
    sharer_name: str,
    link_code: str,
    link_title: str | None,
    link_url: str,
    expires_at: datetime | None = None,
) -> None:
    subject, body = build_link_shared_email(
        name=name,
        sharer_name=sharer_name,
        link_code=link_code,
        link_title=link_title,
        link_url=link_url,
        expires_at=expires_at,
    )
    send_email(to, subject=subject, body=body)