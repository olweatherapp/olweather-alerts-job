"""Official alerts for the EarthLens preview: NOAA/NWS (US), MET Norway MetAlerts, India's SACHET (through OLWeather's own Worker), and the
national authorities of Canada (ECCC), Sweden (SMHI), Hong Kong (Hong Kong Observatory), Germany (DWD) and Ireland (Met Eireann; see alerts_de_ie.py).

Normalises all three into one list. Nothing is drawn or guessed here: an alert has a shape only when its issuer supplied one
(NWS polygon, NWS forecast-zone polygons fetched from api.weather.gov, MET Norway polygon). SACHET's live feed gives only a centre
point and an area in km2; the real shape is then read from SACHET's own CAP XML: the alert's Polygon XML (official shape), else the
LGD districts it lists, drawn from the district boundary file work/india-districts.json. Without either, it stays a point.
Anything that cannot be fetched stays unavailable.

Run as a module of work/earthlens-server.py (AlertsService.start()). Cache: work/alerts-cache/zones.json (zone polygons, 14 days).
"""
import gzip, io, json, math, re, threading, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import alerts_de_ie as de_ie
import alerts_cap_feeds as cap_feeds
import alerts_meteoalarm as meteoalarm

import os as _os
# NOAA and MET Norway ask for an identifying User-Agent with a way to reach the operator; override in the job with ALERTS_USER_AGENT.
UA = _os.environ.get('ALERTS_USER_AGENT', 'OLWeather-alerts/1.0 (+https://olweather.com/contact)')
NWS_ACTIVE = 'https://api.weather.gov/alerts/active?status=actual&message_type=alert,update'
METNO_CURRENT = 'https://api.met.no/weatherapi/metalerts/2.0/current.json'
SACHET_WORKER = 'https://olweather-rc2.olweather-app.workers.dev/api/v1/alerts/sachet'
ECCC_ALERTS = 'https://api.weather.gc.ca/collections/weather-alerts/items?f=json&limit=1000'
SMHI_WARNINGS = 'https://opendata-download-warnings.smhi.se/ibww/api/version/1/warning.json'
HKO_WARNSUM = 'https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=warnsum&lang=en'
HKO_WARNINFO = 'https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=warningInfo&lang=en'
# When one source cannot be read in a run, its last good alerts are kept for this long (and never past their own end time), marked stale.
CARRY_SECONDS = 30 * 60
TEXT_PINS = 'https://olweather-rc2.olweather-app.workers.dev/api/v1/alerts/text-pins'
# Government warnings WeatherAPI relayed for places with no official feed (saved by the Worker from calls it already makes). Held back
# (False) until the app and the website say "Government warning via WeatherAPI" on them instead of "Official alerts, as issued".
PUBLISH_TEXT_PINS = True
TEXT_PIN_MAX = 3000
HK_POINT = [114.17, 22.32]   # Hong Kong warns the whole territory and publishes no shape: the map shows one marker for it.
SACHET_BASE = 'https://sachet.ndma.gov.in/cap_public_website/'
SACHET_TTL = 6 * 3600
DISTRICTS_FILE = Path(__file__).resolve().parent / 'india-districts.json'
ZONE_TTL = 14 * 86400
REFRESH_SECONDS = 300
SEVERITY_ORDER = {'Extreme': 0, 'Severe': 1, 'Moderate': 2, 'Minor': 3, 'Unknown': 4}
_clock = time.time   # the job's clock for expiry and freshness of the German and Irish feeds; tests replace it

# ---------------------------------------------------------------- classification
def hazard_kind(source, event, type_code=None):
    """Hazard family used to pick the map animation. Decorative only: it never implies intensity."""
    t = (event or '').lower()
    if source == 'MET Norway' and type_code:
        n = str(type_code).split(';')[0].strip()
        return {'1': 'wind', '2': 'winter', '3': 'thunder', '4': 'haze', '5': 'heat', '6': 'winter', '7': 'flood',
                '8': 'fire', '9': 'ground', '10': 'flood', '11': 'flood', '12': 'flood'}.get(n, 'other')
    def has(*words):
        return any(w in t for w in words)
    # English, plus the Portuguese (INMET) and Spanish (SMN Mexico) words those feeds use.
    if has('tsunami', 'earthquake', 'seismic', 'sismo', 'terremoto'): return 'quake'
    if has('hurricane', 'typhoon', 'cyclone', 'tropical', 'huracán', 'huracan', 'ciclón', 'ciclon', 'ciclone'): return 'cyclone'
    if has('tornado', 'thunder', 'hail', 'tempestade', 'tormenta', 'granizo', 'eléctrica', 'electrica'): return 'thunder'
    if has('flood', 'storm surge', 'surf', 'rip current', 'seiche', 'tidal', 'chuva', 'lluvia', 'inunda', 'alagamento', 'oleaje', 'mar de fondo'): return 'flood'
    if has('blizzard', 'snow', 'winter', 'ice', 'freez', 'frost', 'wind chill', 'sleet', 'squall', 'neve', 'nieve', 'geada', 'helada', 'frente frío', 'frente frio', 'frío', 'frio'): return 'winter'
    if has('heat', 'calor', 'onda de calor', 'temperatura máxima', 'temperaturas máximas'): return 'heat'
    if has('red flag', 'fire', 'wildfire', 'incêndio', 'incendio', 'umidade', 'baixa umidade'): return 'fire'
    if has('fog', 'smoke', 'dust', 'haze', 'visibility', 'air quality', 'ashfall', 'volcan', 'neblina', 'niebla', 'poeira', 'polvo'): return 'haze'
    if has('avalanche', 'landslide', 'debris', 'mudslide', 'deslizamento', 'deslave'): return 'ground'
    if has('wind', 'gale', 'storm warning', 'small craft', 'brisk', 'squall', 'vento', 'viento', 'vendaval'): return 'wind'
    return 'other'


