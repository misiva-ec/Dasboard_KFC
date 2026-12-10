"""Authenticated report and team editing; public links grant read-only access."""
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import get_db
from app.juan_valdez_report import (
    read_report, read_report_status, share_report, start_refresh, unshare_report,
    valid_share, validate_periods,
)
from app.juan_valdez_report_models import ReportEntry
from app.rate_limit import InMemoryRateLimiter, request_ip
from app.security import AuthUser, require_dashboard_role

router = APIRouter(tags=["juan-valdez-report"])
public_limiter = InMemoryRateLimiter(60, 60)
refresh_limiter = InMemoryRateLimiter(1, 60)


class Periods(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a_desde: Optional[date] = None
    a_hasta: Optional[date] = None
    b_desde: Optional[date] = None
    b_hasta: Optional[date] = None
    resumen_desde: Optional[date] = None
    resumen_hasta: Optional[date] = None

    @model_validator(mode="after")
    def valid_dates(self):
        validate_periods(self.model_dump(exclude_none=True))
        return self


def period_query(a_desde: Optional[date] = None, a_hasta: Optional[date] = None,
                 b_desde: Optional[date] = None, b_hasta: Optional[date] = None,
                 resumen_desde: Optional[date] = None, resumen_hasta: Optional[date] = None):
    values = {"a_desde": a_desde, "a_hasta": a_hasta, "b_desde": b_desde, "b_hasta": b_hasta,
              "resumen_desde": resumen_desde, "resumen_hasta": resumen_hasta}
    try:
        return validate_periods({k: v for k, v in values.items() if v is not None})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/api/juan-valdez/report")
def report(response: Response, periods: dict = Depends(period_query),
           user: AuthUser = Depends(require_dashboard_role),
           db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    response.headers["Cache-Control"] = "no-store"
    return read_report(db, settings, periods)


@router.post("/api/juan-valdez/report/refresh", status_code=202)
def refresh(periods: Periods, user: AuthUser = Depends(require_dashboard_role),
            settings: Settings = Depends(get_settings)):
    refresh_limiter.check(user.oid or user.email or "editor")
    started = start_refresh(settings, validate_periods(periods.model_dump(exclude_none=True)), force=True)
    return {"refreshing": True, "started": started}


@router.get("/api/juan-valdez/report/status")
def report_status(response: Response, periods: dict = Depends(period_query),
                  user: AuthUser = Depends(require_dashboard_role),
                  db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    response.headers["Cache-Control"] = "no-store"
    return read_report_status(db, settings, periods)


@router.post("/api/juan-valdez/report/share")
def share(user: AuthUser = Depends(require_dashboard_role), db: Session = Depends(get_db)):
    return share_report(db, user)


@router.delete("/api/juan-valdez/report/share", status_code=204)
def revoke(user: AuthUser = Depends(require_dashboard_role), db: Session = Depends(get_db)):
    unshare_report(db)
    return Response(status_code=204)


@router.get("/api/public/juan-valdez/{token}/report")
def public_report(token: str, request: Request, response: Response,
                  periods: dict = Depends(period_query), db: Session = Depends(get_db),
                  settings: Settings = Depends(get_settings)):
    public_limiter.check(request_ip(request))
    if not valid_share(db, token):
        raise HTTPException(404, "Enlace no disponible.")
    response.headers["Cache-Control"] = "no-store"
    return read_report(db, settings, periods, public=True)


@router.get("/api/public/juan-valdez/{token}/report/status")
def public_report_status(token: str, request: Request, response: Response,
                         periods: dict = Depends(period_query), db: Session = Depends(get_db),
                         settings: Settings = Depends(get_settings)):
    public_limiter.check(request_ip(request))
    if not valid_share(db, token):
        raise HTTPException(404, "Enlace no disponible.")
    response.headers["Cache-Control"] = "no-store"
    return read_report_status(db, settings, periods, public=True)


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["notes", "optimizations"]
    payload: dict[str, str]

    @model_validator(mode="after")
    def allowed_fields(self):
        required = {"ref"} if self.kind == "notes" else {"fecha", "plataforma", "accion"}
        allowed = required | {"campaign_id", "campana", "categoria", "motivo", "objetivo", "impacto", "conclusion", "registrado"}
        if not required.issubset(self.payload) or not set(self.payload).issubset(allowed):
            raise ValueError("Los campos del registro no son válidos.")
        if any(len(v) > (1000 if k == "ref" else 400) for k, v in self.payload.items()):
            raise ValueError("El texto excede la longitud permitida.")
        if any(not self.payload[k].strip() for k in required):
            raise ValueError("Completa los campos obligatorios.")
        if self.kind == "optimizations":
            if not date(2026, 9, 1) <= date.fromisoformat(self.payload["fecha"]):
                raise ValueError("La fecha del registro no es válida.")
            if self.payload["plataforma"] not in {"Meta", "TikTok", "Google Ads", "DV360", "Todas"}:
                raise ValueError("La plataforma no es válida.")
        return self


@router.post("/api/juan-valdez/report/entries", status_code=201)
def add_entry(entry: EntryInput, user: AuthUser = Depends(require_dashboard_role),
              db: Session = Depends(get_db)):
    row = ReportEntry(kind=entry.kind, payload=entry.payload, created_by=user.oid)
    db.add(row)
    db.commit()
    db.refresh(row)
    return {**row.payload, "id": str(row.id)}
