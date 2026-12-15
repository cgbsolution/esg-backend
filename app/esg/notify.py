"""Tell people: an in-app message, and an email when the portal can send one.

Email goes to ``EsgOutboxEmail`` first. ``send_outbox`` delivers it when SMTP is
configured (ESG_SMTP_HOST, _PORT, _USER, _PASSWORD, ESG_MAIL_FROM). Without
that the message stays HELD and can be read in the admin page, so a demo never
sends anything.
"""

from __future__ import annotations

import asyncio
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models._base import gen_id
from app.models.user import Permission, Role, RolePermission, User, UserRole

from .jobs import job
from .models_platform import EsgNotification, EsgOutboxEmail
from .tenancy import tenant_user_ids


async def people_with(db: AsyncSession, partition: str, permission: str) -> list[User]:
    """Active people of a tenant who hold a permission."""
    ids = await tenant_user_ids(db, partition)
    q = (select(User).join(UserRole, UserRole.userId == User.id).join(RolePermission, RolePermission.roleId == UserRole.roleId)
         .join(Permission, Permission.id == RolePermission.permissionId)
         .where(User.id.in_(ids), User.isActive, Permission.code == permission).distinct().order_by(User.email))
    return list((await db.execute(q)).scalars())


async def people_in_role(db: AsyncSession, partition: str, role_code: str) -> list[User]:
    """Active people of a tenant who hold a role, e.g. ESG_SUSTAINABILITY_LEAD."""
    ids = await tenant_user_ids(db, partition)
    q = (select(User).join(UserRole, UserRole.userId == User.id).join(Role, Role.id == UserRole.roleId)
         .where(User.id.in_(ids), User.isActive, Role.code == role_code).distinct().order_by(User.email))
    return list((await db.execute(q)).scalars())


def tell(db: AsyncSession, partition: str, users: list[User], kind: str, title: str, body: str | None = None, href: str | None = None) -> None:
    for u in users:
        db.add(EsgNotification(partition=partition, userId=u.id, kind=kind, title=title, body=body, href=href))


async def email(db: AsyncSession, partition: str, to: str, template: str, subject: str, body: str, *, locale: str = "en",
                ref: tuple[str, str] | None = None, dedupe: str | None = None, when: datetime | None = None,
                headers: dict[str, str] | None = None, sensitive: bool = False) -> bool:
    """Queue one email. False when the same ``dedupe`` key was queued before.
    ``sensitive`` marks a message that carries a sign-in link: its body is blanked once sent."""
    v = dict(partition=partition, toAddress=to, template=template, subject=subject, body=body, locale=locale, dedupeKey=dedupe,
             refKind=ref[0] if ref else None, refId=ref[1] if ref else None, headersJson=headers or None, sensitive=sensitive)
    if when:
        v["scheduledFor"] = when
    res = await db.execute(insert(EsgOutboxEmail.__table__).values(id=gen_id(), status="HELD", **v).on_conflict_do_nothing(index_elements=["dedupeKey"])
                           .returning(EsgOutboxEmail.__table__.c.id))
    return res.first() is not None


def mail_ready() -> bool:
    return bool(os.environ.get("ESG_SMTP_HOST") and os.environ.get("ESG_MAIL_FROM"))


def _send(msgs: list[EmailMessage]) -> None:
    with smtplib.SMTP(os.environ["ESG_SMTP_HOST"], int(os.environ.get("ESG_SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        if os.environ.get("ESG_SMTP_USER"):
            s.login(os.environ["ESG_SMTP_USER"], os.environ.get("ESG_SMTP_PASSWORD", ""))
        for m in msgs:
            s.send_message(m)


@job("mail.send", cron="*/15 * * * *")
async def send_outbox(db: AsyncSession, now: datetime, payload: dict) -> dict:
    if not mail_ready():
        return {"sent": 0, "note": "No mail server is configured, so messages stay in the outbox."}
    rows = (await db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.status.in_(["HELD", "FAILED"]), EsgOutboxEmail.scheduledFor <= now)
                             .order_by(EsgOutboxEmail.createdAt).limit(200).with_for_update(skip_locked=True))).scalars().all()
    for r in rows:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = os.environ["ESG_MAIL_FROM"], r.toAddress, r.subject
        for k, v in (r.headersJson or {}).items():
            if k in ("List-Unsubscribe", "List-Unsubscribe-Post", "Auto-Submitted"):
                m[k] = v
        m.set_content(r.body)
        try:
            await asyncio.to_thread(_send, [m])
            r.status, r.sentAt, r.error = "SENT", now, None
            if r.sensitive:  # a sign-in link is not kept once it has gone
                r.body = "(sign-in link removed after sending)"
        except (smtplib.SMTPException, OSError) as e:
            r.status, r.error = "FAILED", type(e).__name__
    return {"sent": sum(r.status == "SENT" for r in rows), "failed": sum(r.status == "FAILED" for r in rows)}