def norm_severity(value):
    v = (value or '').strip().capitalize()
    return v if v in SEVERITY_ORDER else 'Unknown'


# ---------------------------------------------------------------- geometry helpers
def _perp(p, a, b):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(x - x1, y - y1)
    t = max(0, min(1, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - (x1 + t * dx), y - (y1 + t * dy))


def simplify(ring, tol=0.004, digits=3):
    """Douglas-Peucker on a closed ring (iterative). Keeps at least 4 points (a triangle) or drops the ring."""
    if len(ring) <= 5:
        return [[round(x, digits), round(y, digits)] for x, y in ring]
    keep = [False] * len(ring)
    keep[0] = keep[-1] = True
    stack = [(0, len(ring) - 1)]
    while stack:
        lo, hi = stack.pop()
        worst, idx = 0.0, -1
        for i in range(lo + 1, hi):
            d = _perp(ring[i], ring[lo], ring[hi])
            if d > worst:
                worst, idx = d, i
        if worst > tol and idx != -1:
            keep[idx] = True
            stack.append((lo, idx))
            stack.append((idx, hi))
    out = [[round(p[0], digits), round(p[1], digits)] for p, k in zip(ring, keep) if k]
    return out if len(out) >= 4 else []


def polygons_of(geometry, tol=0.004):
    """GeoJSON Polygon/MultiPolygon -> list of polygons; each polygon is a list of rings (outer first) of [lon, lat]."""
    if not geometry:
        return []
    kind, coords = geometry.get('type'), geometry.get('coordinates')
    polys = [coords] if kind == 'Polygon' else coords if kind == 'MultiPolygon' else []
    out = []
    for poly in polys:
        rings = []
        for ring in poly:
            try:
                s = simplify([(float(p[0]), float(p[1])) for p in ring], tol)
            except (TypeError, ValueError, IndexError):
                s = []
            if s:
                rings.append(s)
        if rings:
            out.append(rings)
    return out


def centroid(polys):
    pts = [p for poly in polys for p in poly[0]]
    if not pts:
        return None
    return [round((min(p[0] for p in pts) + max(p[0] for p in pts)) / 2, 3), round((min(p[1] for p in pts) + max(p[1] for p in pts)) / 2, 3)]


# ---------------------------------------------------------------- normalisers
def _iso(value):
    if not value:
        return None
    try:
        from datetime import datetime, timezone
        d = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return None


def zone_key(url):
    """'https://api.weather.gov/zones/forecast/PKZ661' -> 'forecast/PKZ661'; anything else is refused."""
    m = re.fullmatch(r'https://api\.weather\.gov/zones/(forecast|county|fire)/([A-Z0-9]{5,8})', str(url))
    return m.group(1) + '/' + m.group(2) if m else None


def normalize_nws(feature):
    p = feature.get('properties') or {}
    polys = polygons_of(feature.get('geometry'))
    zones = [k for k in (zone_key(z) for z in (p.get('affectedZones') or [])) if k]
    desc = (p.get('description') or '').strip().replace('\n', ' ')
    return {
        'id': 'nws:' + str(p.get('id') or feature.get('id')), 'source': 'NWS', 'issuer': p.get('senderName') or 'NWS',
        'event': p.get('event') or 'Alert', 'kind': hazard_kind('NWS', p.get('event')), 'severity': norm_severity(p.get('severity')),
        'urgency': p.get('urgency') or 'Unknown', 'certainty': p.get('certainty') or 'Unknown',
        'onset': _iso(p.get('onset') or p.get('effective')), 'ends': _iso(p.get('ends') or p.get('expires')),
        'headline': p.get('headline'), 'area': p.get('areaDesc'), 'summary': desc[:420], 'instruction': (p.get('instruction') or '').strip().replace('\n', ' ')[:300] or None,
        'url': str(p.get('@id') or feature.get('id') or ''), 'polygons': polys, 'zoneIds': [] if polys else zones[:80], 'zonesTotal': 0 if polys else len(zones),
        'point': None, 'shape': 'official' if polys else ('zones' if zones else 'none'),
    }


LEVEL_SEVERITY = {'yellow': 'Moderate', 'orange': 'Severe', 'red': 'Extreme', 'green': 'Minor'}


def normalize_metno(feature):
    p = feature.get('properties') or {}
    polys = polygons_of(feature.get('geometry'), tol=0.003)
    level = str(p.get('awareness_level') or '')
    colour = (level.split(';')[1].strip().lower() if ';' in level else str(p.get('riskMatrixColor') or '').lower())
    interval = (feature.get('when') or {}).get('interval') or []
    onset = _iso(interval[0]) if len(interval) > 0 else None
    ends = _iso(p.get('eventEndingTime')) or (_iso(interval[1]) if len(interval) > 1 else None)
    link = None
    for r in p.get('resources') or []:
        if isinstance(r, dict) and str(r.get('uri', '')).startswith('https://'):
            link = r['uri']
            break
    return {
        'id': 'metno:' + str(p.get('id')), 'source': 'MET Norway', 'issuer': 'MET Norway', 'event': p.get('eventAwarenessName') or p.get('event') or 'Alert',
        'kind': hazard_kind('MET Norway', p.get('event'), p.get('awareness_type')), 'severity': LEVEL_SEVERITY.get(colour, norm_severity(p.get('severity'))),
        'urgency': 'Unknown', 'certainty': p.get('certainty') or 'Unknown', 'onset': onset, 'ends': ends, 'headline': p.get('title'), 'area': p.get('area'),
        'summary': (p.get('description') or '').strip().replace('\n', ' ')[:420], 'instruction': (p.get('instruction') or '').strip().replace('\n', ' ')[:300] or None,
        'url': link or 'https://www.met.no/', 'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'official' if polys else 'none', 'level': colour or None,
    }


SACHET_COLOUR_SEVERITY = {'green': 'Minor', 'blue': 'Minor', 'yellow': 'Moderate', 'orange': 'Severe', 'red': 'Extreme'}


def normalize_sachet(a):
    try:
        lon, lat = float(a['centroid_lon']), float(a['centroid_lat'])
        point = [round(lon, 3), round(lat, 3)] if -180 <= lon <= 180 and -90 <= lat <= 90 else None
    except (TypeError, ValueError, KeyError):
        point = None
    colour = str(a.get('severity_color') or '').lower()
    km2 = a.get('area_covered_sq_km')
    try:
        km2 = float(km2)
    except (TypeError, ValueError):
        km2 = None
    return {
        'id': 'sachet:' + str(a.get('identifier')), 'source': 'SACHET', 'issuer': a.get('alert_source') or 'SACHET', 'event': a.get('disaster_type') or 'Alert',
        'kind': hazard_kind('SACHET', a.get('disaster_type')), 'severity': SACHET_COLOUR_SEVERITY.get(colour, 'Unknown'), 'urgency': 'Unknown', 'certainty': 'Unknown',
        'onset': _iso(a.get('effective_start')), 'ends': _iso(a.get('effective_end')), 'headline': a.get('disaster_type'), 'area': a.get('area_description'),
        'summary': str(a.get('warning_message') or '').strip().replace('\n', ' ')[:420], 'instruction': None, 'url': 'https://sachet.ndma.gov.in/',
        'polygons': [], 'zoneIds': [], 'zonesTotal': 0, 'point': point, 'shape': 'point' if point else 'none', 'areaKm2': km2, 'level': colour or None,
    }


# ---------------------------------------------------------------- SACHET CAP / polygon XML (regex parsing: no XML entity expansion)
CAP_LEVELS = {'urgency': {'Immediate', 'Expected', 'Future', 'Past', 'Unknown'}, 'certainty': {'Observed', 'Likely', 'Possible', 'Unlikely', 'Unknown'}}


def sachet_id(value):
    s = str(value or '').strip()
    return s if re.fullmatch(r'\d{10,20}', s) else None


def _tag(block, name):
    m = re.search(r'<cap:' + name + r'>(.*?)</cap:' + name + '>', block, re.S)
    if not m:
        return None
    import html
    text = html.unescape(re.sub(r'<[^>]+>', '', m.group(1))).strip()
    return text or None


def parse_cap(text):
    """SACHET CAP 1.2 XML -> the fields EarthLens uses. English block preferred; district codes gathered from every block."""
    text = str(text or '')
    infos = re.findall(r'<cap:info>(.*?)</cap:info>', text, re.S)
    if not infos:
        return None
    info = next((i for i in infos if (_tag(i, 'language') or '').lower().startswith('en')), infos[0])
    codes = []
    for c in re.findall(r'<cap:valueName>\s*LGD District Code\s*</cap:valueName>\s*<cap:value>\s*(\d{1,4})\s*</cap:value>', text, re.S):
        if c not in codes:
            codes.append(c)
    out = {k: _tag(info, k) for k in ('event', 'urgency', 'severity', 'certainty', 'headline', 'description', 'instruction', 'onset', 'effective', 'expires', 'areaDesc')}
    out['districtCodes'] = codes
    return out


def parse_polygon_xml(text, tol=0.004):
    """SACHET FetchPolygonXMLFile: <polygon>lat,lon lat,lon ...</polygon> (one per area) -> list of polygons of [lon, lat] rings."""
    polys = []
    for body in re.findall(r'<polygon>(.*?)</polygon>', str(text or ''), re.S):
        ring = []
        for pair in body.split():
            try:
                lat, lon = pair.split(',')[:2]
                lat, lon = float(lat), float(lon)
            except ValueError:
                continue
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                ring.append((lon, lat))
        if len(ring) >= 3:
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            s = simplify(ring, tol)
            if s:
                polys.append([s])
    return polys


_districts_cache = {}


def load_districts():
    if 'd' not in _districts_cache:
        try:
            _districts_cache['d'] = json.loads(DISTRICTS_FILE.read_text(encoding='utf-8')).get('districts', {})
        except (OSError, ValueError):
            _districts_cache['d'] = {}
    return _districts_cache['d']


def district_shape(codes, districts):
    """LGD district codes -> (polygons, names found, codes not in the boundary file)."""
    polys, names, missing = [], [], 0
    for c in codes:
        d = districts.get(str(c))
        if not d:
            missing += 1
            continue
        polys += d['polygons']
        names.append(d['name'])
    return polys, names, missing


# ---------------------------------------------------------------- service
# ---------------------------------------------------------------- national authorities (Canada, Sweden, Hong Kong)
# Licences read 2026-11-29: ECCC (Data Services End-use Licence v2.1, commercial use allowed), SMHI (warnings: free incl. commercial, unchanged,
# source named), Hong Kong Observatory (DATA.GOV.HK terms: commercial use with source credit). Text is carried as the authority published it.
ENDED = {'ended', 'cancelled', 'canceled', 'expired'}
NOT_FOR_USERS = re.compile(r'\b(test|exercise|draft)\b', re.I)


def eccc_severity(alert_type, colour):
    t, c = (alert_type or '').lower(), (colour or '').lower()
    if t == 'warning':
        return 'Extreme' if c == 'red' else 'Severe'
    if t == 'watch':
        return 'Moderate'
    if t == 'advisory':
        return 'Moderate' if c in ('orange', 'red') else 'Minor'
    if t == 'statement':
        return 'Minor'
    return 'Unknown'


def normalize_eccc(features):
    """One alert per ECCC bulletin: the features of one bulletin (same wording and timing) are one warning that covers all its areas."""
    groups = {}
    for f in features:
        if not isinstance(f, dict):
            continue
        p = f.get('properties') or {}
        fid, name = str(f.get('id') or p.get('feature_id') or ''), p.get('alert_name_en')
        if not fid or not name or name == 'None':
            continue
        atype, status = str(p.get('alert_type') or '').lower(), str(p.get('status_en') or '').lower()
        if atype in ENDED or status in ENDED or NOT_FOR_USERS.search(status + ' ' + str(name)):
            continue
        key = (fid.split('_')[0], atype, status, p.get('expiration_datetime'), p.get('alert_text_en'))
        groups.setdefault(key, []).append(f)
    out, per_bulletin = [], {}
    for key, feats in groups.items():
        p = feats[0].get('properties') or {}
        polys, areas = [], []
        for f in feats:
            polys += polygons_of(f.get('geometry'))
            area = (f.get('properties') or {}).get('feature_name_en')
            if area and area not in areas:
                areas.append(area)
        bulletin = key[0]
        n = per_bulletin[bulletin] = per_bulletin.get(bulletin, 0) + 1
        text = str(p.get('alert_text_en') or '').strip().replace('\n', ' ')
        colour = p.get('risk_colour_en')
        out.append({
            'id': 'eccc:' + bulletin + ('' if n == 1 else ':' + str(n)), 'source': 'ECCC', 'issuer': 'Environment and Climate Change Canada',
            'event': str(p.get('alert_name_en')), 'kind': hazard_kind('ECCC', p.get('alert_name_en')), 'severity': eccc_severity(p.get('alert_type'), colour),
            'urgency': 'Unknown', 'certainty': 'Unknown', 'onset': _iso(p.get('validity_datetime')), 'ends': _iso(p.get('expiration_datetime')),
            'headline': p.get('alert_name_en'), 'area': '; '.join(areas), 'summary': text[:420], 'instruction': None, 'url': 'https://weather.gc.ca/',
            'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'official' if polys else 'none', 'level': str(colour).lower() if colour else None,
        })
    return out


SMHI_SEVERITY = {'MESSAGE': 'Minor', 'YELLOW': 'Moderate', 'ORANGE': 'Severe', 'RED': 'Extreme'}


def normalize_smhi(warnings):
    out = []
    for w in warnings:
        if not isinstance(w, dict):
            continue
        event = w.get('event') or {}
        for a in w.get('warningAreas') or []:
            if not isinstance(a, dict) or a.get('id') is None:
                continue
            level = (a.get('warningLevel') or {}).get('code')
            desc = a.get('eventDescription') or {}
            name = desc.get('en') or event.get('en') or desc.get('sv') or event.get('sv') or 'Warning'
            polys = polygons_of(((a.get('area') or {}).get('geometry')))
            names = [x.get('en') or x.get('sv') for x in (a.get('affectedAreas') or []) if isinstance(x, dict)]
            text = ''
            for d in (a.get('descriptions') or w.get('descriptions') or []):
                if isinstance(d, dict) and (d.get('text') or {}).get('en'):
                    text = str(d['text']['en']).strip().replace('\n', ' ')
                    break
            out.append({
                'id': 'smhi:' + str(a['id']), 'source': 'SMHI', 'issuer': 'SMHI (Swedish Meteorological and Hydrological Institute)', 'event': str(name),
                'kind': hazard_kind('SMHI', name), 'severity': SMHI_SEVERITY.get(str(level).upper(), 'Unknown'), 'urgency': 'Unknown', 'certainty': 'Unknown',
                'onset': _iso(a.get('approximateStart')), 'ends': _iso(a.get('approximateEnd')), 'headline': str(name),
                'area': '; '.join(n for n in names if n) or ((a.get('areaName') or {}).get('sv') or ''), 'summary': text[:420], 'instruction': None,
                'url': 'https://www.smhi.se/', 'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None,
                'shape': 'official' if polys else 'none', 'level': str(level).lower() if level else None,
            })
    return out


HKO_SEVERITY = {'WRAINA': 'Moderate', 'WRAINR': 'Severe', 'WRAINB': 'Extreme', 'TC1': 'Minor', 'TC3': 'Moderate', 'TC8NE': 'Severe', 'TC8NW': 'Severe',
                'TC8SE': 'Severe', 'TC8SW': 'Severe', 'TC9': 'Extreme', 'TC10': 'Extreme', 'WFIREY': 'Moderate', 'WFIRER': 'Severe', 'WTS': 'Moderate',
                'WHOT': 'Moderate', 'WCOLD': 'Moderate', 'WFROST': 'Moderate', 'WMSGNL': 'Moderate', 'WL': 'Moderate', 'WFNTSA': 'Moderate', 'WTMW': 'Extreme'}


def normalize_hko(warnsum, warninfo):
    """Hong Kong publishes one set of warnings for the whole territory and no shape: each is a single marker, labelled territory-wide."""
    if not isinstance(warnsum, dict):
        raise ValueError('HKO summary malformed')
    details = {}
    if isinstance(warninfo, dict):
        for d in warninfo.get('details') or []:
            if isinstance(d, dict) and d.get('warningStatementCode'):
                details.setdefault(d['warningStatementCode'], []).extend(str(x) for x in (d.get('contents') or []) if str(x).strip())
    out = []
    for statement, e in warnsum.items():
        if not isinstance(e, dict) or not e.get('name') or not e.get('code'):
            raise ValueError('HKO warning malformed')
        if str(e.get('actionCode') or 'ISSUE').upper() == 'CANCEL':
            continue
        out.append({
            'id': 'hko:' + statement + ':' + str(e['code']), 'source': 'HKO', 'issuer': 'Hong Kong Observatory', 'event': str(e['name']),
            'kind': hazard_kind('HKO', e['name']), 'severity': HKO_SEVERITY.get(str(e['code']).upper(), 'Unknown'), 'urgency': 'Unknown', 'certainty': 'Unknown',
            'onset': _iso(e.get('issueTime')), 'ends': _iso(e.get('expireTime')), 'headline': str(e['name']), 'area': 'Hong Kong (territory-wide)',
            'summary': ' '.join(details.get(statement, []))[:420], 'instruction': None, 'url': 'https://www.hko.gov.hk/', 'polygons': [], 'zoneIds': [],
            'zonesTotal': 0, 'point': list(HK_POINT), 'shape': 'point', 'level': str(e.get('type') or '').lower() or None,
        })
    return out


def _pin_kind(event):
    """WeatherAPI pins only: its English "rain" warnings get the rain icon (the shared word list leaves bare "rain" alone for other sources)."""
    kind = hazard_kind('WeatherAPI', event)
    return 'flood' if kind == 'other' and 'rain' in event.lower() else kind


def normalize_text_pins(feed):
    """The Worker's WeatherAPI pins as point alerts: one marker at the place WeatherAPI named, no area drawn. Never labelled official."""
    pins = feed.get('pins') if isinstance(feed, dict) else None
    if not isinstance(pins, list):
        raise ValueError('text pins malformed')
    out = []
    for p in pins[:TEXT_PIN_MAX]:
        if not isinstance(p, dict) or not p.get('id') or not isinstance(p.get('lat'), (int, float)) or not isinstance(p.get('lon'), (int, float)):
            continue
        event = str(p.get('event') or 'Weather warning')
        where = p.get('place') or ''
        area = ' · '.join(x for x in (str(p.get('area') or ''), str(where)) if x) or None
        out.append({
            'id': 'wapin:%s:%.1f,%.1f' % (p['id'], p['lat'], p['lon']), 'source': 'WeatherAPI', 'issuer': 'Government warning via WeatherAPI',
            'event': event, 'kind': _pin_kind(event), 'severity': p.get('severity') or 'Unknown',
            'urgency': p.get('urgency') or 'Unknown', 'certainty': p.get('certainty') or 'Unknown', 'onset': p.get('starts'), 'ends': p.get('ends'),
            'headline': event, 'area': area, 'summary': str(p.get('message') or '')[:420], 'instruction': None,
            'url': 'https://www.weatherapi.com/', 'polygons': [], 'zoneIds': [], 'zonesTotal': 0,
            'point': [round(float(p['lon']), 3), round(float(p['lat']), 3)], 'shape': 'point', 'level': None,
            'credit': 'Government warning relayed by WeatherAPI.com; not an official OLWeather source',
        })
    return out


def _get_json(url, timeout=40, accept='application/geo+json, application/json', auth=None):
    # A hard wall-clock limit: socket timeouts apply per step (connect, TLS, each read), and SMN Mexico was seen hanging for minutes.
    # The download runs in a daemon thread that is abandoned at the limit, so it can neither hold up this run nor its exit.
    box = {}
    def run():
        try:
            box['ok'] = _get_json_inner(url, timeout, accept, auth)
        except BaseException as error:
            box['error'] = error
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout + 5)
    if worker.is_alive():
        raise TimeoutError('no answer within %ss: %s' % (timeout, url[:80]))
    if 'error' in box:
        raise box['error']
    return box['ok']


