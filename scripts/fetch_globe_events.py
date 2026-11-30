#!/usr/bin/env python3
"""Scheduled, keyless California and worldwide feeds. Mutable output must stay outside the web root."""
import argparse
import hashlib
import html
import json
import math
import os
import re
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

USER_AGENT = 'BattleBuddyGlobe/1.0 (https://battlebuddy.news; admin@libertas.mobi)'
USGS = 'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/'
NWS = 'https://api.weather.gov/alerts/active?area=CA'
FIRE = 'https://services3.arcgis.com/T4QMspbfLg3qTGWY/ArcGIS/rest/services/WFIGS_Incident_Locations_Current/FeatureServer/0'
NDBC = 'https://www.ndbc.noaa.gov/data/latest_obs/latest_obs.txt'
CPC = 'https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml'
GDACS = 'https://www.gdacs.org/xml/rss.xml'
SOURCES = ('usgs', 'nws', 'wfigs', 'ndbc', 'cpc', 'usgs_world', 'gdacs')
NEWS_FEEDS = {
    'hackernews': ('https://feeds.feedburner.com/TheHackersNews', 'cyber'),
    'bleeping': ('https://www.bleepingcomputer.com/feed/', 'cyber'),
    'bbc': ('https://feeds.bbci.co.uk/news/world/rss.xml', 'world_news'),
}
# Original bank/payment-rail queries and approximate institution HQ coordinates.
BANKS = [('Chase', '"Chase" bank (outage OR down OR "not working")', 40.752, -73.977),
 ('Bank of America', '"Bank of America" (outage OR down OR "not working")', 35.227, -80.843),
 ('Wells Fargo', '"Wells Fargo" (outage OR down OR "not working")', 37.795, -122.394),
 ('Citibank', '"Citi" (outage OR down OR "not working")', 40.721, -73.987),
 ('Capital One', '"Capital One" (outage OR down OR "not working")', 38.933, -77.184),
 ('US Bank', '"U.S. Bank" (outage OR down)', 44.978, -93.272),
 ('PNC', '"PNC" bank (outage OR down)', 40.441, -79.996),
 ('Truist', '"Truist" (outage OR down)', 35.225, -80.838),
 ('Charles Schwab', '"Charles Schwab" (outage OR down)', 33.003, -97.142),
 ('Fidelity', '"Fidelity" (outage OR down)', 42.28, -71.04),
 ('Zelle', '"Zelle" (outage OR down OR "not working")', 33.494, -111.926),
 ('PayPal', '"PayPal" (outage OR down OR "not working")', 37.354, -121.89),
 ('Cash App', '"Cash App" (outage OR down OR "not working")', 37.774, -122.41)]
BANK_SOURCES = {'bank_' + re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_'): (name, query, lat, lon)
                for name, query, lat, lon in BANKS}
SOURCES += tuple(NEWS_FEEDS) + tuple(BANK_SOURCES)
GAZETTEER = json.loads(Path(__file__).with_name('globe_gazetteer.json').read_text())
CYBER_WORDS = r'\b(?:hack(?:s|ed|ers|ing)?|breach(?:es|ed)?|ransomware|ddos|data leak|cyberattack|cyber attack|malware|zero.day)\b'


def plain_text(value):
    return ' '.join(html.unescape(re.sub(r'<[^>]*>', ' ', value or '')).split())


