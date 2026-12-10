"""Report boundaries, stale-source retention, sharing and durable team edits."""
from datetime import date, timedelta
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.database import get_db
from app.juan_valdez_entrypoint import app
from app import juan_valdez_report as report
from app.juan_valdez_report_models import ReportEntry, ReportSource, ReportWeeklyAnalysis, share_metadata
from app.models import utcnow
from app.windsor import WindsorError


@pytest.fixture()
def setup(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (ReportSource.__table__, ReportEntry.__table__, ReportWeeklyAnalysis.__table__):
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


def test_unexpected_empty_history_keeps_the_last_valid_data_and_date(setup, monkeypatch):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_diario"]
    monkeypatch.setattr(report, "_fetch", lambda *_: [{"campaign_id": "a", "spend": 42}])
    report.refresh_source(get_settings(), "meta_diario", key, args)
    with sessions() as db:
        original_time = db.get(ReportSource, key).updated_at
    monkeypatch.setattr(report, "_fetch", lambda *_: [])
    report.refresh_source(get_settings(), "meta_diario", key, args, force=True)
    with sessions() as db:
        row = db.get(ReportSource, key)
        assert row.failed and row.rows[0]["spend"] == 42
        assert row.updated_at == original_time
        warning = report.read_report_status(db, get_settings())["sourceWarnings"][0]
        assert warning["source"] == "meta_diario" and warning["hasBackup"]


def test_expired_rolling_activity_can_legitimately_become_empty(setup, monkeypatch):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_cambios"]
    monkeypatch.setattr(report, "_fetch", lambda *_: [{"activity_date_time": "2026-10-26"}])
    report.refresh_source(get_settings(), "meta_cambios", key, args)
    monkeypatch.setattr(report, "_fetch", lambda *_: [])
    report.refresh_source(get_settings(), "meta_cambios", key, args, force=True)
    with sessions() as db:
        row = db.get(ReportSource, key)
        assert row.rows == [] and not row.failed


def test_partial_upstream_history_does_not_erase_old_campaign_days(setup, monkeypatch):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_diario"]
    original = [{"date": "2026-10-01", "campaign_id": "a", "spend": 42},
                {"date": "2026-12-10", "campaign_id": "a", "spend": 10}]
    monkeypatch.setattr(report, "_fetch", lambda *_: original)
    report.refresh_source(get_settings(), "meta_diario", key, args)
    monkeypatch.setattr(report, "_fetch", lambda *_: original[1:])
    report.refresh_source(get_settings(), "meta_diario", key, args, force=True)
    with sessions() as db:
        row = db.get(ReportSource, key)
        assert row.rows == original and row.failed


def test_recent_attribution_changes_are_allowed_when_old_history_is_complete(setup, monkeypatch):
    sessions, _ = setup
    key, args = report.queries(report.default_periods())["meta_diario"]
    original = [{"date": "2026-10-01", "campaign_id": "a", "spend": 42},
                {"date": "2026-12-10", "campaign_id": "a", "spend": 10}]
    monkeypatch.setattr(report, "_fetch", lambda *_: original)
    report.refresh_source(get_settings(), "meta_diario", key, args)
    monkeypatch.setattr(report, "_fetch", lambda *_: original[:1])
    report.refresh_source(get_settings(), "meta_diario", key, args, force=True)
    with sessions() as db:
        row = db.get(ReportSource, key)
        assert row.rows == original[:1] and not row.failed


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


def test_status_uses_the_same_revision_without_sending_campaign_rows(setup):
    sessions, client = setup
    seed(sessions)
    with sessions() as db:
        key, _ = report.queries(report.default_periods())["meta_diario"]
        db.get(ReportSource, key).rows = [{"campaign": "campaign-details-" * 200, "spend": 12}] * 60
        db.commit()
        full = report.read_report(db, get_settings())
        status = report.read_report_status(db, get_settings())
        assert status["revision"] == full["revision"]
        assert status["updatedAt"] == full["updatedAt"]
        assert not status["pending"] and not status["isStale"]
        assert "datasets" not in status and "entries" not in status
        assert len(json.dumps(status)) < len(json.dumps(full)) / 20
        previous = status["revision"]
        db.get(ReportSource, key).checked_at = utcnow() + timedelta(seconds=1)
        db.commit()
        assert report.read_report_status(db, get_settings())["revision"] != previous
    response = client.get("/api/juan-valdez/report", headers={"Authorization": "Bearer local-dev-admin", "Accept-Encoding": "gzip"})
    assert response.status_code == 200 and response.headers["Content-Encoding"] == "gzip"
    assert response.json()["datasets"]["meta_diario"]["data"][0]["spend"] == 12


def test_status_refreshes_a_cut_older_than_fifteen_minutes(setup, monkeypatch):
    sessions, _ = setup
    seed(sessions)
    requests = []
    monkeypatch.setattr(report, "start_refresh", lambda settings, periods: requests.append(periods) or True)
    with sessions() as db:
        key, _ = report.queries(report.default_periods())["meta_diario"]
        db.get(ReportSource, key).updated_at = utcnow() - timedelta(minutes=16)
        db.commit()
        status = report.read_report_status(db, get_settings())
        assert status["isStale"] and requests
        assert status["refreshIntervalSeconds"] == 900
        assert not status["pending"]  # The previous valid result remains available.


def test_status_requires_a_valid_public_link_and_detects_team_updates(setup):
    sessions, client = setup
    seed(sessions)
    headers = {"Authorization": "Bearer local-dev-admin"}
    assert client.get("/api/juan-valdez/report/status").status_code == 401
    shared = client.post("/api/juan-valdez/report/share", headers=headers).json()
    url = "/api/public/juan-valdez/" + shared["shareToken"] + "/report/status"
    first = client.get(url).json()
    assert "shareToken" not in first and "datasets" not in first
    assert client.post("/api/juan-valdez/report/entries", headers=headers,
                       json={"kind": "notes", "payload": {"ref": "a-new-note", "motivo": "Seguimiento"}}).status_code == 201
    assert client.get(url).json()["revision"] != first["revision"]
    assert client.delete("/api/juan-valdez/report/share", headers=headers).status_code == 204
    assert client.get(url).status_code == 404


def test_windsor_requests_revalidate_recent_data_at_the_supported_interval(setup, monkeypatch):
    requested = []
    class Client:
        def __init__(self, settings):
            pass
        def _get_rows(self, path, params):
            requested.append(params)
            return [{"date": "2026-12-10", "campaign_id": "a", "cost": 1}]
    monkeypatch.setattr(report, "WindsorClient", Client)
    _, args = report.queries(report.default_periods())["google_diario"]
    report._fetch(get_settings(), args)
    assert requested[0]["refresh_since"] == "3d"
    assert requested[0]["refresh_interval"] == "15min"


def test_change_history_includes_older_and_current_actions_without_model_readings(setup, monkeypatch):
    from app import juan_valdez_report_analysis as analysis
    sessions, client = setup
    seed(sessions)
    def forbidden(*args, **kwargs):
        pytest.fail('The factual report must not generate or retrieve model readings')
    monkeypatch.setattr(analysis, 'queue_analysis', forbidden)
    monkeypatch.setattr(analysis, 'weekly_payload', forbidden)
    with sessions() as db:
        key, _ = report.queries(report.default_periods())["meta_cambios"]
        db.get(ReportSource, key).rows = [
            {'activity_event_time': day + 'T15:00:00+0000', 'activity_event_type': 'create_campaign_group',
             'activity_object_type': 'CAMPAIGN_GROUP', 'activity_object_id': 'a',
             'activity_object_name': 'Actual campaign', 'activity_actor_name': 'private@example.test'}
            for day in ('2026-11-15', '2026-12-04', '2026-12-09')]
        db.add(ReportEntry(kind='optimizations', payload={'fecha': '2026-10-02', 'plataforma': 'Meta',
                                                        'accion': 'Cambio del equipo', 'categoria': 'Otro'}))
        # Previously saved AI results remain untouched but are not part of the response.
        db.add(ReportWeeklyAnalysis(week_start='2026-11-30', fingerprint='old',
                                   readings={'r': {'interpretation': 'Prior model reading'}}, generated_at=utcnow()))
        db.commit()
        full = report.read_report(db, get_settings())
        changes = full['optimizationChanges']
        assert (changes['defaultStart'], changes['defaultEnd']) == ('2026-11-30', '2026-12-06')
        assert changes['availableFrom'] == '2026-10-02' and changes['availableTo'] == '2026-12-10'
        assert {row['fecha'] for row in changes['records']} == {'2026-10-02', '2026-11-15', '2026-12-04', '2026-12-09'}
        assert len(full['weeklyOptimizations']['records']) == 1
        assert 'claude' not in json.dumps(changes).lower()
        assert 'Prior model reading' not in json.dumps(full)
        first_revision = full['revision']
        row = db.get(ReportWeeklyAnalysis, '2026-11-30')
        row.checked_at = utcnow() + timedelta(seconds=1)
        db.commit()
        assert report.read_report_status(db, get_settings())['revision'] == first_revision
    headers = {'Authorization': 'Bearer local-dev-admin'}
    shared = client.post('/api/juan-valdez/report/share', headers=headers).json()
    response = client.get('/api/public/juan-valdez/' + shared['shareToken'] + '/report')
    assert response.status_code == 200
    public = response.json()
    assert 'private@example.test' not in json.dumps(public)
    assert public['optimizationChanges'] == changes
    assert 'analysis' not in public['weeklyOptimizations']


def test_source_refresh_does_not_schedule_legacy_analysis(setup, monkeypatch):
    from app import juan_valdez_report_analysis as analysis
    refreshed = []
    monkeypatch.setattr(report, 'refresh_source', lambda settings, name, *args, **kwargs: refreshed.append(name))
    def forbidden(*args, **kwargs):
        pytest.fail('Windsor refresh must not schedule legacy model calls')
    monkeypatch.setattr(analysis, 'refresh_weekly_analysis', forbidden)
    report.refresh_report(get_settings())
    assert set(refreshed) == set(report.queries(report.default_periods()))


def test_summary_dates_change_only_summary_source_bundles(setup):
    defaults = report.default_periods()
    assert defaults['resumen_desde'] == '2026-10-01' and defaults['resumen_hasta'] == '2026-12-10'
    chosen = report.validate_periods({'resumen_desde': '2026-11-01', 'resumen_hasta': '2026-11-15'})
    assert {k: chosen[k] for k in report.DATE_KEYS} == {k: defaults[k] for k in report.DATE_KEYS}
    old, new = report.queries(defaults), report.queries(chosen)
    assert len(old) == len(new) == 24
    changed = {name for name in old if old[name][0] != new[name][0]}
    assert changed == report.SUMMARY_SOURCES
    for name in report.SUMMARY_SOURCES:
        assert new[name][1]['date_from'] == '2026-11-01' and new[name][1]['date_to'] == '2026-11-15'
    assert new['meta_diario'] == old['meta_diario'] and new['meta_cambios'] == old['meta_cambios']
    assert new['alc_meta_a'][1]['date_from'] == '2026-11-30'
    # A legacy request reuses the existing healthy default cache, including rolling source signatures.
    legacy = report.validate_periods({k: defaults[k] for k in report.DATE_KEYS})
    assert legacy == defaults and report.queries(legacy) == old
    assert 'date_to' not in old['alc_meta_t'][1]


@pytest.mark.parametrize('params', [
    {'resumen_desde': '2026-11-01'},
    {'resumen_hasta': '2026-11-15'},
    {'resumen_desde': '2026-11-15', 'resumen_hasta': '2026-11-01'},
    {'resumen_desde': '2026-09-30', 'resumen_hasta': '2026-11-15'},
    {'resumen_desde': '2026-11-01', 'resumen_hasta': '2026-12-11'},
])
def test_summary_dates_are_validated_in_get_status_and_refresh(setup, params):
    _, client = setup
    headers = {'Authorization': 'Bearer local-dev-admin'}
    for path in ('/api/juan-valdez/report', '/api/juan-valdez/report/status'):
        assert client.get(path, headers=headers, params=params).status_code == 422
    assert client.post('/api/juan-valdez/report/refresh', headers=headers, json=params).status_code == 422


def test_custom_summary_uses_own_cache_and_matches_public_private_status(setup, monkeypatch):
    sessions, client = setup
    seed(sessions)
    params = {'resumen_desde': '2026-11-01', 'resumen_hasta': '2026-11-15'}
    normalized = report.validate_periods(params)
    with sessions() as db:
        default_key, _ = report.queries(report.default_periods())['alc_meta_t']
        db.get(ReportSource, default_key).rows = [{'campaign_id': 'a', 'reach': 99999}]
        daily_key, _ = report.queries(report.default_periods())['meta_diario']
        db.get(ReportSource, daily_key).rows = [{'campaign_id': 'a', 'date': '2026-10-01', 'spend': 10}]
        db.commit()
        missing = report.read_report(db, get_settings(), normalized)
        assert missing['datasets']['alc_meta_t']['status'] == 'loading'
        assert missing['datasets']['alc_meta_t']['data'] == []  # Never leak default-range reach into a chosen range.
        assert missing['datasets']['meta_diario']['data'][0]['date'] == '2026-10-01'
        for name, (key, args) in report.queries(normalized).items():
            if name in report.SUMMARY_SOURCES:
                db.add(ReportSource(key=key, dataset=name, args=args, rows=[], updated_at=utcnow(), checked_at=utcnow()))
        db.commit()
        full = report.read_report(db, get_settings(), normalized)
        status = report.read_report_status(db, get_settings(), normalized)
        assert full['periods'] == status['periods'] == normalized
        assert full['revision'] == status['revision'] and not status['pending']
    headers = {'Authorization': 'Bearer local-dev-admin'}
    shared = client.post('/api/juan-valdez/report/share', headers=headers).json()
    base = '/api/public/juan-valdez/' + shared['shareToken'] + '/report'
    public, public_status = client.get(base, params=params), client.get(base + '/status', params=params)
    assert public.status_code == public_status.status_code == 200
    assert public.json()['periods'] == normalized
    assert public.json()['revision'] == public_status.json()['revision']
    refreshed = []
    monkeypatch.setattr('app.juan_valdez_report_router.start_refresh', lambda settings, dates, **kwargs: refreshed.append(dates) or True)
    result = client.post('/api/juan-valdez/report/refresh', headers=headers, json=normalized)
    assert result.status_code == 202 and refreshed == [normalized]