def _get_json_inner(url, timeout, accept, auth=None):
    # gzip: SMN Mexico's index takes 212 s plain and 1.4 s compressed. `timeout` limits each socket read only, so a server that
    # trickles bytes is also cut at a total deadline of the same length.
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': accept, 'Accept-Encoding': 'gzip'})
    if auth:
        req.add_unredirected_header('Authorization', auth)   # unredirected: urllib would otherwise forward it to wherever a redirect points
    limit = 12 * 1024 * 1024
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(req, timeout=timeout) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        status = getattr(response, 'status', None)
        chunks, size = [], 0
        while size <= limit:
            if time.monotonic() > deadline:
                raise TimeoutError('download took longer than %ss' % timeout)
            chunk = response.read1(65536)   # whatever has arrived: read() would wait for the full 64 KB and miss the deadline
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        raw = b''.join(chunks)
    if len(raw) > limit:
        raise ValueError('response too large')
    if headers.get('content-encoding', '').lower() == 'gzip':
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(limit + 1)
        if len(raw) > limit:
            raise ValueError('response too large')
        headers.pop('content-encoding', None)
    if accept == de_ie.RAW_ACCEPT:
        return {'body': raw, 'headers': headers}   # the German and Irish feeds need the bytes and the file's own date headers
    if status == 204 and not raw:
        return None   # No Content: the server has nothing to list (MeteoAlarm answers this for an empty window)
    if 'xml' in accept:
        return raw.decode('utf-8', 'replace')
    try:
        return json.loads(raw)
    except ValueError:   # say what came back (status, size, first bytes), not only 'Expecting value'
        raise ValueError('not JSON (HTTP %s, %d bytes, %s): %r' % (status, len(raw), headers.get('content-type', '?'), raw[:120])) from None