def geocode_news(text):
    """Ported gazetteer: whole-word, longest match; no invented fallback location."""
    matches = [(name, coords) for name, coords in GAZETTEER.items()
               if re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', text, re.I)]
    if not matches:
        return None
    name, (lat, lon) = max(matches, key=lambda pair: len(pair[0]))
    return name, lat, lon


def news_id(category, title):
    # Title identity intentionally crosses publishers/queries; source retention stays independent.
    normalized = ' '.join(re.findall(r'\w+', title.casefold()))
    return 'news:' + hashlib.sha1((category + ':' + normalized).encode()).hexdigest()


def outage_report(title, bank):
    """Google search is broad: require the named institution and service-outage wording."""
    name = bank[0]
    aliases = {'Citibank': r'citi(?:bank)?', 'US Bank': r'u\.?s\.? bank',
               'Fidelity': r'fidelity(?: investments)?'}
    if not re.search(r'\b' + aliases.get(name, re.escape(name)) + r'\b', title, re.I):
        return False
    if name == 'Fidelity' and re.search(r'\b(?:united fidelity|fidelity bank)\b', title, re.I):
        return False  # Those are different institutions, not the investment platform.
    if re.search(r'\b(?:outages?|not working|offline|unavailable|disruptions?)\b', title, re.I):
        return True
    # "Down" also describes stocks, sport and closures. Require service context.
    return bool(re.search(r'\bdown\b', title, re.I) and
                re.search(r'\b(?:app|website|online|login|payments?|network|systems?|services?)\b', title, re.I))


def rss_news(source, url, category, bank=None, now=None):
    raw = get_text(url, 'application/rss+xml, application/xml')
    if '<!DOCTYPE' in raw.upper() or '<!ENTITY' in raw.upper():
        raise ValueError('Unexpected XML declarations')
    root = ET.fromstring(raw)
    if root.tag != 'rss' or root.find('channel') is None:
        raise ValueError('Invalid news RSS')
    now = now or datetime.now(timezone.utc)
    events = {}
    for item in root.findall('./channel/item'):
        title = plain_text(item.findtext('title'))
        summary = plain_text(item.findtext('description'))[:1000]
        link = (item.findtext('link') or '').strip()
        if not title or urllib.parse.urlsplit(link).scheme not in ('http', 'https'):
            continue
        try:
            published = parsedate_to_datetime(item.findtext('pubDate', ''))
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            published = published.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
        age = (now - published).total_seconds()
        if age < -300 or age > (48 * 3600 if bank else 7 * 86400):
            continue
        if category == 'cyber' and not re.search(CYBER_WORDS, title + ' ' + summary, re.I):
            continue
        if bank:
            # Search matches are news reports, not measured network/service health.
            if not outage_report(title, bank):
                continue
            name, _, lat, lon = bank
            placement = name + ' institution HQ; not outage extent'
        else:
            # Headline location avoids placing a story from incidental boilerplate.
            pos = geocode_news(title)
            if not pos:
                continue
            name, lat, lon = pos
            placement = name + ' gazetteer center inferred from headline; may describe an actor rather than impact'
        key = news_id(category, title)
        event = dict(id=key, source=source, category=category, title=title,
                     summary=summary + '\nNews report; not a confirmed active incident. Approximate location: ' + placement + '.',
                     lat=lat, lon=lon, location_method='institution_hq' if bank else 'headline_gazetteer',
                     place=name, time=published.isoformat(), url=link)
        if key not in events or event['time'] > events[key]['time']:
            events[key] = event
    return list(events.values())


def news_loaders():
    loaders = {source: (lambda s=source, u=url, c=category: rss_news(s, u, c))
               for source, (url, category) in NEWS_FEEDS.items()}
    for source, bank in BANK_SOURCES.items():
        query = urllib.parse.urlencode({'q': bank[1] + ' when:2d', 'hl': 'en-US', 'gl': 'US', 'ceid': 'US:en'})
        url = 'https://news.google.com/rss/search?' + query
        loaders[source] = lambda s=source, u=url, b=bank: rss_news(s, u, 'outage', bank=b)
    return loaders


WAVE_MAX_AGE_SECONDS = 3 * 3600


def get_text(url, accept='text/plain, text/html'):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': accept})
    with urllib.request.urlopen(request, timeout=15) as response:
        raw = response.read(20_000_001)
    if len(raw) > 20_000_000:
        raise ValueError('Feed exceeds size limit')
    return raw.decode('utf-8')


def get_json(url):
    data = json.loads(get_text(url, 'application/geo+json, application/json'))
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


def world_earthquakes():
    events = {}
    for feed in ('significant_week', '4.5_day'):
        for f in features(get_json(USGS + feed + '.geojson')):
            p = f['properties']
            lon, lat = f['geometry']['coordinates'][:2]
            if not location(lon, lat):
                raise ValueError('Invalid earthquake coordinates')
            if not isinstance(p.get('mag'), (int, float)) or not math.isfinite(p['mag']):
                raise ValueError('Invalid earthquake magnitude')
            events[f['id']] = dict(id='usgs:' + f['id'], source='usgs_world', category='quake',
                lat=lat, lon=lon, magnitude=p.get('mag'), title=p.get('title'),
                summary='USGS worldwide: M4.5+ past day or significant past week.',
                time=iso(p.get('time')), url=p.get('url'))
    return list(events.values())


def gdacs():
    raw = get_text(GDACS, 'application/rss+xml, application/xml')
    if '<!DOCTYPE' in raw.upper() or '<!ENTITY' in raw.upper():
        raise ValueError('Unexpected XML declarations')
    root = ET.fromstring(raw)
    if root.tag != 'rss' or root.find('channel') is None:
        raise ValueError('Invalid GDACS RSS')
    ns = {'g': 'http://www.gdacs.org', 'geo': 'http://www.w3.org/2003/01/geo/wgs84_pos#'}
    categories = {'TC': 'cyclone', 'FL': 'flood', 'VO': 'volcano', 'EQ': 'quake', 'DR': 'drought', 'WF': 'fire'}
    events = {}
    for item in root.findall('./channel/item'):
        def value(key):
            return (item.findtext(key, '', ns) or '').strip()
        kind = value('g:eventtype')
        if kind not in categories or value('g:iscurrent').lower() != 'true':
            continue
        alert = value('g:alertlevel').lower()
        if alert not in ('green', 'orange', 'red'):
            raise ValueError('Invalid GDACS alert level')
        lat, lon = float(value('geo:Point/geo:lat')), float(value('geo:Point/geo:long'))
        if not location(lon, lat):
            raise ValueError('Invalid GDACS coordinates')
        if not value('g:eventid'):
            raise ValueError('Missing GDACS event ID')
        key = 'gdacs:' + kind + ':' + value('g:eventid')
        start = parsedate_to_datetime(value('g:fromdate')).astimezone(timezone.utc).isoformat()
        modified = parsedate_to_datetime(value('g:datemodified') or value('pubDate')).astimezone(timezone.utc).isoformat()
        severity = item.find('g:severity', ns)
        magnitude = float(severity.get('value')) if kind == 'EQ' and severity is not None else None
        if magnitude is not None and not math.isfinite(magnitude):
            raise ValueError('Invalid GDACS magnitude')
        event = dict(id=key, source='gdacs', category=categories[kind], lat=lat, lon=lon,
            title=value('title'), summary=value('description'), time=start, modified=modified,
            magnitude=magnitude, alert_level=alert, url=value('link'))
        if key not in events or modified > events[key]['modified']:
            events[key] = event
    return list(events.values())


def mark_quake_duplicates(events):
    """Keep GDACS records for independent last-good retention; link likely USGS matches.

    Match within 20 minutes, 150 km and 1 magnitude unit. No title/country matching.
    Longitudes use the shortest arc so the dateline works.
    """
    quakes = [e for e in events if e['source'] in ('usgs', 'usgs_world') and e.get('category') == 'quake']
    for event in events:
        event.pop('duplicate_of', None)
        if event['source'] != 'gdacs' or event.get('category') != 'quake':
            continue
        for quake in quakes:
            try:
                seconds = abs((datetime.fromisoformat(event['time'].replace('Z', '+00:00')) -
                               datetime.fromisoformat(quake['time'].replace('Z', '+00:00'))).total_seconds())
                lat1, lat2 = math.radians(event['lat']), math.radians(quake['lat'])
                dlon = math.radians((event['lon'] - quake['lon'] + 180) % 360 - 180)
                a = math.sin((lat1-lat2)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(dlon/2)**2
                km = 6371 * 2 * math.asin(min(1, math.sqrt(a)))
                mag_ok = event.get('magnitude') is None or quake.get('magnitude') is None or abs(event['magnitude'] - quake['magnitude']) <= 1
                if seconds <= 1200 and km <= 150 and mag_ok:
                    event['duplicate_of'] = quake['id']
                    break
            except (KeyError, ValueError, TypeError):
                continue
    return events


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


def waves(now=None):
    """NDBC significant wave height, not breaking surf height or an NWS warning."""
    now = now or datetime.now(timezone.utc)
    lines = get_text(NDBC).splitlines()
    if not lines or not lines[0].startswith('#STN'):
        raise ValueError('Missing NDBC header')
    header = lines[0].lstrip('#').split()
    required = ('STN', 'LAT', 'LON', 'YYYY', 'MM', 'DD', 'hh', 'mm', 'WVHT')
    if not all(key in header for key in required):
        raise ValueError('Missing NDBC columns')
    events, parsed = {}, 0
    for line in lines[1:]:
        if not line.strip() or line.startswith('#'):
            continue
        values = line.split()
        if len(values) != len(header):
            raise ValueError('Incomplete NDBC row')
        row = dict(zip(header, values))
        lon, lat = float(row['LON']), float(row['LAT'])
        if not location(lon, lat):
            raise ValueError('Invalid buoy coordinates')
        parsed += 1
        # California coastal/offshore bounds; excludes Oregon and Baja stations.
        if not (-125 <= lon <= -117 and 32.5 <= lat <= 42) or row['WVHT'] == 'MM':
            continue
        height = float(row['WVHT'])
        if not math.isfinite(height) or not 0 <= height < 99:
            raise ValueError('Invalid wave height')
        observed = datetime(*(int(row[k]) for k in ('YYYY', 'MM', 'DD', 'hh', 'mm')), tzinfo=timezone.utc)
        age = (now - observed).total_seconds()
        if age > WAVE_MAX_AGE_SECONDS or age < -300:
            continue
        station = row['STN']
        if not re.fullmatch(r'[A-Za-z0-9]{5}', station):
            raise ValueError('Invalid station ID')
        feet = height / 0.3048
        event = dict(id='ndbc:' + station, source='ndbc', category='buoy_high' if feet > 12 else 'buoy',
            lat=lat, lon=lon, wave_height_m=height, wave_height_ft=round(feet, 2), high_surf=feet > 12,
            title=f'Buoy {station}: {feet:.1f} ft ({height:.1f} m)', time=observed.isoformat(),
            summary='NDBC significant wave height. Highlight above 12 ft is a display threshold, not an official surf warning or breaking-wave height.',
            url='https://www.ndbc.noaa.gov/station_page.php?station=' + station.lower())
        if station not in events or event['time'] > events[station]['time']:
            events[station] = event
    if not parsed:
        raise ValueError('Empty NDBC feed')
    return list(events.values())


class CPCText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def enso():
    parser = CPCText()
    parser.feed(get_text(CPC))
    text = ' '.join(' '.join(parser.parts).split())
    match = re.search(r'ENSO Alert System Status:\s*(.+?)(?=\s*(?:Synopsis:|$))', text, re.I)
    if not match:
        raise ValueError('Missing ENSO alert status')
    status = match[1].strip()
    # Accept watches/advisories, combinations and the neutral "Not Active" label.
    if len(status) > 120 or not re.fullmatch(r"[A-Za-zÀ-ÿ /,;()—–-]+", status):
        raise ValueError('Invalid ENSO alert status')
    if not re.search(r'watch|advisory|not active|inactive', status, re.I):
        raise ValueError('Unrecognized ENSO alert status')
    return dict(status=status, url=CPC)


def refresh(path, loaders=None):
    loaders = loaders or dict(usgs=earthquakes, nws=weather, wfigs=fires, ndbc=waves, cpc=enso, usgs_world=world_earthquakes, gdacs=gdacs, **news_loaders())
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
                if key == 'cpc':
                    sources[key] = dict(rows, fetched_at=now, error=None)
                    print(key + ': status cached')
                else:
                    events.extend(rows)
                    sources[key] = dict(fetched_at=now, error=None, count=len(rows))
                    print(key + ': ' + str(len(rows)) + ' events')
    if not successes:
        return False  # Keep last good bytes, including on total outage.
    mark_quake_duplicates(events)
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
