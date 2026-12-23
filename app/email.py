from datetime import datetime
import smtplib
from email.message import EmailMessage

from .config import settings


def send_email(to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as server:
        server.send_message(msg)


def send_otp_email(to: str, code: str, purpose: str) -> None:
    send_email(
        to,
        subject=f"{code} is your Snip code",
        body=(
            f"{purpose}\n\n"
            f"Your code: {code}\n\n"
            "It expires in 10 minutes and works once.\n"
            "Never share this code. Snip staff will never ask you for it."
        ),
    )


def send_temp_password_email(
    to: str,
    name: str,
    inviter: str,
    workspace: str,
    temp_password: str,
    invite_url: str | None = None,
) -> None:
    invite_section = (
        f"\nOr use this single-use invite link to set your password:\n{invite_url}\n"
        if invite_url
        else ""
    )
    send_email(
        to,
        subject=f"{inviter} added you to {workspace} on Snip",
        body=(
            f"Hi {name},\n\n"
            f"{inviter} added you to {workspace} on Snip.\n\n"
            f"Temporary password: {temp_password}\n"
            f"{invite_section}\n"
            "Sign in with your email and this password. "
            "You will be asked to choose your own password.\n"
        ),
    )


def send_user_link_email(
    to: str,
    name: str,
    subject: str,
    intro: str,
    url: str,
    footer: str,
) -> None:
    send_email(
        to,
        subject=subject,
        body=f"Hi {name},\n\n{intro}\n\n{url}\n\n{footer}",
    )


def send_invite_link_email(to: str, name: str, inviter: str, workspace: str, url: str) -> None:
    send_user_link_email(
        to,
        name,
        subject=f"Your {workspace} invite link on Snip",
        intro=f"{inviter} invited you to join {workspace} on Snip.\n\nAccept your invite and set your password using this single-use link:",
        url=url,
        footer="This link works once. If you didn't expect this, ignore this email.",
    )


def send_magic_link_email(to: str, url: str) -> None:
    send_email(
        to,
        subject="Your Snip sign-in link",
        body=(
            "Click this link to sign in to Snip:\n\n"
            f"{url}\n\n"
            "It expires in 15 minutes and works once.\n"
            "Never share this link."
        ),
    )


def send_reset_link_email(to: str, name: str, admin_name: str, workspace: str, url: str) -> None:
    send_user_link_email(
        to,
        name,
        subject=f"Reset your {workspace} password on Snip",
        intro=f"{admin_name} sent you a link to reset your {workspace} password on Snip:",
        url=url,
        footer="It expires in 30 minutes and works once.\nIf you didn't expect this, contact your workspace admin.",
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
    label = f"{link_title} (/{link_code})" if link_title else f"/{link_code}"
    expiry_note = (
        f"Access ends on {expires_at.date().isoformat()}."
        if expires_at is not None
        else "Access has no expiration date."
    )
    send_email(
        to,
        subject=f"{sharer_name} shared {label} with you on Snip",
        body=(
            f"Hi {name},\n\n"
            f"{sharer_name} shared the link {label} with you on Snip.\n\n"
            f"View link: {link_url}\n\n"
            f"{expiry_note}\n"
        ),
    )