class AlertsService:
    def __init__(self, cache_dir, fetch=_get_json, workers=4):
        self.cache_dir = Path(cache_dir)
        self.fetch = fetch
        self.workers = workers
        self.lock = threading.Lock()
        self.zones = {}          # key -> {'t': epoch, 'polys': [...]}
        self.failed = {}         # key -> epoch of last failure
        self.sachet = {}         # identifier -> {'t', 'cap', 'polys', 'from', 'districts'}
        self.state = {'fetchedAt': None, 'alerts': [], 'zones': {}, 'sources': {}}
        self.de_inputs = {'alerts': [], 'source': {}}   # inputs of the Germany file (see publish)
        self.last_good = {}      # source -> {'t': epoch, 'alerts': [...]}: the last run that read the source successfully
        self.stop_flag = threading.Event()
        self.thread = None
        self._load_cache()
        self._load_sachet_cache()
        self._load_last_good()
        self.cap_docs = cap_feeds.CapDocCache(self.cache_dir)

    # --- cache
    def _load_cache(self):
        path = self.cache_dir / 'zones.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            now = time.time()
            self.zones = {k: v for k, v in data.items() if isinstance(v, dict) and now - v.get('t', 0) < ZONE_TTL and isinstance(v.get('polys'), list)}
        except (OSError, ValueError):
            self.zones = {}

    def _save_cache(self):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / 'zones.json.tmp'
            tmp.write_text(json.dumps(self.zones, separators=(',', ':')), encoding='utf-8')
            tmp.replace(self.cache_dir / 'zones.json')
        except OSError:
            pass

    def _load_last_good(self):
        try:
            data = json.loads((self.cache_dir / 'last-good.json').read_text(encoding='utf-8'))
            self.last_good = {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get('alerts'), list) and isinstance(v.get('t'), (int, float))}
        except (OSError, ValueError):
            self.last_good = {}

    def _save_last_good(self):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / 'last-good.json.tmp'
            tmp.write_text(json.dumps(self.last_good, separators=(',', ':')), encoding='utf-8')
            tmp.replace(self.cache_dir / 'last-good.json')
        except OSError:
            pass

    def _load_sachet_cache(self):
        try:
            data = json.loads((self.cache_dir / 'sachet.json').read_text(encoding='utf-8'))
            now = time.time()
            self.sachet = {k: v for k, v in data.items() if isinstance(v, dict) and now - v.get('t', 0) < (SACHET_TTL if v.get('polys') else 3600)}
        except (OSError, ValueError):
            self.sachet = {}

    def _save_sachet_cache(self):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / 'sachet.json.tmp'
            tmp.write_text(json.dumps(self.sachet, separators=(',', ':')), encoding='utf-8')
            tmp.replace(self.cache_dir / 'sachet.json')
        except OSError:
            pass

    # --- sources
    def _collect(self):
        alerts, sources = [], {}
        try:
            nws = self.fetch(NWS_ACTIVE, 60)
            items = [normalize_nws(f) for f in nws.get('features', []) if isinstance(f, dict)]
            alerts += items
            sources['NWS'] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
        except Exception as error:
            sources['NWS'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            met = self.fetch(METNO_CURRENT, 30)
            items = [normalize_metno(f) for f in met.get('features', []) if isinstance(f, dict)]
            alerts += items
            sources['MET Norway'] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
        except Exception as error:
            sources['MET Norway'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            sac = self.fetch(SACHET_WORKER, 30)
            items = [normalize_sachet(a) for a in sac.get('alerts', []) if isinstance(a, dict)]
            alerts += items
            sources['SACHET'] = {'ok': True, 'count': len(items), 'ownShape': 0, 'fetchedAt': sac.get('fetchedAt')}
        except Exception as error:
            sources['SACHET'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            ecc = self.fetch(ECCC_ALERTS, 40)
            if not isinstance(ecc, dict) or not isinstance(ecc.get('features'), list):
                raise ValueError('ECCC answer malformed')
            matched = ecc.get('numberMatched')
            if isinstance(matched, int) and matched > len(ecc['features']):
                raise ValueError('ECCC feed incomplete')   # a partial list must never look like "no alerts"
            items = normalize_eccc(ecc['features'])
            alerts += items
            sources['ECCC'] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
        except Exception as error:
            sources['ECCC'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            smhi = self.fetch(SMHI_WARNINGS, 40)
            if not isinstance(smhi, list):
                raise ValueError('SMHI answer malformed')
            items = normalize_smhi(smhi)
            alerts += items
            sources['SMHI'] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
        except Exception as error:
            sources['SMHI'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            summary = self.fetch(HKO_WARNSUM, 30)
            info = self.fetch(HKO_WARNINFO, 30)
            items = normalize_hko(summary, info)
            alerts += items
            sources['HKO'] = {'ok': True, 'count': len(items), 'ownShape': 0}
        except Exception as error:
            sources['HKO'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        # Brazil (INMET), Mexico (SMN) and South Africa (SAWS): official CAP files with the warned area as a polygon. Each source on its own,
        # so one failing feed is reported unavailable (carry_forward) without touching the others.
        # SAWS is held: its CAP files say <scope>Restricted</scope> (not for public redistribution) until its terms are confirmed.
        for feed in (f for f in cap_feeds.FEEDS if f['source'] in cap_feeds.PUBLISHED):
            try:
                items = cap_feeds.feed_alerts(feed, self.fetch, self.cap_docs, parse_polygon_xml, hazard_kind)
                alerts += items
                sources[feed['source']] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
            except Exception as error:
                sources[feed['source']] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        # Europe (MeteoAlarm, EUMETNET members): OFF unless METEOALARM_ENABLED=1. Off, or no token: no request and no 'sources' entry at all.
        # Germany, Ireland, Sweden and Norway are skipped inside the reader (their own feeds below and above stay as they are).
        if meteoalarm.enabled():
            try:
                items = meteoalarm.meteoalarm_alerts(self.fetch, self.cap_docs, polygons_of)
                if items is not None:
                    alerts += items
                    sources[meteoalarm.SOURCE] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
            except Exception as error:
                sources[meteoalarm.SOURCE] = {'ok': False, 'error': str(error)[:400], 'count': 0}   # 400: keeps the server's reason (never published in the compact file)
        self.cap_docs.save()
        if PUBLISH_TEXT_PINS:
            try:
                items = normalize_text_pins(self.fetch(TEXT_PINS, 30))
                alerts += items
                sources['WeatherAPI'] = {'ok': True, 'count': len(items), 'ownShape': 0}
            except Exception as error:
                sources['WeatherAPI'] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        # Germany (DWD) and Ireland (Met Eireann): a failed, malformed or stale answer is a failure of the source, never "no warnings".
        try:
            items = de_ie.dwd_alerts(self.fetch, simplify, _clock())
            alerts += items
            sources[de_ie.DWD_SOURCE] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'official')}
        except Exception as error:
            sources[de_ie.DWD_SOURCE] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        try:
            items = de_ie.met_eireann_alerts(self.fetch, _clock())
            alerts += items
            sources[de_ie.MEIE_SOURCE] = {'ok': True, 'count': len(items), 'ownShape': sum(1 for a in items if a['shape'] == 'regions')}
        except Exception as error:
            sources[de_ie.MEIE_SOURCE] = {'ok': False, 'error': str(error)[:120], 'count': 0}
        return alerts, sources

    @staticmethod
    def _iso_epoch(value):
        try:
            from datetime import datetime, timezone
            return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()
        except (ValueError, TypeError):
            return None

    def carry_forward(self, alerts, sources, now=None):
        """A source that could not be read this run is NOT "no alerts". Its last good alerts are kept for up to CARRY_SECONDS (never past their own
        end time) and marked stale; after that it is reported unavailable and contributes nothing. A source that was read successfully replaces its
        old alerts at once, so a warning the authority has cancelled disappears immediately."""
        now = time.time() if now is None else now
        by_source = {}
        for a in alerts:
            by_source.setdefault(a.get('source'), []).append(a)
        stamp = lambda t: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))
        for name, info in sources.items():
            if info.get('ok'):
                self.last_good[name] = {'t': now, 'alerts': list(by_source.get(name, []))}
                info['fetchedAt'] = stamp(now)
                continue
            prev = self.last_good.get(name)
            if prev and now - prev['t'] <= CARRY_SECONDS:
                keep = []
                for a in prev['alerts']:
                    end = self._iso_epoch(a.get('ends')) if a.get('ends') else None
                    if end is not None and end <= now:
                        continue
                    keep.append(dict(a, stale=True))
                alerts += keep
                info.update({'stale': True, 'lastOkAt': stamp(prev['t']), 'count': len(keep)})
            else:
                info.update({'stale': False, 'unavailable': True, 'lastOkAt': stamp(prev['t']) if prev else None})
        return alerts, sources

    def _resolve_zones(self, alerts):
        """Fetch missing zone polygons, most severe alerts first, a few at a time. Failures are not retried for 30 minutes."""
        need = {}
        for a in alerts:
            for key in a['zoneIds']:
                if key in self.zones and time.time() - self.zones[key]['t'] < ZONE_TTL:
                    continue
                if time.time() - self.failed.get(key, 0) < 1800:
                    continue
                rank = SEVERITY_ORDER.get(a['severity'], 4)
                if key not in need or rank < need[key]:
                    need[key] = rank
        if not need:
            return
        order = sorted(need, key=lambda k: need[k])

        def one(key):
            if self.stop_flag.is_set():
                return
            time.sleep(0.12)
            try:
                doc = self.fetch('https://api.weather.gov/zones/' + key, 30)
                polys = polygons_of(doc.get('geometry'))
                with self.lock:
                    self.zones[key] = {'t': time.time(), 'polys': polys}
            except urllib.error.HTTPError as error:
                with self.lock:
                    self.failed[key] = time.time()
                if error.code == 429:
                    time.sleep(30)
            except Exception:
                with self.lock:
                    self.failed[key] = time.time()

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for i in range(0, len(order), 40):
                for _ in pool.map(one, order[i:i + 40]):
                    pass
                self.publish(self._last_alerts, self._last_sources)   # progressive: what is ready is served while the rest loads
                self._save_cache()

    def _resolve_sachet(self, alerts):
        """Read each SACHET alert's CAP XML once (cached): its own polygon, else its LGD districts, else it stays a point."""
        changed = False
        for a in alerts:
            if a['source'] != 'SACHET':
                continue
            ident = sachet_id(a['id'].split(':', 1)[-1])
            if not ident or self.stop_flag.is_set():
                continue
            entry = self.sachet.get(ident)
            if not entry and time.time() - self.failed.get('sachet:' + ident, 0) >= 1800:
                entry = self._fetch_sachet(ident)
                changed = changed or bool(entry)
            if entry:
                self._apply_sachet(a, entry)
        if changed:
            self._save_sachet_cache()

    def _fetch_sachet(self, ident):
        try:
            cap = parse_cap(self.fetch(SACHET_BASE + 'FetchXMLFile?identifier=' + ident, 30, 'text/xml, application/xml'))
        except Exception:
            self.failed['sachet:' + ident] = time.time()
            return None
        if not cap:
            self.failed['sachet:' + ident] = time.time()
            return None
        polys, source = [], None
        try:
            polys = parse_polygon_xml(self.fetch(SACHET_BASE + 'FetchPolygonXMLFile?identifier=' + ident, 60, 'text/xml, application/xml'))
            source = 'polygon' if polys else None
        except Exception:
            polys = []
        districts = None
        if not polys and cap['districtCodes']:
            polys, names, missing = district_shape(cap['districtCodes'], load_districts())
            if polys:
                source = 'districts'
                districts = {'found': len(names), 'total': len(cap['districtCodes']), 'names': names[:60]}
        entry = {'t': time.time(), 'cap': cap, 'polys': polys, 'from': source, 'districts': districts}
        self.sachet[ident] = entry
        return entry

    @staticmethod
    def _apply_sachet(a, entry):
        cap = entry['cap']
        if cap.get('urgency') in CAP_LEVELS['urgency']:
            a['urgency'] = cap['urgency']
        if cap.get('certainty') in CAP_LEVELS['certainty']:
            a['certainty'] = cap['certainty']
        if cap.get('severity') in SEVERITY_ORDER:
            a['severity'] = cap['severity']
        text = ' '.join(x for x in (cap.get('headline'), cap.get('description')) if x)
        if text:
            a['summary'] = text.replace('\n', ' ')[:420]
        if cap.get('instruction'):
            a['instruction'] = cap['instruction'].replace('\n', ' ')[:300]
        if cap.get('areaDesc'):
            a['area'] = cap['areaDesc']
        if not a.get('onset'):
            a['onset'] = _iso(cap.get('onset') or cap.get('effective'))
        if not a.get('ends'):
            a['ends'] = _iso(cap.get('expires'))
        if entry['polys']:
            a['polygons'] = entry['polys']
            a['shape'] = 'official'
            a['shapeFrom'] = entry['from']
            if entry.get('districts'):
                a['districts'] = entry['districts']

    def publish(self, alerts, sources):
        zones_out, out, de_alerts = {}, [], []
        for a in alerts:
            a = dict(a)
            if '_cells' in a:
                de_alerts.append(dict(a))
            for private in [k for k in a if k.startswith('_')]:
                del a[private]
            if a['zoneIds']:
                have = [k for k in a['zoneIds'] if k in self.zones and self.zones[k]['polys']]
                for k in have:
                    zones_out[k] = self.zones[k]['polys']
                a['zoneIds'] = have
                a['zonesResolved'] = len(have)
                a['shape'] = 'zones' if have else 'pending'   # 'pending': the zones are known but their polygons have not arrived yet
            out.append(a)
        sources = {k: dict(v) for k, v in sources.items()}
        if 'SACHET' in sources:
            sources['SACHET']['ownShape'] = sum(1 for a in out if a['source'] == 'SACHET' and a['polygons'])
        if 'NWS' in sources:
            sources['NWS']['zoneShapes'] = sum(1 for a in out if a['source'] == 'NWS' and a['shape'] == 'zones')
            sources['NWS']['pendingZones'] = sum(1 for a in alerts if a['source'] == 'NWS' for k in a['zoneIds'] if k not in self.zones and time.time() - self.failed.get(k, 0) >= 1800)
            sources['NWS']['zonesCached'] = len(self.zones)
        with self.lock:
            self.state = {'fetchedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'alerts': out, 'zones': zones_out, 'sources': sources}
            # Kept beside the public state (never written into the shared files): the inputs of the Germany file the Worker reads.
            self.de_inputs = {'alerts': de_alerts, 'source': dict(sources.get(de_ie.DWD_SOURCE) or {})}

    def refresh(self):
        alerts, sources = self._collect()
        alerts, sources = self.carry_forward(alerts, sources)
        self._last_alerts, self._last_sources = alerts, sources
        self.publish(alerts, sources)
        self._resolve_sachet(alerts)
        self.publish(alerts, sources)
        self._resolve_zones(alerts)
        self.publish(alerts, sources)
        self._save_cache()
        self._save_last_good()

    def _loop(self):
        while not self.stop_flag.is_set():
            try:
                self.refresh()
            except Exception:
                pass
            self.stop_flag.wait(REFRESH_SECONDS)

    def start(self):
        self._last_alerts, self._last_sources = [], {}
        self.thread = threading.Thread(target=self._loop, daemon=True, name='alerts-service')
        self.thread.start()

    def snapshot(self):
        with self.lock:
            return self.state
