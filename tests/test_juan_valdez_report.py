"""Report boundaries, stale-source retention, sharing and durable team edits."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.database import get_db
from app.juan_valdez_entrypoint import app
from app import juan_valdez_report as report
from app.juan_valdez_report_models import ReportEntry, ReportSource, share_metadata
from app.models import utcnow
from app.windsor import WindsorError


@pytest.fixture()
def setup(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (ReportSource.__table__, ReportEntry.__table__):
        table.create(engine)
    share_metadata.create_all(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(report, "SessionLocal", sessions)
    monkeypatch.setattr(report, "today", lambda: date(2026, 12, 10))
    monkeypatch.setattr(report, "start_refresh", lambda *a, **kw: False)
    def db():
        with sessions() as session:
            yield session
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(update={"allowed_roles": "Planners,admin", "auth_disabled": True})
    yield sessions, TestClient(app)
    app.dependency_overrides.clear()
    engine.dispose()


def seed(sessions):
    with sessions() as db:
        for name, (key, args) in report.queries(report.default_periods()).items():
            db.add(ReportSource(key=key, dataset=name, args=args, rows=[], updated_at=utcnow(), checked_at=utcnow()))
        db.commit()


def test_queries_pin_accounts_fields_and_separate_weekly_reach(setup):
    work = report.queries(report.default_periods())
    assert len(work) == 24
    assert work["meta_diario"][1]["accounts"] == ["301009121185984"]
    assert work["dv360_diario"][1]["accounts"] == ["702491183"]
    assert work["alc_meta_a"][1]["date_from"] == "2026-11-30"
    assert work["alc_meta_a"][0] != work["alc_meta_b"][0]
    assert "date" not in work["alc_meta_a"][1]["fields"]
    assert "biddable_app_install_conversions" in work["google_diario"][1]["fields"]
    # Delivery with zero spend must survive the upstream query, not just the UI.
    for dataset in ("meta_diario", "tiktok_diario", "google_diario", "google_grupos"):
        assert not work[dataset][1].get("filters")


def test_failed_source_keeps_last_valid_cut(setup, monkeypatch):
    sessions, _ = setup
    name = "meta_diario"
    key, args = report.queries(report.default_periods())[name]
    monkeypatch.setattr(report, "_fetch", lambda *_: [{"spend": 42}])
    report.refresh_source(get_settings(), name, key, args)
    def broken(*_):
        raise WindsorError("secret upstream body")
    monkeypatch.setattr(report, "_fetch", broken)
    report.refresh_source(get_settings(), name, key, args, force=True)
    with sessions() as db:
        row = db.get(ReportSource, key)
        assert row.rows == [{"spend": 42}] and row.failed
        data = report.read_report(db, get_settings())
        assert data["datasets"][name]["isStale"]
        assert data["sourceWarnings"][0]["hasBackup"]
        assert "secret upstream" not in str(data)


def test_no_prior_data_and_valid_empty_are_different(setup, monkeypatch):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_diario"]
    monkeypatch.setattr(report, "_fetch", lambda *_: [])
    report.refresh_source(get_settings(), "meta_diario", key, args)
    with sessions() as db:
        data = report.read_report(db, get_settings())
        assert data["datasets"]["meta_diario"]["status"] == "ok"
        assert data["datasets"]["meta_diario"]["data"] == []
        assert data["datasets"]["tiktok_diario"]["status"] == "loading"


def test_fresh_sources_are_served_without_upstream_call(setup, monkeypatch):
    sessions, _ = setup
    seed(sessions)
    monkeypatch.setattr(report, "_fetch", lambda *_: pytest.fail("Unexpected upstream call"))
    key, args = report.queries(report.default_periods())["meta_diario"]
    report.refresh_source(get_settings(), "meta_diario", key, args)
    with sessions() as db:
        assert report.read_report(db, get_settings())["isStale"] is False


def test_failed_source_retries_have_cooldown(setup):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_diario"]
    with sessions() as db:
        row = ReportSource(key=key, dataset="meta_diario", args=args, rows=None, failed=True, checked_at=utcnow())
        db.add(row); db.commit()
        assert not report._refresh_due(row, report.ReportOptions())
        row.checked_at = utcnow() - timedelta(minutes=6)
        assert report._refresh_due(row, report.ReportOptions())


@pytest.mark.parametrize("params", [
    {"a_desde": "2026-12-01"},
    {"a_desde": "2026-12-06", "a_hasta": "2026-12-01", "b_desde": "2026-11-23", "b_hasta": "2026-11-29"},
    {"a_desde": "2026-12-01", "a_hasta": "2027-01-01", "b_desde": "2026-11-23", "b_hasta": "2026-11-29"},
])
def test_invalid_periods_are_rejected(setup, params):
    _, client = setup
    assert client.get("/api/juan-valdez/report", headers={"Authorization": "Bearer local-dev-admin"}, params=params).status_code == 422


def test_login_required_and_public_link_revocation(setup):
    sessions, client = setup
    seed(sessions)
    assert client.get("/api/juan-valdez/report").status_code == 401
    headers = {"Authorization": "Bearer local-dev-admin"}
    shared = client.post("/api/juan-valdez/report/share", headers=headers).json()
    url = "/api/public/juan-valdez/" + shared["shareToken"] + "/report"
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert not response.json().get("shareToken")
    assert client.post("/api/juan-valdez/report/entries", json={"kind": "notes", "payload": {"ref": "x"}}).status_code == 401
    assert client.delete("/api/juan-valdez/report/share", headers=headers).status_code == 204
    assert client.get(url).status_code == 404


def test_notes_are_shared_between_sessions_and_public_has_no_actor_email(setup):
    sessions, client = setup
    seed(sessions)
    headers = {"Authorization": "Bearer local-dev-admin"}
    entry = {"kind": "notes", "payload": {"ref": "change-1", "motivo": "Reducir CPV", "conclusion": "Seguimiento"}}
    assert client.post("/api/juan-valdez/report/entries", headers=headers, json=entry).status_code == 201
    with sessions() as db:
        assert db.scalars(select(ReportEntry)).one().payload["motivo"] == "Reducir CPV"
        key, _ = report.queries(report.default_periods())["google_cambios"]
        db.get(ReportSource, key).rows = [{"change_event_user_email": "private@example.test", "change_event_campaign": "123"}]
        db.commit()
        payload = report.read_report(db, get_settings(), public=True)
        assert payload["entries"]["notes"][0]["ref"] == "change-1"
        assert "private@example.test" not in str(payload)


def test_record_validation_rejects_unexpected_fields(setup):
    _, client = setup
    result = client.post("/api/juan-valdez/report/entries", headers={"Authorization": "Bearer local-dev-admin"},
                         json={"kind": "notes", "payload": {"ref": "x", "api_key": "bad"}})
    assert result.status_code == 422
