from datetime import date, datetime
import json

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import juan_valdez_report_analysis as analysis
from app.juan_valdez_report_models import ReportWeeklyAnalysis

CID = '120250923573030629'


def budget(day='2026-12-04T15:00:00+0000'):
    return {'activity_event_time': day, 'activity_event_type': 'update_ad_set_budget',
            'activity_object_type': 'CAMPAIGN', 'activity_object_id': 'set-1',
            'activity_actor_name': 'private@example.test',
            'activity_extra_data': json.dumps({'old_value': {'old_value': 7500}, 'new_value': {'new_value': 11000, 'additional_value': 'Presupuesto total'}})}


def sources():
    return {'meta_cambios': [budget(), budget(), budget('2026-11-29T15:00:00+0000'), budget('2026-12-07T15:00:00+0000')],
            'meta_estructura': [{'campaign_id': CID, 'adset_id': 'set-1'}]}


def test_only_last_complete_week_and_real_action_groups_are_included():
    context, records, fingerprint = analysis.build_context(sources(), {'notes': [], 'optimizations': []}, date(2026, 12, 10))
    assert (context['weekStart'], context['weekEnd']) == ('2026-11-30', '2026-12-06')
    assert len(records) == 1 and records[0]['veces'] == 2
    assert records[0]['campaign_id'] == CID and '$75.00' in records[0]['detalle'] and '$110.00' in records[0]['detalle']
    assert 'presupuesto total' in records[0]['detalle']
    assert 'private@example.test' not in json.dumps(context)
    assert len(fingerprint) == 64
    assert analysis.week_bounds(date(2026, 12, 6)) == ('2026-11-23', '2026-11-29')
    assert analysis.week_bounds(date(2026, 12, 7)) == ('2026-11-30', '2026-12-06')
    assert analysis.week_bounds(date(2027, 1, 4)) == ('2026-12-28', '2027-01-03')


def test_week_boundaries_use_ecuador_even_when_meta_reports_utc():
    assert analysis.event_date('2026-11-30T02:00:00+0000') == '2026-11-29'
    assert analysis.event_date('2026-12-07T02:00:00+0000') == '2026-12-06'
    assert analysis.event_date('2026-12-04 17:22:02.447516') == '2026-12-04'
    context, records, _ = analysis.build_context({'meta_cambios': [budget('2026-12-07T02:00:00+0000')]}, {}, date(2026, 12, 10))
    assert records[0]['fecha'] == '2026-12-06'


def test_disabled_status_is_a_pause_and_platform_automatic_statuses_are_excluded():
    event = {**budget(), 'activity_event_type': 'update_ad_run_status', 'activity_extra_data': json.dumps({'old_value': 'Activo', 'new_value': 'Desactivado'})}
    records = analysis.collect_changes({'meta_cambios': [event, {**event, 'activity_actor_name': 'Meta'}]}, {}, '2026-11-30', '2026-12-06')
    assert len(records) == 1 and records[0]['accion'] == 'Anuncio pausado'


def test_effect_requires_three_observed_days_on_both_sides_and_only_matching_platform():
    data = sources(); data['meta_cambios'] = [budget()]
    data['meta_diario'] = [{'campaign_id': CID, 'date': f'2026-12-{n:02d}', 'spend': 10 if n < 4 else 5, 'impressions': 1000} for n in [1, 2, 3, 5, 6, 7]]
    data['google_diario'] = [{'campaign_id': CID, 'date': '2026-12-01', 'cost': 9000, 'impressions': 1}]
    context, _, _ = analysis.build_context(data, {}, date(2026, 12, 10))
    effect = context['records'][0]['observed']
    assert effect['comparable'] and effect['costDirection'] == 'baja' and effect['resultDirection'] == 'estable'
    data['meta_diario'] = data['meta_diario'][:-1]
    assert not analysis.build_context(data, {}, date(2026, 12, 10))[0]['records'][0]['observed']['comparable']


def test_claude_validation_rejects_missing_refs_unverified_figures_and_markup():
    good = {'entries': [{'ref': 'r', 'interpretation': 'Se observa un cambio de presupuesto.', 'followUp': 'Completar la observación.'}]}
    assert analysis.validate_readings(good, {'r'})['r']['interpretation']
    for bad in ({'entries': []}, {'entries': good['entries'] * 2}, {'entries': [{**good['entries'][0], 'ref': 'invented'}]},
                {'entries': [{**good['entries'][0], 'interpretation': 'Las ventas subieron 90%.'}]},
                {'entries': [{**good['entries'][0], 'followUp': '<script>bad</script>'}]}):
        with pytest.raises(ValueError): analysis.validate_readings(bad, {'r'})


def test_messages_api_uses_only_bounded_records_and_rejects_truncation():
    options = analysis.AnalysisOptions(_env_file=None, JV_AI_API_KEY=SecretStr('test-private-key'))
    context = {'records': [{'ref': 'r', 'accion': 'Cambio comprobado'}]}
    def handler(request):
        assert request.url.host == 'api.anthropic.com' and request.url.path == '/v1/messages'
        body = json.loads(request.content)
        assert 'tools' not in body and body['output_config']['format']['type'] == 'json_schema'
        assert 'test-private-key' not in json.dumps(body)
        return httpx.Response(200, json={'stop_reason': 'max_tokens', 'content': [{'type': 'text', 'text': '{}'}]})
    with pytest.raises(ValueError, match='incomplete'): analysis.call_claude(context, options, httpx.MockTransport(handler))


def test_failed_generation_retains_the_last_successful_analysis(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    ReportWeeklyAnalysis.__table__.create(engine); sessions = sessionmaker(engine)
    monkeypatch.setattr(analysis, 'SessionLocal', sessions)
    with sessions() as db:
        db.add(ReportWeeklyAnalysis(week_start='2026-11-30', fingerprint='valid', readings={'r': {'interpretation': 'Valid'}}, generated_at=datetime(2026, 12, 9)))
        db.commit()
    def fail(*args): raise ValueError('upstream private body')
    assert not analysis.save_analysis({'weekStart': '2026-11-30', 'records': [{'ref': 'r'}]}, 'new', fail)
    with sessions() as db:
        row = db.get(ReportWeeklyAnalysis, '2026-11-30')
        assert row.fingerprint == 'valid' and row.readings['r']['interpretation'] == 'Valid' and row.failed
    engine.dispose()


def test_change_history_coverage_uses_each_retained_source_cut_and_preserves_manual_records():
    from types import SimpleNamespace
    cached = {
        'meta_cambios': SimpleNamespace(rows=[budget('2026-11-05T15:00:00+0000')], updated_at=datetime(2026, 12, 9, 15), failed=True),
        'google_cambios': SimpleNamespace(rows=[], updated_at=datetime(2026, 12, 10, 15), failed=False),
    }
    entry = {'fecha': '2026-10-02', 'plataforma': 'Meta', 'accion': 'Cambio guardado', 'categoria': 'Otro', 'id': '1'}
    changes = analysis.changes_payload(cached, {'optimizations': [entry]}, date(2026, 12, 10))
    assert changes['availableFrom'] == '2026-10-02'
    assert changes['availableTo'] == '2026-12-10'
    assert changes['coverage'] == [
        {'platform': 'Meta', 'availableFrom': '2026-10-26', 'availableTo': '2026-12-09', 'status': 'backup'},
        {'platform': 'Google Ads', 'availableFrom': '2026-11-13', 'availableTo': '2026-12-10', 'status': 'ok'},
    ]
    assert {r['fecha'] for r in changes['records']} == {'2026-11-05', '2026-10-02'}
    assert not any('claude' in r for r in changes['records'])
