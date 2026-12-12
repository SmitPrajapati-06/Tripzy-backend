"""Transactional email.

Backends (``MAIL_BACKEND``):

* ``smtp``   – real delivery through the configured SMTP server (required in production).
* ``file``   – local development without SMTP. Messages are **not delivered**;
  each one is written as an ``.eml`` file into ``MAIL_OUTBOX_DIR`` so a developer
  can open the verification/reset link. The log line says so explicitly.
* ``memory`` – automated tests only; messages are kept in :data:`memory_outbox`.

Sending happens in a background task after the HTTP response, so SMTP latency
or failures never leak whether an address is registered.
"""

import html
import logging
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger("tripzy.email")


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    text: str
    html: str


memory_outbox: list[OutgoingEmail] = []


def _build_message(mail: OutgoingEmail) -> EmailMessage:
    settings = get_settings()
    msg = EmailMessage()
    msg["From"] = formataddr((settings.mail_from_name, settings.mail_from))
    msg["To"] = mail.to
    msg["Subject"] = mail.subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=settings.mail_from.split("@")[-1])
    msg.set_content(mail.text)
    msg.add_alternative(mail.html, subtype="html")
    return msg


def _send_smtp(mail: OutgoingEmail) -> None:
    settings = get_settings()
    message = _build_message(mail)
    context = ssl.create_default_context()
    if settings.smtp_use_ssl:
        server: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds, context=context
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds)
    with server:
        if settings.smtp_use_starttls and not settings.smtp_use_ssl:
            server.starttls(context=context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password or "")
        server.send_message(message)


def _write_outbox(mail: OutgoingEmail) -> Path:
    settings = get_settings()
    outbox = Path(settings.mail_outbox_dir)
    outbox.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    path = outbox / f"{stamp}-{uuid.uuid4().hex[:8]}.eml"
    path.write_bytes(bytes(_build_message(mail)))
    return path


class EmailDeliveryError(Exception):
    """Raised by :func:`deliver_email` when the backend did not accept the message."""


def _deliver_memory(mail: OutgoingEmail) -> None:
    memory_outbox.append(mail)


def deliver_email(mail: OutgoingEmail) -> str:
    """Deliver one email *synchronously* and report what happened.

    Returns ``"sent"`` when the SMTP server (or the test outbox) accepted the
    message and ``"not_delivered"`` when ``MAIL_BACKEND=file`` saved it locally
    instead of delivering it. Raises :class:`EmailDeliveryError` on failure.
    Used where the caller must tell the user the real outcome (invitations).
    Errors are logged without the message body, which contains secret links.
    """
    backend = get_settings().mail_backend
    try:
        if backend == "smtp":
            _send_smtp(mail)
            logger.info("Email '%s' sent via SMTP", mail.subject)
            return "sent"
        if backend == "file":
            path = _write_outbox(mail)
            logger.warning("MAIL_BACKEND=file: email '%s' was NOT delivered; saved to %s", mail.subject, path)
            return "not_delivered"
        _deliver_memory(mail)
        return "sent"
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send email '%s' using backend '%s': %s", mail.subject, backend, type(exc).__name__)
        raise EmailDeliveryError(type(exc).__name__) from None


def send_email(mail: OutgoingEmail) -> None:
    """Deliver one email using the configured backend. Never raises: failures
    are logged (without message content, which contains secret links)."""
    try:
        deliver_email(mail)
    except EmailDeliveryError:  # email failures must not break the request flow
        pass


# --- Templates ---------------------------------------------------------------


TAGLINE = "Make memories, not money calculations."


