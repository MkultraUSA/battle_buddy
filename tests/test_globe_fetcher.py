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


NDBC_HEADER = '#STN LAT LON YYYY MM DD hh mm WVHT\n#text deg deg yr mo day hr mn m\n'


def test_ndbc_units_bounds_missing_age_threshold_and_dedup(monkeypatch):
    from datetime import datetime, timezone
    now = datetime(2026, 11, 30, 16, tzinfo=timezone.utc)
    rows = [
        '46026 37.8 -122.8 2026 11 30 15 50 4.0',
        '46026 37.8 -122.8 2026 11 30 15 00 1.0',  # older duplicate
        '46042 36.8 -122.4 2026 11 30 15 30 3.6576',  # exactly 12 ft
        '46011 35.0 -121.0 2026 11 30 15 00 MM',
        '46015 42.8 -124.8 2026 11 30 15 00 5.0',  # Oregon
        '99991 30.0 -118.0 2026 11 30 15 00 5.0',  # Baja
        '99992 35.0 -121.0 2026 11 30 12 00 5.0',  # old
        '99993 35.0 -121.0 2026 11 30 17 00 5.0',  # future
    ]
    monkeypatch.setattr(g, 'get_text', lambda url: NDBC_HEADER + '\n'.join(rows))
    events = g.waves(now)
    assert len(events) == 2
    assert events[0]['wave_height_ft'] == 13.12
    assert events[0]['category'] == 'buoy_high'
    assert events[0]['high_surf'] is True
    assert events[1]['category'] == 'buoy'
    assert events[1]['high_surf'] is False
    assert events[0]['time'] == '2026-11-30T15:50:00+00:00'
    assert events[0]['url'].endswith('station=46026')


@pytest.mark.parametrize('body', ['<html>unavailable</html>', NDBC_HEADER,
    NDBC_HEADER + '46026 37.8 -122.8 2026 11 30 15 00',
    NDBC_HEADER + '46026 37.8 -122.8 2026 11 30 15 00 nan',
    NDBC_HEADER + '46026 37.8 -122.8 2026 11 30 15 00 99'])
def test_ndbc_invalid_feeds_fail(monkeypatch, body):
    monkeypatch.setattr(g, 'get_text', lambda url: body)
    with pytest.raises(ValueError):
        g.waves()


@pytest.mark.parametrize('status', ['El Ni&ntilde;o Advisory', 'La Niña Watch', 'Not Active',
    'La Niña Advisory / El Niño Watch'])
def test_enso_extracts_only_alert_status(monkeypatch, status):
    body = '<p>ENSO Alert System Status: </font><a><span>' + status + '</span></a></p><p>Synopsis: climate prose</p>'
    monkeypatch.setattr(g, 'get_text', lambda url: body)
    result = g.enso()
    from html import unescape
    assert result == {'status': unescape(status), 'url': g.CPC}


@pytest.mark.parametrize('body', ['<html>maintenance</html>', 'ENSO Alert System Status: Unknown Synopsis: test'])
def test_enso_invalid_response_fails(monkeypatch, body):
    monkeypatch.setattr(g, 'get_text', lambda url: body)
    with pytest.raises(ValueError):
        g.enso()


def test_noaa_partial_failure_retains_metadata_and_recovers(tmp_path):
    path = tmp_path / 'events.json'
    old = dict(id='ndbc:46026', source='ndbc', time='2026-11-30T15:00:00Z')
    prior = dict(events=[old], sources={
        'ndbc': {'fetched_at': '2026-11-30T15:01:00Z'},
        'cpc': {'status': 'La Niña Watch', 'url': g.CPC, 'fetched_at': '2026-11-30T15:02:00Z'}})
    path.write_text(json.dumps(prior))
    def fail():
        raise TimeoutError()
    assert not g.refresh(path, {'usgs': lambda: [], 'ndbc': fail, 'cpc': fail})
    data = json.loads(path.read_text())
    assert data['events'] == [old]
    for key in ('ndbc', 'cpc'):
        assert data['sources'][key]['fetched_at'] == prior['sources'][key]['fetched_at']
        assert data['sources'][key]['error'] == 'TimeoutError'
    assert data['sources']['cpc']['status'] == 'La Niña Watch'
    assert g.refresh(path, {'ndbc': lambda: [], 'cpc': lambda: {'status': 'Not Active', 'url': g.CPC}})
    data = json.loads(path.read_text())
    assert data['events'] == []
    assert data['sources']['cpc']['status'] == 'Not Active'
    assert data['sources']['cpc']['error'] is None
    assert data['sources']['cpc']['fetched_at'] != prior['sources']['cpc']['fetched_at']


def test_noaa_total_outage_preserves_snapshot(tmp_path):
    path = tmp_path / 'events.json'
    original = b'{"events": [], "sources": {"cpc": {"status": "Not Active"}}}'
    path.write_bytes(original)
    def fail():
        raise TimeoutError()
    assert not g.refresh(path, {'ndbc': fail, 'cpc': fail})
    assert path.read_bytes() == original


