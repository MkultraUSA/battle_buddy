"""Snapshot failure semantics and provider filtering without network calls."""
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('globe_fetcher', Path(__file__).parents[1] / 'scripts/fetch_globe_events.py')
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


def test_partial_failure_retains_source_time_and_events_then_recovers(tmp_path):
    path = tmp_path / 'data/globe-events.json'
    old_event = dict(id='old', source='nws')
    path.parent.mkdir()
    path.write_text(json.dumps(dict(events=[old_event], sources={'nws': {'fetched_at': '2020-01-01T00:00:00Z'}})))
    def fail():
        raise TimeoutError('upstream failed')
    assert not g.refresh(path, {'usgs': lambda: [], 'nws': fail, 'wfigs': lambda: []})
    data = json.loads(path.read_text())
    assert data['events'] == [old_event]
    assert data['sources']['nws']['fetched_at'] == '2020-01-01T00:00:00Z'
    assert data['sources']['nws']['error'] == 'TimeoutError'
    assert data['sources']['usgs']['fetched_at']
    assert g.refresh(path, {key: lambda: [] for key in g.SOURCES})
    assert json.loads(path.read_text())['events'] == []
    assert json.loads(path.read_text())['sources']['nws']['error'] is None


def test_total_outage_preserves_exact_file_and_no_empty_first_file(tmp_path):
    path = tmp_path / 'globe-events.json'
    def fail():
        raise ValueError()
    loaders = {key: fail for key in g.SOURCES}
    assert not g.refresh(path, loaders)
    assert not path.exists()
    original = b'{"events": [], "sources": {}}\n'
    path.write_bytes(original)
    assert not g.refresh(path, loaders)
    assert path.read_bytes() == original


def test_failed_atomic_replace_leaves_previous_bytes(tmp_path, monkeypatch):
    path = tmp_path / 'globe-events.json'
    original = b'{"events": [], "sources": {}}'
    path.write_bytes(original)
    def fail(*args):
        raise OSError()
    monkeypatch.setattr(g.os, 'replace', fail)
    with pytest.raises(OSError):
        g.refresh(path, {key: lambda: [] for key in g.SOURCES})
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_usgs_bounds_dedup_and_magnitude(monkeypatch):
    def quake(key, lon, lat):
        return dict(id=key, geometry={'coordinates': [lon, lat, 0]}, properties=dict(mag=4.2, time=1000, title=key, url='https://earthquake.usgs.gov'))
    monkeypatch.setattr(g, 'get_json', lambda url: {'features': [quake('ca', -120, 37), quake('outside', -90, 30)]})
    events = g.earthquakes()
    assert len(events) == 1
    assert events[0]['magnitude'] == 4.2
    assert events[0]['time'].startswith('1970-01-01T00:00:01')


def test_nws_categories_and_null_geometry_zone_fallback(monkeypatch):
    geometry = {'type': 'Polygon', 'coordinates': [[[-120, 36], [-118, 36], [-118, 38], [-120, 36]]]}
    names = ['High Surf Advisory', 'Flash Flood Warning', 'Winter Storm Warning', 'Red Flag Warning', 'Extreme Heat Warning', 'High Wind Warning']
    rows = [dict(id='https://api.weather.gov/alerts/' + str(i), geometry=None, properties=dict(event=name, status='Actual', affectedZones=['https://api.weather.gov/zones/forecast/CAZ001'], sent='2026-11-30T10:00:00Z')) for i, name in enumerate(names)]
    calls = []
    def get(url):
        calls.append(url)
        return {'features': rows} if url == g.NWS else {'geometry': geometry}
    monkeypatch.setattr(g, 'get_json', get)
    events = g.weather()
    assert [e['category'] for e in events] == ['wave', 'flood', 'winter', 'fire_weather', 'heat', 'wind']
    assert all(e['lon'] == -119 and e['lat'] == 37 for e in events)
    assert len(calls) == 2  # shared zone fetched once per run
    rows[0]['properties']['affectedZones'] = ['https://example.com/zone']
    with pytest.raises(ValueError):
        g.weather()


def test_wfigs_filtered_query_and_pagination(monkeypatch):
    calls = []
    def get(url):
        calls.append(url)
        return dict(features=[dict(geometry={'coordinates': [-120, 37]}, properties=dict(OBJECTID=len(calls), IncidentName='CA fire'))], exceededTransferLimit=len(calls) == 1)
    monkeypatch.setattr(g, 'get_json', get)
    assert len(g.fires()) == 2
    from urllib.parse import parse_qs, urlsplit
    params = parse_qs(urlsplit(calls[1]).query)
    assert params['resultOffset'] == ['1']
    assert "POOState = 'US-CA'" in params['where'][0]
    assert "IncidentTypeCategory = 'WF'" in params['where'][0]


def test_missing_feature_list_is_failure():
    with pytest.raises(ValueError):
        g.features({'error': {}})