def _layout(
    title: str, intro: str, button_label: str | None, url: str | None, footer: str,
) -> str:
    """Shared table-based, image-optional email shell for every email type."""
    settings = get_settings()
    e = lambda value: html.escape(str(value), quote=True)
    base = settings.frontend_url.rstrip("/")
    journey_gif = e(f"{base}/brand/tripzy-journey.gif")
    journey_fallback = e(f"{base}/brand/tripzy-journey-fallback.jpg")
    logo = e(f"{base}/brand/tripzy-mark-512.png")
    safe_url = e(url) if url else ""
    cta = ""
    if button_label and url:
        cta = f"""
          <tr><td align="center" style="padding:0 0 26px">
            <table role="presentation" cellpadding="0" cellspacing="0"><tr><td align="center" bgcolor="#6C4CF1" style="border-radius:10px">
              <a href="{safe_url}" style="display:inline-block;background:#6C4CF1;border:1px solid #6C4CF1;border-radius:10px;color:#ffffff;text-decoration:none;font-family:Arial,Helvetica,sans-serif;font-size:16px;font-weight:bold;line-height:22px;padding:14px 28px">{e(button_label)}</a>
            </td></tr></table>
          </td></tr>
          <tr><td style="padding:0 0 24px;color:#746f83;font-size:12px;line-height:1.6;word-break:break-all">If the button doesn't work, copy this link into your browser:<br><a href="{safe_url}" style="color:#6C4CF1">{safe_url}</a></td></tr>"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><title>{e(title)}</title></head>
<body style="margin:0;padding:0;background:#FAF8FF;font-family:Arial,Helvetica,sans-serif;color:#171329">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0">{e(title)} · {TAGLINE}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#FAF8FF" style="width:100%;background:#FAF8FF;padding:24px 12px">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px">
        <tr><td align="center" bgcolor="#211744" background="{journey_fallback}" style="background:#211744 url('{journey_fallback}') center/cover no-repeat;border-radius:20px 20px 0 0;padding:18px 20px 16px">
          <img src="{journey_gif}" width="560" height="315" alt="Animated train travelling through a mountain landscape. Tripzy — Make memories, not money calculations." style="display:block;width:100%;max-width:560px;height:auto;border:0;border-radius:12px;color:#ffffff;font-size:14px">
          <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:12px auto 0"><tr>
            <td valign="middle"><img src="{logo}" width="36" height="36" alt="" style="display:block;width:36px;height:36px;border:0;border-radius:50%;background:#ffffff"></td>
            <td valign="middle" style="padding-left:10px;color:#ffffff;font-size:17px;font-weight:bold;letter-spacing:2px">TRIPZY</td>
          </tr></table>
          <div style="padding-top:5px;color:#e9e2ff;font-size:12px;line-height:18px">{TAGLINE}</div>
        </td></tr>
        <tr><td bgcolor="#ffffff" style="background:#ffffff;padding:30px 28px 8px;border-radius:0 0 20px 20px;box-shadow:0 8px 28px rgba(38,24,83,.09)">
          <h1 style="margin:0 0 14px;color:#171329;font-family:Arial,Helvetica,sans-serif;font-size:23px;line-height:1.3">{e(title)}</h1>
          <div style="padding:0 0 24px;color:#494458;font-size:15px;line-height:1.7">{intro}</div>
          {cta}
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-top:1px solid #eeeaf7"><tr><td align="center" style="padding:18px 0 20px;color:#817b91;font-size:11px;line-height:1.7">
            <a href="{e(base)}" style="color:#6C4CF1;text-decoration:none;font-weight:bold;letter-spacing:1px">TRIPZY</a><br>
            {TAGLINE}<br>&copy; Tripzy<br>{e(footer)}
          </td></tr></table>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""


def verification_email(to: str, name: str, url: str, hours: int, *, email_change: bool = False) -> OutgoingEmail:
    if email_change:
        subject = "Confirm your new Tripzy email"
        intro = (
            f"Hi {html.escape(name)}, confirm that you want to use this address for your Tripzy account. "
            f"This link expires in {hours} hours and can be used once."
        )
    else:
        subject = "Verify your Tripzy email"
        intro = (
            f"Hi {html.escape(name)}, welcome to Tripzy! Confirm your email to start splitting trips "
            f"with your crew. This link expires in {hours} hours and can be used once."
        )
    text = (
        f"Hi {name},\n\n{'Confirm your new email address' if email_change else 'Verify your Tripzy email'}"
        f" by opening this link (expires in {hours} hours, single use):\n\n{url}\n\n"
        "If you didn't request this, you can ignore this email."
    )
    return OutgoingEmail(
        to=to,
        subject=subject,
        text=text,
        html=_layout(subject, intro, "Verify email", url, "If you didn't request this, you can ignore this email."),
    )


def password_reset_email(to: str, name: str, url: str, minutes: int) -> OutgoingEmail:
    subject = "Reset your Tripzy password"
    intro = (
        f"Hi {html.escape(name)}, we received a request to reset your password. "
        f"This link expires in {minutes} minutes and can be used once."
    )
    text = (
        f"Hi {name},\n\nReset your Tripzy password with this link (expires in {minutes} minutes, single use):"
        f"\n\n{url}\n\nIf you didn't request a reset, ignore this email; your password stays the same."
    )
    return OutgoingEmail(
        to=to,
        subject=subject,
        text=text,
        html=_layout(
            subject, intro, "Reset password", url,
            "If you didn't request a reset, ignore this email; your password stays the same.",
        ),
    )


def email_change_notice(to: str, name: str, new_email: str) -> OutgoingEmail:
    """Sent to the *old* address once an email change completes."""
    subject = "Your Tripzy email was changed"
    text = (
        f"Hi {name},\n\nThe email on your Tripzy account was changed to {new_email}. "
        "If this wasn't you, reset your password immediately and contact support."
    )
    body = _layout(
        subject,
        f"Hi {html.escape(name)}, the email on your Tripzy account was changed to "
        f"<strong>{html.escape(new_email)}</strong>. If this wasn't you, reset your password immediately.",
        None,
        None,
        "If this wasn't you, secure your account by resetting your password.",
    )
    return OutgoingEmail(to=to, subject=subject, text=text, html=body)


ROLE_DESCRIPTIONS = {
    "admin": ("Admin", "manage the trip, its members and invitations"),
    "member": ("Member", "view the trip and add expenses with the crew"),
    "viewer": ("Viewer", "view the trip and its activity (read-only)"),
}


def trip_invitation_email(
    *,
    to: str,
    inviter_name: str,
    trip_name: str,
    destination: str,
    role: str,
    url: str,
    expires_at: datetime,
) -> OutgoingEmail:
    """Branded invitation email. Every interpolated value is HTML-escaped."""
    settings = get_settings()
    role_label, role_text = ROLE_DESCRIPTIONS.get(role, (role.title(), ""))
    expires = expires_at.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")
    subject = f"{inviter_name} invited you to \u201c{trip_name}\u201d on Tripzy"
    e = html.escape
    safe_url = e(url, quote=True)
    logo = e(f"{settings.frontend_url}/brand/tripzy-mark-512.png", quote=True)
    journey = e(f"{settings.frontend_url}/brand/tripzy-journey.gif", quote=True)
    journey_fallback = e(f"{settings.frontend_url}/brand/tripzy-journey-fallback.jpg", quote=True)
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{e(subject)}</title></head>
<body style="margin:0;background:#f5f3ff;font-family:'Segoe UI',Helvetica,Arial,sans-serif;color:#1e1b4b">
<div style="display:none;max-height:0;overflow:hidden">{e(inviter_name)} wants you on the crew for {e(trip_name)}.</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:32px 12px">
<tr><td align="center">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="max-width:560px;background:#ffffff;border-radius:24px;overflow:hidden;box-shadow:0 10px 30px rgba(76,29,149,.12)">
    <tr><td background="{journey_fallback}" style="background:linear-gradient(135deg,#7c3aed,#a855f7 55%,#ec4899);background-color:#7c3aed;background-image:url('{journey_fallback}');background-position:center;background-size:cover;padding:28px 28px 26px">
      <img src="{journey}" width="504" height="284" alt="Animated train travelling through a mountain landscape. Tripzy — Make memories, not money calculations." style="display:block;width:100%;height:auto;border:0;border-radius:12px;margin:0 0 14px;background:#211744;color:#ffffff">
      <table role="presentation" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align:middle"><img src="{logo}" width="40" height="40" alt="Tripzy"
             style="display:block;border-radius:12px;background:#ffffff"></td>
        <td style="vertical-align:middle;padding-left:12px;font-size:22px;font-weight:800;letter-spacing:2px;color:#ffffff">TRIPZY</td>
      </tr></table>
      <p style="margin:5px 0 0;font-size:12px;color:#f5f3ff">{TAGLINE}</p>
      <p style="margin:22px 0 4px;font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:#ede9fe">You're invited</p>
      <h1 style="margin:0;font-size:26px;line-height:1.25;color:#ffffff">{e(trip_name)}</h1>
      <p style="margin:6px 0 0;font-size:15px;color:#f5f3ff">&#128205; {e(destination)}</p>
    </td></tr>
    <tr><td style="padding:28px">
      <p style="margin:0 0 16px;font-size:16px;line-height:1.6">
        <strong>{e(inviter_name)}</strong> invited you to join <strong>{e(trip_name)}</strong> on Tripzy,
        the easy way to plan trips and split costs with your crew.</p>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="background:#f5f3ff;border-radius:16px;margin:0 0 24px">
        <tr><td style="padding:16px 18px;font-size:14px;line-height:1.6;color:#4c1d95">
          <strong>Your role: {e(role_label)}</strong><br>
          <span style="color:#6b21a8">You'll be able to {e(role_text)}.</span>
        </td></tr>
      </table>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
        <a href="{safe_url}" style="display:inline-block;background:#7c3aed;color:#ffffff;text-decoration:none;
           font-weight:700;font-size:16px;padding:15px 34px;border-radius:999px">Accept invitation</a>
      </td></tr></table>
      <p style="margin:22px 0 0;font-size:13px;line-height:1.6;color:#6b7280;text-align:center">
        This invitation expires on <strong>{e(expires)}</strong>.<br>
        Sign in or create a Tripzy account with <strong>{e(to)}</strong> to accept it.</p>
      <p style="margin:22px 0 0;font-size:12px;line-height:1.6;color:#6b7280;word-break:break-all">
        If the button doesn't work, copy this secure link into your browser:<br>
        <a href="{safe_url}" style="color:#7c3aed">{safe_url}</a></p>
    </td></tr>
    <tr><td style="padding:18px 28px 24px;border-top:1px solid #ede9fe;font-size:12px;line-height:1.6;color:#9ca3af">
      Didn't expect this? You can ignore this email or decline the invitation; nothing happens unless you accept.<br>
      <a href="{e(settings.frontend_url, quote=True)}" style="color:#7c3aed;text-decoration:none">TRIPZY</a> &middot; {TAGLINE}<br>&copy; Tripzy
    </td></tr>
  </table>
</td></tr></table>
</body></html>"""
    text = (
        f"{inviter_name} invited you to join \"{trip_name}\" ({destination}) on Tripzy.\n\n"
        f"Your role: {role_label} - you'll be able to {role_text}.\n\n"
        f"Accept the invitation (expires {expires}):\n{url}\n\n"
        f"Sign in or create a Tripzy account with {to} to accept it.\n"
        "Didn't expect this? Ignore this email; nothing happens unless you accept."
    )
    return OutgoingEmail(to=to, subject=subject, text=text, html=body)


