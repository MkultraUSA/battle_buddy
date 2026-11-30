#!/usr/bin/env python3
"""Scheduled, keyless California feeds. Mutable output must stay outside the web root."""
import argparse
import json
import math
import os
import tempfile
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = 'BattleBuddyGlobe/1.0 (https://battlebuddy.news; admin@libertas.mobi)'
USGS = 'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/'
NWS = 'https://api.weather.gov/alerts/active?area=CA'
FIRE = 'https://services3.arcgis.com/T4QMspbfLg3qTGWY/ArcGIS/rest/services/WFIGS_Incident_Locations_Current/FeatureServer/0'
SOURCES = ('usgs', 'nws', 'wfigs')


def get_json(url):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/geo+json, application/json'})
    with urllib.request.urlopen(request, timeout=15) as response:
        raw = response.read(20_000_001)
    if len(raw) > 20_000_000:
        raise ValueError('Feed exceeds size limit')
    data = json.loads(raw)
    if not isinstance(data, dict) or 'error' in data:
        raise ValueError('Invalid feed response')
    return data


def features(data):
    rows = data.get('features')
    if not isinstance(rows, list):
        raise ValueError('Missing feature collection')
    return rows


def iso(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat() if milliseconds is not None else None


def location(lon, lat):
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in (lon, lat)) and -180 <= lon <= 180 and -90 <= lat <= 90


def california(lon, lat):
    # Deliberately includes the offshore coast and border vicinity.
    return location(lon, lat) and -125 <= lon <= -114 and 32 <= lat <= 42.1


def earthquakes():
    events = {}
    for feed in ('all_day', 'significant_week'):
        for f in features(get_json(USGS + feed + '.geojson')):
            p = f['properties']
            lon, lat = f['geometry']['coordinates'][:2]
            if california(lon, lat):
                events[f['id']] = dict(id='usgs:' + f['id'], source='usgs', category='quake',
                    lat=lat, lon=lon, magnitude=p.get('mag'), title=p.get('title'),
                    summary='USGS earthquake; past day or significant past week.',
                    time=iso(p.get('time')), url=p.get('url'))
    return list(events.values())


def center(geometry):
    """Bounding-box center of supplied polygon (approximate, not hazard boundary)."""
    if not geometry:
        return None
    points = []
    def walk(coords):
        if len(coords) >= 2 and isinstance(coords[0], (int, float)):
            if location(*coords[:2]):
                points.append(coords[:2])
        else:
            for item in coords:
                walk(item)
    walk(geometry.get('coordinates', []))
    if not points:
        return None
    return ((min(p[0] for p in points) + max(p[0] for p in points)) / 2,
            (min(p[1] for p in points) + max(p[1] for p in points)) / 2)


def weather():
    events, zones = [], {}
    for f in features(get_json(NWS)):
        p = f['properties']
        name = p.get('event', '')
        lower = name.lower()
        if not any(t in lower for t in ('surf', 'coastal flood', 'tsunami', 'rip current', 'flood', 'storm', 'wind', 'red flag', 'fire weather', 'heat')):
            continue
        if p.get('status') != 'Actual' or p.get('messageType') == 'Cancel':
            continue
        pos = center(f.get('geometry'))
        if not pos:
            positions = []
            for url in p.get('affectedZones', []):
                if not url.startswith('https://api.weather.gov/zones/'):
                    raise ValueError('Unexpected zone URL')
                if url not in zones:
                    if len(zones) >= 120:
                        raise ValueError('Zone request limit exceeded')
                    zones[url] = center(get_json(url).get('geometry'))
                if zones[url]:
                    positions.append(zones[url])
            if positions:
                pos = (sum(x[0] for x in positions) / len(positions), sum(x[1] for x in positions) / len(positions))
        if not pos:
            raise ValueError('Alert has no usable geometry')
        category = ('wave' if any(t in lower for t in ('surf', 'coastal', 'tsunami', 'rip current')) else
                    'flood' if 'flood' in lower else 'fire_weather' if any(t in lower for t in ('red flag', 'fire weather')) else
                    'heat' if 'heat' in lower else 'winter' if 'winter' in lower or 'snow' in lower else 'wind')
        events.append(dict(id=f['id'], source='nws', category=category, lat=pos[1], lon=pos[0],
            title=p.get('headline') or name, summary=(p.get('description') or '') + '\nApproximate alert-area center; consult source for boundaries.',
            time=p.get('sent'), expires=p.get('expires'), url=p.get('@id') or f['id'], severity=p.get('severity')))
    return events


def fires():
    events, offset = [], 0
    while True:
        query = urllib.parse.urlencode(dict(f='geojson', where="POOState = 'US-CA' AND IncidentTypeCategory = 'WF' AND FireOutDateTime IS NULL",
            outFields='OBJECTID,IncidentName,IncidentSize,PercentContained,ModifiedOnDateTime_dt,FireDiscoveryDateTime,IrwinID',
            outSR=4326, resultOffset=offset, resultRecordCount=1000, orderByFields='OBJECTID'))
        data = get_json(FIRE + '/query?' + query)
        rows = features(data)
        for f in rows:
            p = f['properties']
            lon, lat = f['geometry']['coordinates'][:2]
            if not location(lon, lat):
                raise ValueError('Invalid fire coordinates')
            events.append(dict(id='wfigs:' + str(p['OBJECTID']), source='wfigs', category='fire', lon=lon, lat=lat,
                title=p.get('IncidentName') or 'Wildfire', summary=f"Reported acres: {p.get('IncidentSize')}; containment: {p.get('PercentContained')}%. Current WFIGS incident; reports can lag conditions.",
                time=iso(p.get('ModifiedOnDateTime_dt') or p.get('FireDiscoveryDateTime')),
                url=FIRE + '/' + str(p['OBJECTID'])))
        if not data.get('exceededTransferLimit') and not data.get('properties', {}).get('exceededTransferLimit'):
            return events
        if not rows or offset >= 10000:
            raise ValueError('Incomplete fire pagination')
        offset += len(rows)


def refresh(path, loaders=None):
    loaders = loaders or dict(usgs=earthquakes, nws=weather, wfigs=fires)
    previous = json.loads(path.read_text()) if path.exists() else {'events': [], 'sources': {}}
    now = datetime.now(timezone.utc).isoformat()
    events, sources, successes = [], {}, 0
    def load(item):
        key, loader = item
        try:
            return key, loader(), None
        except Exception as exc:
            # Never include a response body or credentials in logs/output.
            return key, None, type(exc).__name__
    with ThreadPoolExecutor(max_workers=3) as pool:
        for key, rows, error in pool.map(load, loaders.items()):
            if error:
                events.extend(e for e in previous['events'] if e['source'] == key)
                sources[key] = dict(previous.get('sources', {}).get(key, {}), error=error)
                print(key + ': failed (' + error + '); retaining prior source data')
            else:
                successes += 1
                events.extend(rows)
                sources[key] = dict(fetched_at=now, error=None, count=len(rows))
                print(key + ': ' + str(len(rows)) + ' events')
    if not successes:
        return False  # Keep last good bytes, including on total outage.
    payload = dict(updated=now, events=events, sources=sources, count=len(events))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
            temp = out.name
            json.dump(payload, out, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)
    return successes == len(loaders)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path(os.environ.get('GLOBE_EVENTS_PATH', '/var/lib/battlebuddy-globe/data/globe-events.json')))
    args = parser.parse_args()
    raise SystemExit(0 if refresh(args.output) else 1)
