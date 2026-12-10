"""Allowlisted Windsor queries, durable cache, and nonblocking report refresh."""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import SessionLocal
from app.juan_valdez_report_models import ReportEntry, ReportSource, report_shares
from app.models import utcnow
from app.windsor import WindsorClient, WindsorError

logger = logging.getLogger(__name__)
DEFINITIONS = json.loads((Path(__file__).parent / "data/juan_valdez_datasets.json").read_text())
DEFINITIONS = {k: v for k, v in DEFINITIONS.items() if v["source"]["kind"] == "call"}
DATE_KEYS = ("a_desde", "a_hasta", "b_desde", "b_hasta")
SUMMARY_KEYS = ("resumen_desde", "resumen_hasta")
SUMMARY_SOURCES = frozenset({"alc_meta_t", "alc_tt_t", "demo_meta_eg", "demo_meta_reg",
                             "demo_tt_gen", "demo_tt_edad", "demo_tt_prov", "meta_anuncios_t", "alc_tt_ads_t"})
_guard = threading.Lock()
_active: set[str] = set()
_source_locks: dict[str, threading.Lock] = {}
_upstream_slots = threading.BoundedSemaphore(3)


class ReportOptions(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    meta: str = Field("301009121185984", alias="JV_META_ACCOUNT_ID")
    tiktok: str = Field("7459827329586626561", alias="JV_TIKTOK_ACCOUNT_ID")
    google: str = Field("235-008-6978", alias="JV_GOOGLE_ACCOUNT_ID")
    dv360: str = Field("702491183", alias="JV_DV360_ACCOUNT_ID")
    attribution: str = Field("7d_click,1d_view", alias="JV_META_ATTRIBUTION_WINDOW")
    ttl: int = Field(900, alias="JV_REPORT_CACHE_TTL_SECONDS", ge=60)
    cron: str = Field("*/15 * * * *", alias="JV_REPORT_REFRESH_CRON")
    upstream_interval: str = Field("15min", alias="JV_WINDSOR_REFRESH_INTERVAL", pattern=r"^(15min|30min|[1-9][0-9]*h)$")


@lru_cache(maxsize=1)
def report_options() -> ReportOptions:
    return ReportOptions()


def today() -> date:
    return datetime.now(ZoneInfo("America/Guayaquil")).date()


def default_periods() -> dict[str, str]:
    monday = today() - timedelta(days=today().weekday())
    return {**dict(zip(DATE_KEYS, [(monday - timedelta(days=n)).isoformat() for n in (7, 1, 14, 8)])),
            "resumen_desde": "2026-10-01", "resumen_hasta": today().isoformat()}


def validate_periods(periods: dict | None) -> dict[str, str]:
    if not periods:
        return default_periods()
    values = {key: value for key, value in periods.items() if value is not None}
    if set(values) - set(DATE_KEYS + SUMMARY_KEYS):
        raise ValueError("Los campos del periodo no son válidos.")
    if set(values).intersection(DATE_KEYS) and not set(DATE_KEYS).issubset(values):
        raise ValueError("Indica las cuatro fechas del comparativo.")
    if set(values).intersection(SUMMARY_KEYS) and not set(SUMMARY_KEYS).issubset(values):
        raise ValueError("Indica las dos fechas del resumen.")
    parsed = {key: date.fromisoformat(str(value)) for key, value in {**default_periods(), **values}.items()}
    for start, end in (("a_desde", "a_hasta"), ("b_desde", "b_hasta")):
        if not date(2026, 9, 1) <= parsed[start] <= parsed[end] <= today():
            raise ValueError("Las fechas deben estar entre septiembre de 2026 y hoy, en orden.")
        if (parsed[end] - parsed[start]).days > 92:
            raise ValueError("Cada periodo puede abarcar como máximo 93 días.")
    if not date(2026, 10, 1) <= parsed["resumen_desde"] <= parsed["resumen_hasta"] <= today():
        raise ValueError("Las fechas del resumen deben estar entre el 1 de octubre de 2026 y hoy, en orden.")
    return {key: value.isoformat() for key, value in parsed.items()}


def queries(periods: dict[str, str], options: ReportOptions | None = None) -> dict[str, tuple[str, dict]]:
    periods = validate_periods(periods)
    options = options or report_options()
    accounts = {"facebook": options.meta, "tiktok": options.tiktok, "google_ads": options.google, "dv360": options.dv360}
    result = {}
    for dataset, definition in DEFINITIONS.items():
        args = dict(definition["source"]["args"])
        args["accounts"] = [accounts[args["connector"]]]
        for key in ("date_from", "date_to"):
            if key in args and args[key].startswith("{{"):
                args[key] = periods[args[key].strip("{}")]
        if dataset in SUMMARY_SOURCES and (periods["resumen_desde"] != "2026-10-01" or periods["resumen_hasta"] != today().isoformat()):
            args["date_from"], args["date_to"] = periods["resumen_desde"], periods["resumen_hasta"]
        if args["connector"] == "facebook":
            args["options"] = {"facebook": {"attribution_window": options.attribution}}
        # Rolling sources retain yesterday's valid cut while today's refresh runs.
        signature = json.dumps(args, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256((dataset + signature).encode()).hexdigest()
        result[dataset] = (key, args)
    return result


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _as_utc(value).isoformat().replace("+00:00", "Z") if value else None


def _is_stale(row: ReportSource | None, options: ReportOptions) -> bool:
    return not row or not row.updated_at or _as_utc(row.updated_at) < utcnow() - timedelta(seconds=options.ttl)


def _refresh_due(row: ReportSource | None, options: ReportOptions) -> bool:
    # Failed connectors get a five-minute cooldown even if there was no prior cut.
    if row and row.failed and _as_utc(row.checked_at) > utcnow() - timedelta(minutes=5):
        return False
    return _is_stale(row, options)


def _job_key(periods: dict) -> str:
    return json.dumps(periods, sort_keys=True)


def refreshing(periods: dict) -> bool:
    with _guard:
        return _job_key(periods) in _active


def start_refresh(settings: Settings, periods: dict | None = None, *, force: bool = False) -> bool:
    periods = validate_periods(periods)
    key = _job_key(periods)
    with _guard:
        if key in _active or len(_active) >= 4:
            return False
        _active.add(key)

    def run():
        try:
            refresh_report(settings, periods, force=force)
        except Exception:
            logger.exception("No se completó el refresco Juan Valdez; se conserva el último corte.")
        finally:
            with _guard:
                _active.discard(key)

    threading.Thread(target=run, name="juan-valdez-report", daemon=True).start()
    return True


def _fetch(settings: Settings, args: dict) -> list[dict]:
    params = {
        "api_key": settings.windsor_api_key,
        "fields": ",".join(args["fields"]),
        "select_accounts": ",".join(args["accounts"]),
        "_renderer": "json",
        "refresh_since": "3d",
        "refresh_interval": report_options().upstream_interval,
    }
    for key in ("date_from", "date_to", "date_preset"):
        if key in args:
            params[key] = args[key]
    if "date_preset" not in args:
        params.setdefault("date_to", today().isoformat())
    if args.get("filters"):
        params["filter"] = json.dumps(args["filters"])
    if args.get("options"):
        params["options"] = json.dumps(args["options"])
    with _upstream_slots:
        rows = WindsorClient(settings)._get_rows("/" + args["connector"], params)
    # Error/pending objects are not valid zero-row reports.
    if any("error" in row or not set(row).intersection(args["fields"]) for row in rows):
        raise WindsorError("El conector no entregó un reporte completo.")
    # Never expose extra response keys, even if the connector returns them.
    allowed = set(args["fields"])
    return [{key: value for key, value in row.items() if key in allowed} for row in rows]


def refresh_source(settings: Settings, dataset: str, key: str, args: dict, *, force: bool = False):
    with _guard:
        lock = _source_locks.setdefault(key, threading.Lock())
    # A source shared by two period bundles needs only one upstream request.
    if not lock.acquire(blocking=False):
        return
    try:
        with SessionLocal() as db:
            row = db.get(ReportSource, key)
            if not force and not _refresh_due(row, report_options()):
                return
            try:
                rows = _fetch(settings, args)
                if not rows and row and row.rows and "date_preset" not in args:
                    # A fixed/running historical range cannot silently lose its
                    # complete previous history. Rolling activity logs may expire.
                    raise WindsorError("La fuente perdió su historial; se conserva el último corte.")
                if row and row.rows and dataset in {"meta_diario", "tiktok_diario", "google_diario", "dv360_diario"}:
                    # Recent attribution may change; older campaign/day coverage
                    # must not vanish from a rolling report that starts in October.
                    cutoff = (today() - timedelta(days=3)).isoformat()
                    def coverage(values):
                        return {(str(r["date"])[:10], str(r["campaign_id"])) for r in values
                                if r.get("date") and r.get("campaign_id") and str(r["date"])[:10] < cutoff}
                    if coverage(row.rows) - coverage(rows):
                        raise WindsorError("Historial incompleto; se conserva el último corte.")
            except Exception as exc:
                # WindsorClient redacts its API key, but no upstream body goes to clients.
                logger.warning("Juan Valdez %s: %s", dataset, type(exc).__name__)
                if row is None:
                    row = ReportSource(key=key, dataset=dataset, args=args)
                    db.add(row)
                row.failed, row.checked_at = True, utcnow()
            else:
                if row is None:
                    row = ReportSource(key=key, dataset=dataset, args=args)
                    db.add(row)
                row.rows, row.updated_at = rows, utcnow()
                row.failed, row.checked_at = False, row.updated_at
            db.commit()
    finally:
        with _guard:
            lock.release()
            if _source_locks.get(key) is lock:
                _source_locks.pop(key, None)


def refresh_report(settings: Settings, periods: dict | None = None, *, force: bool = False):
    work = queries(validate_periods(periods))
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="jv-source") as pool:
        jobs = [pool.submit(refresh_source, settings, name, key, args, force=force) for name, (key, args) in work.items()]
        for job in jobs:
            job.result()


def _revision(work: dict, cached: dict, entry_version: tuple, share_token: str | None = None) -> str:
    changes = [(key, _iso(cached[key].checked_at) if key in cached else None) for key, _ in work.values()]
    return hashlib.sha256(json.dumps([changes, entry_version, share_token], sort_keys=True).encode()).hexdigest()[:20]


def read_report_status(db: Session, settings: Settings, periods: dict | None = None, *, public: bool = False) -> dict:
    """Poll source timestamps, never the large JSON result columns."""
    periods, options = validate_periods(periods), report_options()
    work = queries(periods, options)
    columns = (ReportSource.key, ReportSource.dataset, ReportSource.updated_at,
               ReportSource.checked_at, ReportSource.failed)
    cached = {row.key: row for row in db.execute(select(*columns).where(ReportSource.key.in_([key for key, _ in work.values()])))}
    if any(_refresh_due(cached.get(key), options) for key, _ in work.values()):
        start_refresh(settings, periods)
    warnings, times = [], []
    pending, stale = False, False
    for name, (key, _) in work.items():
        row = cached.get(key)
        valid = bool(row and row.updated_at)
        pending |= not row or (not valid and not row.failed)
        stale |= _is_stale(row, options) or bool(row and row.failed)
        if valid:
            times.append(_as_utc(row.updated_at))
        if row and row.failed:
            warnings.append({"source": name, "title": DEFINITIONS[name]["title"], "hasBackup": valid})
    version = db.execute(select(func.count(ReportEntry.id), func.max(ReportEntry.id))).one()
    token = None if public else active_share(db)
    return {
        "periods": periods, "revision": _revision(work, cached, (version[0], version[1] or 0), token["share_token"] if token else None),
        "updatedAt": _iso(min(times)) if times else None,
        "refreshing": refreshing(periods), "pending": pending, "isStale": stale,
        "sourceWarnings": warnings, "refreshIntervalSeconds": options.ttl,
    }


def read_report(db: Session, settings: Settings, periods: dict | None = None, *, public: bool = False) -> dict:
    periods, options = validate_periods(periods), report_options()
    work = queries(periods, options)
    cached = {row.key: row for row in db.scalars(select(ReportSource).where(ReportSource.key.in_([q[0] for q in work.values()])))}
    needs_refresh = any(_refresh_due(cached.get(key), options) for key, _ in work.values())
    if needs_refresh:
        start_refresh(settings, periods)
    sources, warnings, times = {}, [], []
    for name, (key, _) in work.items():
        row = cached.get(key)
        valid = row is not None and row.rows is not None
        stale = _is_stale(row, options) or bool(row and row.failed)
        status = "ok" if valid else "error" if row and row.failed else "loading"
        rows = row.rows if valid else []
        if public and name in {"meta_cambios", "google_cambios"}:
            rows = [{k: v for k, v in r.items() if k not in {"activity_actor_name", "change_event_user_email"}} for r in rows]
        sources[name] = {"status": status, "data": rows, "isStale": stale, "updatedAt": _iso(row.updated_at) if row else None}
        if row:
            if row.updated_at:
                times.append(_as_utc(row.updated_at))
            if row.failed:
                warnings.append({"source": name, "title": DEFINITIONS[name]["title"], "hasBackup": valid})
    entries = {"notes": [], "optimizations": []}
    entry_count, last_entry = 0, 0
    for entry in db.scalars(select(ReportEntry).order_by(ReportEntry.id)):
        entries[entry.kind].append({**entry.payload, "id": str(entry.id)})
        entry_count += 1
        last_entry = entry.id
    token = None if public else active_share(db)
    from app.juan_valdez_report_analysis import changes_payload
    changes = changes_payload({row.dataset: row for row in cached.values()}, entries, today())
    revision = _revision(work, cached, (entry_count, last_entry), token["share_token"] if token else None)
    return {
        "reportVersion": 2, "periods": periods, "datasets": sources, "entries": entries,
        "updatedAt": _iso(min(times)) if times else None,
        "revision": revision, "refreshing": refreshing(periods),
        "isStale": any(source["isStale"] for source in sources.values()),
        "sourceWarnings": warnings, "timezone": "America/Guayaquil",
        "pending": any(source["status"] == "loading" for source in sources.values()),
        "refreshIntervalSeconds": options.ttl,
        "shareToken": token["share_token"] if token else None,
        "optimizationChanges": changes,
        # Keep the factual weekly subset for clients opened before this release.
        "weeklyOptimizations": {"weekStart": changes["defaultStart"], "weekEnd": changes["defaultEnd"],
                                "dataThrough": today().isoformat(),
                                "records": [row for row in changes["records"] if changes["defaultStart"] <= row["fecha"] <= changes["defaultEnd"]]},
    }


def active_share(db: Session):
    return db.execute(select(report_shares).where(report_shares.c.revoked_at.is_(None)).order_by(report_shares.c.shared_at.desc())).mappings().first()


def valid_share(db: Session, token: str) -> bool:
    return db.execute(select(report_shares.c.share_token).where(report_shares.c.share_token == token, report_shares.c.revoked_at.is_(None))).first() is not None


def share_report(db: Session, user) -> dict:
    existing = active_share(db)
    if existing:
        return {"shareToken": existing["share_token"], "sharedAt": _iso(existing["shared_at"])}
    token, now = secrets.token_urlsafe(32), utcnow()
    db.execute(insert(report_shares).values(share_token=token, shared_at=now, created_by_oid=user.oid, created_by_email=user.email))
    db.commit()
    return {"shareToken": token, "sharedAt": _iso(now)}


def unshare_report(db: Session):
    db.execute(update(report_shares).where(report_shares.c.revoked_at.is_(None)).values(revoked_at=utcnow()))
    db.commit()