# --- Phase 6: settlement notifications ------------------------------------------------------------

SETTLEMENT_NOTICES = {
    # event: (subject, intro, button) — {actor}, {amount}, {trip} are filled in (and HTML-escaped).
    "reported": (
        "{actor} says they paid you {amount}",
        "{actor} reported paying you <strong>{amount}</strong> for <strong>{trip}</strong>. "
        "Check that you received it, then confirm or reject the payment in Tripzy.",
        "Review payment",
    ),
    "recorded": (
        "{actor} recorded your payment of {amount}",
        "{actor} recorded that they received <strong>{amount}</strong> from you for <strong>{trip}</strong>. "
        "It now counts towards your balance.",
        "View balances",
    ),
    "confirmed": (
        "{actor} confirmed your payment of {amount}",
        "{actor} confirmed receiving <strong>{amount}</strong> from you for <strong>{trip}</strong>. "
        "Your balance has been updated.",
        "View balances",
    ),
    "rejected": (
        "{actor} didn't confirm your payment of {amount}",
        "{actor} rejected the payment of <strong>{amount}</strong> you reported for <strong>{trip}</strong>. "
        "Reason: {reason}",
        "View payment",
    ),
    "cancelled": (
        "A payment of {amount} was cancelled",
        "{actor} cancelled the reported payment of <strong>{amount}</strong> for <strong>{trip}</strong>. "
        "It no longer needs confirmation and doesn't affect any balance.",
        "View payment",
    ),
    "reversed": (
        "{actor} reversed your payment of {amount}",
        "{actor} reversed the confirmed payment of <strong>{amount}</strong> for <strong>{trip}</strong>, "
        "so it no longer counts towards your balance. Reason: {reason}",
        "View balances",
    ),
}


