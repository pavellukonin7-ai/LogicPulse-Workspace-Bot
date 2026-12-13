"""LeadPulse: scoped, transactional leads and existing Text-to-Action tasks."""
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi import Path as ApiPath
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import BigInteger, Boolean, Float, Integer, String, Text, UniqueConstraint, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.database import Base, get_db
from app.db.models import Task


class Company(Base):
    __tablename__ = "leadpulse_companies"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    demo: Mapped[bool] = mapped_column(Boolean, default=True)
    sla_minutes: Mapped[int] = mapped_column(Integer, default=30)


class Lead(Base):
    __tablename__ = "leadpulse_leads"
    __table_args__ = (UniqueConstraint("company_id", "source_key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    company_id: Mapped[str] = mapped_column(String(40), index=True)
    source_key: Mapped[str] = mapped_column(String(80))
    payload_digest: Mapped[str] = mapped_column(String(64))
    customer: Mapped[str] = mapped_column(String(100))
    contact: Mapped[str] = mapped_column(String(200))
    request: Mapped[str] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(Float)
    due_at: Mapped[float] = mapped_column(Float, index=True)
    responded_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    task_id: Mapped[str] = mapped_column(String(36), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="new")
    version: Mapped[int] = mapped_column(Integer, default=1)
    reminder_state: Mapped[str] = mapped_column(String(16), default="pending")
    reminder_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reminder_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class Event(Base):
    __tablename__ = "leadpulse_events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    lead_id: Mapped[str] = mapped_column(String(32), index=True)
    actor_id: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(40))
    at: Mapped[float] = mapped_column(Float)


def authorize(authorization: str = Header(default="")):
    token = os.getenv("LEADPULSE_TOKEN", "")
    if not token:
        try:
            token = Path(os.getenv("LEADPULSE_TOKEN_FILE", "/run/secrets/leadpulse_token")).read_text().strip()
        except OSError:
            token = ""
    if len(token) < 32 or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(403, "LeadPulse authorization required")


def actor(x_telegram_user_id: int = Header(gt=0)):
    return x_telegram_user_id


router = APIRouter(prefix="/integrations/leadpulse", tags=["LeadPulse"], dependencies=[Depends(authorize)])


def seed_demo_companies(db: Session, owner: int):
    for ident, name, minutes in [
        ("repair", "Демо: ремонт техники", 30),
        ("video", "Демо: видеостудия", 60),
    ]:
        if not db.get(Company, ident):
            db.add(Company(id=ident, name=name, owner_id=owner, demo=True, sla_minutes=minutes))
    db.commit()


def company(db: Session, company_id: str, user: int):
    row = db.get(Company, company_id)
    if not row or row.owner_id != user:
        raise HTTPException(404, "Company not found")
    return row


def lead(db: Session, company_id: str, lead_id: str, user: int):
    company(db, company_id, user)
    row = db.get(Lead, lead_id)
    if not row or row.company_id != company_id:
        raise HTTPException(404, "Lead not found")
    return row


def event(db: Session, row: Lead, user: int, action: str):
    db.add(Event(id=uuid4().hex, lead_id=row.id, actor_id=user, action=action, at=time.time()))


def render(row: Lead):
    return {field: getattr(row, field) for field in [
        "id", "company_id", "customer", "contact", "request", "created_at", "due_at",
        "responded_at", "task_id", "status", "version", "reminder_state",
    ]}


def sync_tasks(db: Session, scope: Company):
    # Task completion is the operator's acknowledgement, not proof of customer delivery.
    rows = db.scalars(select(Lead).join(Task, Task.id == Lead.task_id).where(
        Lead.company_id == scope.id, Lead.status == "new", Task.status == "done")).all()
    for row in rows:
        result = db.execute(update(Lead).where(Lead.id == row.id, Lead.status == "new",
            Lead.version == row.version).values(status="contacted", responded_at=time.time(),
            version=row.version + 1, reminder_state="cancelled"), execution_options={"synchronize_session": False})
        if result.rowcount:
            event(db, row, scope.owner_id, "task_completed")
    if rows:
        db.commit()
        db.expire_all()


class NewCompany(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    sla_minutes: int = Field(ge=5, le=1440, strict=True)
    demo: bool = Field(strict=True)


def can_create_company(user: int):
    configured = os.getenv("LEADPULSE_OWNER_ID", "").strip()
    return configured.isascii() and configured.isdigit() and int(configured) > 0 and user == int(configured)


def render_company(row: Company):
    return {field: getattr(row, field) for field in ("id", "name", "demo", "sla_minutes")}


class NewLead(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9:_-]+$")
    customer: str = Field(min_length=1, max_length=100)
    contact: str = Field(min_length=1, max_length=200)
    request: str = Field(min_length=1, max_length=1500)


class ChangeStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    status: Literal["contacted", "won", "lost"]


class ReminderResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[a-f0-9]{32}$")
    outcome: Literal["sent", "failed", "unknown", "cancelled"]


@router.get("/companies")
def list_companies(user: int = Depends(actor), db: Session = Depends(get_db)):
    return {"can_create": can_create_company(user), "items": [render_company(c)
        for c in db.scalars(select(Company).where(Company.owner_id == user).order_by(Company.id))]}


@router.put("/companies/{company_id}")
def create_company(payload: NewCompany, company_id: str = ApiPath(pattern=r"^p[a-f0-9]{8}$"),
                   user: int = Depends(actor), db: Session = Depends(get_db)):
    if not can_create_company(user):
        raise HTTPException(403, "Company creation is not enabled for this actor")

    def previous():
        row = db.get(Company, company_id)
        if row:
            if row.owner_id != user or any(getattr(row, k) != v for k, v in payload.model_dump().items()):
                raise HTTPException(409, "Company ID already used; start a new draft")
            return {"company": render_company(row), "already_created": True}

    found = previous()
    if found:
        return found
    row = Company(id=company_id, owner_id=user, **payload.model_dump())
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        found = previous()
        if found:
            return found
        raise HTTPException(409, "Concurrent company creation conflict")
    return {"company": render_company(row), "already_created": False}


@router.post("/companies/{company_id}/leads")
def create(company_id: str, payload: NewLead, user: int = Depends(actor), db: Session = Depends(get_db)):
    scope = company(db, company_id, user)
    digest = hashlib.sha256(json.dumps(payload.model_dump(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def previous():
        row = db.scalar(select(Lead).where(Lead.company_id == company_id, Lead.source_key == payload.source_key))
        if row:
            if row.payload_digest != digest:
                raise HTTPException(409, "Source already saved with different content")
            if not db.get(Task, row.task_id):
                raise HTTPException(409, "Linked task missing")
            return {"lead": render(row), "already_created": True}

    found = previous()
    if found:
        return found
    now = time.time()
    ident = uuid4().hex
    task_id = str(uuid5(NAMESPACE_URL, "leadpulse:" + company_id + ":" + payload.source_key))
    row = Lead(id=ident, company_id=company_id, source_key=payload.source_key, payload_digest=digest,
        customer=payload.customer, contact=payload.contact, request=payload.request, created_at=now,
        due_at=now + scope.sla_minutes * 60, task_id=task_id, status="new", version=1, reminder_state="pending")
    db.add(row)
    db.add(Task(id=task_id, user_id=f"leadpulse:{company_id}:{user}",
        title=("Ответить: " + payload.customer + " / " + scope.name)[:220],
        source_text=f"LeadPulse #{ident}\n{scope.name}\nКлиент: {payload.customer}\nКонтакт: {payload.contact}\n"
                    f"Запрос: {payload.request}\nСрок первого ответа: {scope.sla_minutes} мин.",
        due_date=None, priority="high", status="open",
        tags_json=json.dumps(["LeadPulse", company_id, "demo" if scope.demo else "pilot"]),
        confidence="high", needs_review=False))
    event(db, row, user, "created")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        found = previous()
        if found:
            return found
        raise HTTPException(409, "Concurrent creation conflict")
    return {"lead": render(row), "already_created": False}


@router.get("/companies/{company_id}/leads")
def listing(company_id: str, offset: int = 0,
            view: Literal["all", "new", "overdue", "contacted", "closed"] = "all",
            q: str = Query(default="", max_length=160),
            user: int = Depends(actor), db: Session = Depends(get_db)):
    scope = company(db, company_id, user)
    if offset < 0:
        raise HTTPException(422, "Invalid offset")
    sync_tasks(db, scope)
    query = select(Lead).where(Lead.company_id == company_id)
    if view == "new":
        query = query.where(Lead.status == "new")
    elif view == "overdue":
        query = query.where(Lead.status == "new", Lead.due_at <= time.time())
    elif view == "contacted":
        query = query.where(Lead.status == "contacted")
    elif view == "closed":
        query = query.where(Lead.status.in_(("won", "lost")))
    needle = q.strip().casefold()
    if needle:
        connection = db.connection()
        if connection.dialect.name != "sqlite":
            raise HTTPException(501, "LeadPulse search requires SQLite")
        # SQLite lower() is ASCII-only; register on the actual checked-out
        # connection, including connections recreated after a pool restart.
        connection.connection.driver_connection.create_function(
            "leadpulse_casefold", 1, lambda value: (value or "").casefold(), deterministic=True)
        query = query.where(or_(
            func.instr(func.leadpulse_casefold(Lead.customer), needle) > 0,
            func.instr(func.leadpulse_casefold(Lead.request), needle) > 0))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Lead.created_at.desc(), Lead.id).offset(offset).limit(11)).all()
    return {"items": [render(row) for row in rows[:10]], "has_more": len(rows) > 10,
            "total": total, "view": view}


class SearchLeads(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    q: str = Field(default="", max_length=160)
    view: Literal["all", "new", "overdue", "contacted", "closed"] = "all"
    offset: int = Field(default=0, ge=0)


@router.post("/companies/{company_id}/leads/search")
def search_leads(company_id: str, payload: SearchLeads,
                 user: int = Depends(actor), db: Session = Depends(get_db)):
    # The bot uses a JSON body so customer search text is not in access URLs.
    return listing(company_id, payload.offset, payload.view, payload.q, user, db)


@router.get("/companies/{company_id}/leads/{lead_id}")
def detail(company_id: str, lead_id: str, user: int = Depends(actor), db: Session = Depends(get_db)):
    scope = company(db, company_id, user)
    sync_tasks(db, scope)
    return render(lead(db, company_id, lead_id, user))


@router.patch("/companies/{company_id}/leads/{lead_id}")
def change(company_id: str, lead_id: str, payload: ChangeStatus,
           user: int = Depends(actor), db: Session = Depends(get_db)):
    row = lead(db, company_id, lead_id, user)
    if row.status == payload.status:
        return render(row)
    if row.version != payload.expected_version or row.status in ("won", "lost"):
        raise HTTPException(409, "Card changed; refresh it")
    values = {"status": payload.status, "version": row.version + 1, "reminder_state": "cancelled"}
    if payload.status in ("contacted", "won") and row.responded_at is None:
        values["responded_at"] = time.time()
    result = db.execute(update(Lead).where(Lead.id == row.id, Lead.version == row.version)
        .values(**values), execution_options={"synchronize_session": False})
    if not result.rowcount:
        db.rollback()
        raise HTTPException(409, "Card changed; refresh it")
    task = db.get(Task, row.task_id)
    if not task:
        db.rollback()
        raise HTTPException(409, "Linked task missing")
    task.status = "done"
    event(db, row, user, payload.status)
    db.commit()
    db.refresh(row)
    return render(row)


@router.get("/companies/{company_id}/metrics")
def metrics(company_id: str, days: int | None = Query(default=None, ge=1, le=90),
            user: int = Depends(actor), db: Session = Depends(get_db)):
    scope = company(db, company_id, user)
    sync_tasks(db, scope)
    now = time.time()
    since = now - days * 86400 if days is not None else None
    query = select(Lead).where(Lead.company_id == company_id)
    if since is not None:
        query = query.where(Lead.created_at >= since, Lead.created_at <= now)
    rows = db.scalars(query).all()
    responded = [row for row in rows if row.responded_at is not None]
    return {"company": scope.name, "demo": scope.demo, "total": len(rows),
        "period_days": days, "period_from": since, "period_to": now,
        "new": sum(row.status == "new" for row in rows),
        "overdue": sum(row.status == "new" and row.due_at <= now for row in rows),
        "responded": len(responded), "within_sla": sum(row.responded_at <= row.due_at for row in responded),
        "mean_response_minutes": round(sum((row.responded_at-row.created_at)/60 for row in responded)/len(responded), 1) if responded else None,
        "won": sum(row.status == "won" for row in rows),
        "lost": sum(row.status == "lost" for row in rows),
        "reminders_need_review": sum(row.reminder_state in ("failed", "unknown") or
            (row.reminder_state == "claimed" and now-(row.reminder_at or now)>120) for row in rows)}


@router.post("/reminders/claim")
def claim(user: int = Depends(actor), db: Session = Depends(get_db)):
    scopes = db.scalars(select(Company).where(Company.owner_id == user)).all()
    for scope in scopes:
        sync_tasks(db, scope)
    owned = [c.id for c in scopes]
    rows = db.scalars(select(Lead).join(Task, Task.id == Lead.task_id).where(
        Lead.company_id.in_(owned), Lead.status == "new", Lead.reminder_state == "pending",
        Lead.due_at <= time.time(), Task.status == "open").order_by(Lead.due_at).limit(20)).all()
    claimed = []
    for row in rows:
        token = uuid4().hex
        result = db.execute(update(Lead).where(Lead.id == row.id, Lead.version == row.version,
            Lead.status == "new", Lead.reminder_state == "pending").values(
            reminder_state="claimed", reminder_token=token, reminder_at=time.time()),
            execution_options={"synchronize_session": False})
        if result.rowcount:
            claimed.append({"lead": render(row), "token": token, "chat_id": user})
            event(db, row, user, "reminder_claimed")
    db.commit()
    return {"items": claimed}


@router.get("/companies/{company_id}/leads/{lead_id}/reminder-ready")
def ready(company_id: str, lead_id: str, token: str, user: int = Depends(actor), db: Session = Depends(get_db)):
    scope = company(db, company_id, user)
    sync_tasks(db, scope)
    row = lead(db, company_id, lead_id, user)
    task = db.get(Task, row.task_id)
    return {"active": row.status == "new" and row.reminder_state == "claimed" and
        row.reminder_token == token and task is not None and task.status == "open"}


@router.post("/companies/{company_id}/leads/{lead_id}/reminder-result")
def resolve(company_id: str, lead_id: str, payload: ReminderResult,
            user: int = Depends(actor), db: Session = Depends(get_db)):
    row = lead(db, company_id, lead_id, user)
    if row.reminder_token != payload.token:
        raise HTTPException(409, "Reminder claim changed")
    if row.reminder_state != "claimed":
        return {"state": row.reminder_state}
    row.reminder_state = payload.outcome if row.status == "new" else "cancelled"
    event(db, row, user, "reminder_" + row.reminder_state)
    db.commit()
    return {"state": row.reminder_state}

