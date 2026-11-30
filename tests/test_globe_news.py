"""Legacy news layers: stable identities, placement, age and independent retention."""
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

SCRIPT = Path(__file__).parents[1] / 'scripts/fetch_globe_events.py'
spec = importlib.util.spec_from_file_location('globe_news', SCRIPT)
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
NOW = datetime(2026, 11, 30, 18, tzinfo=timezone.utc)


def item(title='Paris data breach', date='Mon, 30 Nov 2026 17:00:00 GMT', link='https://example.org/news', description='A news report'):
    return f'<item><title>{escape(title)}</title><pubDate>{date}</pubDate><link>{escape(link)}</link><description>{escape(description)}</description></item>'


def feed(*items):
    return '<rss><channel>' + ''.join(items) + '</channel></rss>'


def test_identity_is_stable_across_processes_and_publishers():
    command = [sys.executable, '-c', f"import runpy; g=runpy.run_path({str(SCRIPT)!r}); print(g['news_id']('cyber', 'Paris Data Breach!'))"]
    ids = [subprocess.check_output(command, env=dict(os.environ, PYTHONHASHSEED=seed), text=True).strip() for seed in ('1', '2')]
    assert ids[0] == ids[1] == g.news_id('cyber', 'paris data breach')
    assert ids[0] != g.news_id('outage', 'Paris Data Breach')


def test_gazetteer_port_boundaries_longest_and_ambiguity():
    assert len(g.GAZETTEER) > 200
    assert g.geocode_news('New York, United States bank outage')[0] == 'united states'
    assert g.geocode_news('New York bank outage')[0] == 'new york'
    assert g.geocode_news('Banking malware, UK: breach')[0] == 'uk'
    assert g.geocode_news('Georgia breach') is None
    assert g.geocode_news('Roman malware') is None  # not Rome/Oman
    assert g.geocode_news('Indiana breach')[0] == 'indiana'  # not India
    assert all(g.location(lon, lat) for lat, lon in g.GAZETTEER.values())


def test_news_filters_placement_and_per_feed_dedup(monkeypatch):
    monkeypatch.setattr(g, 'get_text', lambda *args: feed(
        item(), item(title='Paris data breach!'), item(title='No location malware'),
        item(title='Paris recipe tips'), item(title='London hack', date='bad'),
        item(title='Berlin hack', date='Mon, 30 Nov 2026 19:00:00 GMT'),
        item(title='Tokyo hack', date='Sun, 22 Nov 2026 17:00:00 GMT'),
        item(title='Rome hack', link='javascript:alert(1)'),
        item(title='No named place', description='Paris malware')))
    rows = g.rss_news('hackernews', 'https://feed', 'cyber', now=NOW)
    assert len(rows) == 1
    assert rows[0]['lat'] == 48.86 and rows[0]['lon'] == 2.35
    assert rows[0]['location_method'] == 'headline_gazetteer'
    assert rows[0]['time'] == '2026-11-30T17:00:00+00:00'
    assert 'not a confirmed active incident' in rows[0]['summary']
    # BBC general news needs a headline place, but not a cyber keyword.
    rows = g.rss_news('bbc', 'https://feed', 'world_news', now=NOW)
    assert {row['title'] for row in rows} == {'Paris data breach', 'Paris recipe tips'}


def test_bank_reports_have_48h_window_and_explicit_hq(monkeypatch):
    monkeypatch.setattr(g, 'get_text', lambda *args: feed(
        item(title='Chase down after network outage'),
        item(title='Chase outage old', date='Sat, 28 Nov 2026 17:00:00 GMT'),
        item(title='Chase shares fall'), item(title='Chase down', date='bad')))
    bank = g.BANK_SOURCES['bank_chase']
    rows = g.rss_news('bank_chase', 'https://feed', 'outage', bank=bank, now=NOW)
    assert len(rows) == 1
    assert rows[0]['category'] == 'outage'
    assert (rows[0]['lat'], rows[0]['lon']) == bank[2:]
    assert rows[0]['place'] == 'Chase'
    assert 'institution HQ; not outage extent' in rows[0]['summary']


@pytest.mark.parametrize('raw', ['garbage', '<html/>', '<rss/>', '<!DOCTYPE rss><rss><channel/></rss>', '<!ENTITY x "hi"><rss><channel/></rss>'])
def test_invalid_feed_is_failure_not_successful_empty(monkeypatch, raw):
    monkeypatch.setattr(g, 'get_text', lambda *args: raw)
    with pytest.raises((ValueError, g.ET.ParseError)):
        g.rss_news('bbc', 'https://feed', 'world_news', now=NOW)


def test_all_news_loaders_use_shared_fetch_and_bank_query_window(monkeypatch):
    calls = []
    monkeypatch.setattr(g, 'rss_news', lambda *a, **kw: calls.append((a, kw)) or [])
    loaders = g.news_loaders()
    assert len(loaders) == 16
    for loader in loaders.values():
        loader()
    assert {args[0] for args, kw in calls} == set(g.SOURCES) - {'usgs', 'usgs_world', 'gdacs', 'ndbc', 'cpc', 'nws', 'wfigs'}
    for args, kw in calls:
        if args[0].startswith('bank_'):
            from urllib.parse import parse_qs, urlsplit
            assert parse_qs(urlsplit(args[1]).query)['q'][0].endswith(' when:2d')
            assert kw['bank'] == g.BANK_SOURCES[args[0]]


def test_bank_failure_does_not_clear_other_bank_or_duplicate_next_run(tmp_path, monkeypatch):
    path = tmp_path / 'snapshot.json'
    monkeypatch.setattr(g, 'get_text', lambda *args: feed(item(title='Chase network outage')))
    chase = g.rss_news('bank_chase', 'https://feed', 'outage', bank=g.BANK_SOURCES['bank_chase'], now=NOW)
    loaders = {'bank_chase': lambda: chase, 'bank_zelle': lambda: []}
    assert g.refresh(path, loaders)
    assert g.refresh(path, loaders)
    assert json.loads(path.read_text())['events'] == chase
    before_failure = json.loads(path.read_text())
    def fail():
        raise TimeoutError()
    assert not g.refresh(path, dict(loaders, bank_chase=fail))
    data = json.loads(path.read_text())
    assert data['events'] == chase
    assert data['sources']['bank_chase']['fetched_at'] == before_failure['sources']['bank_chase']['fetched_at']
    assert data['sources']['bank_chase']['error'] == 'TimeoutError'
    assert data['sources']['bank_zelle']['error'] is None
    assert g.refresh(path, {k: lambda: [] for k in loaders})
    assert json.loads(path.read_text())['events'] == []


@pytest.mark.parametrize(('title', 'bank', 'expected'), [
    ('Chase network outage', 'bank_chase', True),
    ('Chase app is down', 'bank_chase', True),
    ('HSBC app is down', 'bank_chase', False),
    ('Chase shares down 4%', 'bank_chase', False),
    ('Chase shuts down branch', 'bank_chase', False),
    ('Capital One stadium shuts down', 'bank_capital_one', False),
    ('United Fidelity Bank shut down', 'bank_fidelity', False),
    ('Fidelity app not working', 'bank_fidelity', True),
    ('U.S. Bank app outage', 'bank_us_bank', True),
    ('Citi payments unavailable', 'bank_citibank', True),
])
def test_outage_search_results_require_institution_and_service_context(title, bank, expected):
    assert g.outage_report(title, g.BANK_SOURCES[bank]) == expected