def settlement_email(
    *, to: str, name: str, event: str, actor_name: str, amount: str, trip_name: str, url: str, reason: str | None = None
) -> OutgoingEmail:
    """Notify the other person about a settlement event. Every value is HTML-escaped."""
    subject_t, intro_t, button = SETTLEMENT_NOTICES[event]
    e = html.escape
    subject = subject_t.format(actor=actor_name, amount=amount)
    intro = f"Hi {e(name)}, " + intro_t.format(
        actor=e(actor_name), amount=e(amount), trip=e(trip_name), reason=e(reason or "none given")
    )
    footer = "Tripzy records payments people report; it doesn't move money or verify bank or UPI transfers."
    plain_intro = intro_t.format(
        actor=actor_name, amount=amount, trip=trip_name, reason=reason or "none given"
    ).replace("<strong>", "").replace("</strong>", "")
    text = f"Hi {name},\n\n{plain_intro}\n\n{button}: {url}\n\n{footer}"
    return OutgoingEmail(to=to, subject=subject, text=text, html=_layout(subject, intro, button, url, footer))


# --- Phase 7: optional notification emails ---------------------------------------------------------


def notification_email(*, to: str, name: str, title: str, message: str, path: str) -> OutgoingEmail:
    """A trip or expense notification, for people who turned those emails on."""
    e = html.escape
    base = get_settings().frontend_url
    footer = f"You get this because of your notification settings: {base}/profile/notifications"
    return OutgoingEmail(
        to=to,
        subject=title,
        text=f"Hi {name},\n\n{message}\n\nOpen in Tripzy: {base}{path}\n\n{footer}",
        html=_layout(title, f"Hi {e(name)}, {e(message)}", "Open in Tripzy", f"{base}{path}", footer),
    )