def test_shared_transport_timeout_accept_and_size_limit(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            assert limit == 20_000_001
            return b'x' * 20_000_001
    def open_request(request, timeout):
        assert timeout == 15
        assert request.get_header('User-agent') == g.USER_AGENT
        assert 'text/plain' in request.get_header('Accept')
        return Response()
    monkeypatch.setattr(g.urllib.request, 'urlopen', open_request)
    with pytest.raises(ValueError, match='size limit'):
        g.get_text(g.NDBC)


def test_world_usgs_feeds_global_and_id_dedup(monkeypatch):
    calls = []
    def get(url):
        calls.append(url)
        return {'features': [dict(id='global', geometry={'coordinates': [140, -5]},
            properties=dict(mag=6.1, time=1000, title='World quake'))]}
    monkeypatch.setattr(g, 'get_json', get)
    rows = g.world_earthquakes()
    assert len(rows) == 1 and rows[0]['source'] == 'usgs_world'
    assert rows[0]['magnitude'] == 6.1 and rows[0]['lon'] == 140
    assert calls == [g.USGS + x + '.geojson' for x in ('significant_week', '4.5_day')]


def gdacs_item(kind='EQ', event_id='1', alert='Red', current='true', modified='Mon, 30 Nov 2026 15:00:00 GMT'):
    return f'''<item><title>Test {kind}</title><description>Report</description><link>https://www.gdacs.org/report</link>
      <g:eventtype>{kind}</g:eventtype><g:eventid>{event_id}</g:eventid><g:iscurrent>{current}</g:iscurrent>
      <g:alertlevel>{alert}</g:alertlevel><g:fromdate>Mon, 30 Nov 2026 14:00:00 GMT</g:fromdate>
      <g:datemodified>{modified}</g:datemodified><geo:Point><geo:lat>16</geo:lat><geo:long>-93</geo:long></geo:Point>
      <g:severity value="6.8" unit="M"/></item>'''


def gdacs_rss(items):
    return '<rss xmlns:g="http://www.gdacs.org" xmlns:geo="http://www.w3.org/2003/01/geo/wgs84_pos#"><channel>' + items + '</channel></rss>'


def test_gdacs_all_six_types_current_alerts_and_newest_episode(monkeypatch):
    body = gdacs_rss(''.join(gdacs_item(k, k, alert=a) for k, a in
        [('EQ', 'Red'), ('TC', 'Orange'), ('FL', 'Green'), ('VO', 'Red'), ('DR', 'Orange'), ('WF', 'Green')]) +
        gdacs_item('EQ', 'old', current='false') + gdacs_item('XX', 'unknown') +
        gdacs_item('EQ', 'EQ', alert='Green', modified='Mon, 30 Nov 2026 13:00:00 GMT'))
    monkeypatch.setattr(g, 'get_text', lambda *args: body)
    rows = g.gdacs()
    assert len(rows) == 6
    assert [e['category'] for e in rows] == ['quake', 'cyclone', 'flood', 'volcano', 'drought', 'fire']
    assert rows[0]['alert_level'] == 'red' and rows[0]['magnitude'] == 6.8
    assert rows[0]['time'] == '2026-11-30T14:00:00+00:00'
    assert rows[1]['magnitude'] is None


@pytest.mark.parametrize('body', ['<html/>', '<rss><channel>', '<!DOCTYPE rss><rss><channel/></rss>',
    gdacs_rss(gdacs_item(alert='unknown')), gdacs_rss(gdacs_item().replace('<geo:lat>16', '<geo:lat>nan'))])
def test_invalid_gdacs_response_fails(monkeypatch, body):
    monkeypatch.setattr(g, 'get_text', lambda *args: body)
    with pytest.raises((ValueError, g.ET.ParseError)):
        g.gdacs()


@pytest.mark.parametrize('lon,lat,time,mag,duplicate', [
    (-93.1,16.1,'2026-11-30T14:01:00Z',6.9,True),
    (-80,16,'2026-11-30T14:01:00Z',6.8,False),
    (-93,16,'2026-11-30T15:00:00Z',6.8,False),
    (-93,16,'2026-11-30T14:00:00Z',4,False),
    (179.9,16,'2026-11-30T14:00:00Z',6.8,True)])
def test_quake_dedup_time_distance_magnitude_and_dateline(lon,lat,time,mag,duplicate):
    gd = dict(id='gdacs:EQ:1', source='gdacs', category='quake', lon=-179.9 if lon==179.9 else -93,
              lat=16, time='2026-11-30T14:00:00Z', magnitude=6.8)
    us = dict(id='usgs:1', source='usgs_world', category='quake', lon=lon, lat=lat, time=time, magnitude=mag)
    assert len(g.mark_quake_duplicates([gd,us])) == 2  # retain independent source data
    assert ('duplicate_of' in gd) is duplicate
    g.mark_quake_duplicates([gd])
    assert 'duplicate_of' not in gd


def test_world_partial_failure_keeps_both_sources_and_fetch_times(tmp_path):
    path = tmp_path / 'world.json'
    original = {'events': [dict(id=k, source=k) for k in ('usgs_world','gdacs')],
        'sources': {k: {'fetched_at': '2020-01-01T00:00:00Z'} for k in ('usgs_world','gdacs')}}
    path.write_text(json.dumps(original))
    def fail():
        raise TimeoutError()
    assert not g.refresh(path, {'usgs': lambda: [], 'usgs_world': fail, 'gdacs': fail})
    result = json.loads(path.read_text())
    assert result['events'] == original['events']
    for key in ('usgs_world','gdacs'):
        assert result['sources'][key]['fetched_at'] == original['sources'][key]['fetched_at']
        assert result['sources'][key]['error'] == 'TimeoutError'
    assert g.refresh(path, {'usgs_world': lambda: [], 'gdacs': lambda: []})
    assert json.loads(path.read_text())['events'] == []
