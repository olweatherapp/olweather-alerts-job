"""Germany (Deutscher Wetterdienst, DWD) and Ireland (Met Eireann) official warnings for the alerts job.

Both are normalised into the job's own alert shape (the one ECCC, SMHI and HKO use), with the real warned area, and with two extra things the
licences ask for: the exact source credit ('credit', 'geoCredit') and a 'verbatim' flag meaning the wording, times and levels are the authority's
own and must never be shortened or reworded by a later step.

DWD (https://opendata.dwd.de/weather/alerts/cap/DISTRICT_DWD_STAT/, CAP 1.2, one zip per language, a new batch about every 10 minutes)
  Terms read 2026-11-30: re-use under CC BY 4.0 with the source named; text form 'Quelle: Deutscher Wetterdienst' directly at the information;
  'Wenn vom DWD ausgegebene amtliche Wetterwarnungen veraendert werden, ist der beigegebene Quellvermerk zu loeschen' (if an official warning is
  changed, the source note must be removed), so nothing in a DWD warning is shortened or reworded. Every CAP file carries its own area outlines
  (polygons) and the geodata notice '(c) GeoBasis-DE / BKG 2021 (Daten modifiziert)', which is kept and shown. DWD gives no availability guarantee:
  a failed, malformed or stale batch (file older than 30 minutes, or no date) is a failure of the source, never 'no warnings'.

Met Eireann (https://www.met.ie/Open_Data/json/warning_IRELAND.json)
  Met Eireann Custom Open Data Licence (CC BY 4.0 plus conditions): credit Met Eireann, link the licence, indicate modification, do not materially
  change time of issue, onset, expiry, area, description, severity, certainty, event or headline, keep warnings up to date and REMOVE EXPIRED ONES,
  never imply official status. The JSON carries county codes only, so the warned counties are drawn from Tailte Eireann's county outlines
  (CC BY 4.0, simplified; ie-counties.json, built by server/scripts/build_ie_counties.py). Marine areas (EI805 to EI825) have no boundaries here:
  a marine-only warning has no shape and is never placed on land.

The functions are pure (a clock is passed in) so they can be tested without a network.
"""
import io, json, re, zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

DWD_BASE = 'https://opendata.dwd.de/weather/alerts/cap/DISTRICT_DWD_STAT/'
DWD_ZIP_DE = DWD_BASE + 'Z_CAP_C_EDZW_LATEST_PVW_STATUS_PREMIUMDWD_DISTRICT_DE.zip'
DWD_ZIP_EN = DWD_BASE + 'Z_CAP_C_EDZW_LATEST_PVW_STATUS_PREMIUMDWD_DISTRICT_EN.zip'
MEIE_WARNINGS = 'https://www.met.ie/Open_Data/json/warning_IRELAND.json'
MEIE_LICENCE_URL = 'https://www.met.ie/cms/assets/uploads/2018/05/Met-%C3%89ireann-Open-Data-Custom-Licence_Final.odt'
IE_COUNTIES_FILE = Path(__file__).resolve().parent / 'ie-counties.json'

# The Accept value that makes the job's fetch return {'body': bytes, 'headers': {...}} instead of parsed JSON.
RAW_ACCEPT = 'application/zip, application/json, */*'

DWD_SOURCE = 'DWD'
MEIE_SOURCE = 'Met Éireann'
DWD_CREDIT = 'Quelle: Deutscher Wetterdienst / Source: Deutscher Wetterdienst'
DWD_GEO_CREDIT = '© GeoBasis-DE / BKG 2021 (Daten modifiziert)'
DWD_LICENCE = 'CC BY 4.0'
DWD_URL = 'https://www.dwd.de/DE/wetter/warnungen/warnWetter_node.html'
MEIE_CREDIT = 'Source: Met Éireann (met.ie). Copyright Met Éireann. Licence: CC BY 4.0 with the Met Éireann Custom Open Data Licence.'
MEIE_COUNTY_CREDIT = 'County outlines: © Tailte Éireann, CC BY 4.0, simplified by OLWeather.'
MEIE_URL = 'https://www.met.ie/warnings'

MATCH_TOLERANCE = 0.002            # degrees (about 200 m): the outline used to decide whether a place is inside a district
DRAW_TOLERANCE = 0.008             # degrees (about 800 m; DWD district outlines have a point every 0.5 to 2 km, and the website file would otherwise grow by 600 KB): the drawing outline of a DWD district is thinned like every other source's; texts are never touched
MAX_AGE_SECONDS = 30 * 60          # a batch older than this is not trusted
MAX_ZIP_BYTES = 3_000_000
MAX_ENTRIES, MAX_ENTRY_BYTES, MAX_TOTAL_BYTES = 400, 4_000_000, 16_000_000
MAX_TEXT = 6000                    # a safety cap far above any real warning; a text longer than this is a malformed feed, not shortened
SEVERITIES = {'Extreme', 'Severe', 'Moderate', 'Minor'}
CAP = '{urn:oasis:names:tc:emergency:cap:1.2}'


# ---------------------------------------------------------------- shared helpers
def _utc(value):
    """ISO time in UTC with a Z, or None."""
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _epoch(iso):
    return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp() if iso else None


def _severity(value):
    return value if value in SEVERITIES else 'Unknown'


def _round_ring(ring, digits=4):
    return [[round(x, digits), round(y, digits)] for x, y in ring]


# ---------------------------------------------------------------- Germany
def _read_zip(body):
    """Every .xml file of a zip as text. Limits are checked before anything is inflated; anything odd raises ValueError."""
    if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_ZIP_BYTES:
        raise ValueError('DWD: answer is not a zip of a sensible size')
    try:
        z = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile:
        raise ValueError('DWD: not a zip file')
    infos = z.infolist()
    if len(infos) > MAX_ENTRIES or any(i.file_size > MAX_ENTRY_BYTES for i in infos) or sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
        raise ValueError('DWD: zip is too large')
    out = []
    for info in infos:
        if info.is_dir() or not info.filename.lower().endswith('.xml'):
            continue
        data = z.read(info)
        if len(data) != info.file_size:
            raise ValueError('DWD: zip entry does not match its directory')
        out.append(data.decode('utf-8'))
    return out


def parse_cap(xml_text):
    """One CAP alert as a dict, read with the standard parser after refusing any DOCTYPE or ENTITY (no entity expansion is ever attempted)."""
    if '<!DOCTYPE' in xml_text or '<!ENTITY' in xml_text:
        raise ValueError('CAP: DOCTYPE and ENTITY are not accepted')
    try:
        root = ET.fromstring(xml_text.lstrip('﻿'))
    except ET.ParseError as error:
        raise ValueError('CAP: not well-formed XML (%s)' % error)
    if root.tag != CAP + 'alert':
        raise ValueError('CAP: not an alert')

    def text(node, tag):
        child = node.find(CAP + tag)
        return child.text if child is not None and child.text and child.text.strip() else None

    ident = text(root, 'identifier')
    if not ident:
        raise ValueError('CAP: alert without an identifier')
    infos = []
    for info in root.findall(CAP + 'info'):
        codes = {}
        for ec in info.findall(CAP + 'eventCode'):
            codes[text(ec, 'valueName')] = text(ec, 'value')
        areas = []
        for area in info.findall(CAP + 'area'):
            geocodes = {text(g, 'valueName'): text(g, 'value') for g in area.findall(CAP + 'geocode')}
            areas.append({'name': text(area, 'areaDesc') or '', 'cell': geocodes.get('WARNCELLID'),
                          'polygons': [p.text.strip() for p in area.findall(CAP + 'polygon') if p.text and p.text.strip()]})
        infos.append({'language': text(info, 'language'), 'event': text(info, 'event'), 'urgency': text(info, 'urgency'), 'severity': text(info, 'severity'),
                      'certainty': text(info, 'certainty'), 'effective': text(info, 'effective'), 'onset': text(info, 'onset'), 'expires': text(info, 'expires'),
                      'headline': text(info, 'headline'), 'description': text(info, 'description'), 'instruction': text(info, 'instruction'),
                      'codes': codes, 'areas': areas})
    return {'id': ident, 'sent': text(root, 'sent'), 'status': text(root, 'status'), 'msgType': text(root, 'msgType'),
            'references': (text(root, 'references') or '').split(), 'infos': infos}


def _base_id(identifier):
    return re.sub(r'\.(DEU|ENG|FRA|ESP|MUL)$', '', identifier)


def ring_from_cap_polygon(polygon):
    """'lat,lon lat,lon ...' as a closed ring of [lon, lat]. Raises ValueError for a bad coordinate or fewer than three points."""
    ring = []
    for token in polygon.split():
        parts = token.split(',')
        if len(parts) != 2:
            raise ValueError('DWD: bad polygon coordinate')
        try:
            lat, lon = float(parts[0]), float(parts[1])
        except ValueError:
            raise ValueError('DWD: bad polygon coordinate')
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('DWD: polygon coordinate out of range')
        if not ring or ring[-1] != (lon, lat):
            ring.append((lon, lat))
    if ring and ring[0] != ring[-1]:
        ring.append(ring[0])
    if len(ring) < 4:
        raise ValueError('DWD: polygon with fewer than three points')
    return ring


DWD_KIND = {'THUNDERSTORM': 'thunder', 'TORNADO': 'thunder', 'HAIL': 'thunder', 'WIND': 'wind', 'RAIN': 'flood', 'FLOOD': 'flood', 'STORMSURGE': 'flood',
            'STORM_SURGE': 'flood', 'SNOWFALL': 'winter', 'SNOWDRIFT': 'winter', 'FROST': 'winter', 'BLACK_ICE': 'winter', 'SLIPPERINESS': 'winter',
            'FOG': 'haze', 'HEAT': 'heat'}


def normalize_dwd(german_xml, english_xml, simplify, now):
    """One alert per DWD warning (all its districts together). German is the published original; DWD's own English is carried beside it.

    [simplify] is the job's ring simplifier (ring, tol) -> ring, applied to the drawing outlines only. Wording, times, levels and area names
    are never altered or shortened. Expired warnings, test and exercise messages and messages replaced by an update are left out.
    """
    de = [parse_cap(x) for x in german_xml]
    en = {_base_id(c['id']): c for c in (parse_cap(x) for x in english_xml)}
    replaced = set()
    for cap in de:
        for ref in cap['references']:
            parts = ref.split(',')
            if len(parts) >= 2:
                replaced.add(_base_id(parts[1]))
    out = []
    for cap in de:
        base = _base_id(cap['id'])
        info = cap['infos'][0] if cap['infos'] else None
        if info is None or not info['severity'] or not info['event'] or not info['areas']:
            raise ValueError('DWD: warning without event, severity or area')
        if cap['status'] != 'Actual' or cap['msgType'] == 'Cancel' or base in replaced:
            continue
        ends = _utc(info['expires'])
        if ends is not None and _epoch(ends) <= now:
            continue                       # expired: never shown
        names, polys, cells = [], [], []
        for area in info['areas']:
            names.append(area['name'])
            fine = []
            for p in area['polygons']:
                ring = ring_from_cap_polygon(p)
                simple = simplify(ring, DRAW_TOLERANCE)
                if simple:
                    polys.append([_round_ring(simple)])
                # The finer outline (about 200 m) is what the Worker matches a place against, through the Germany file; the one above is for drawing.
                matching = simplify(ring, MATCH_TOLERANCE, 4)
                if matching:
                    fine.append(_round_ring(matching))
            cells.append({'id': area['cell'] or ('n:' + area['name']), 'n': area['name'], 'p': fine})
        english = en.get(base)
        e = english['infos'][0] if english and english['infos'] else None
        group = info['codes'].get('GROUP')
        short = re.sub(r'^2\.49\.0\.0\.276\.0\.DWD\.PVW\.', '', base)
        headline = (e and e['headline']) or info['headline']
        description = (e['description'] if e else info['description']) or ''
        instruction = (e['instruction'] if e else info['instruction']) or None
        if len(description) > MAX_TEXT or (instruction and len(instruction) > MAX_TEXT):
            raise ValueError('DWD: warning text unexpectedly long')
        native = {'lang': 'de', 'event': info['event'], 'headline': info['headline'], 'summary': info['description'] or '', 'instruction': info['instruction']}
        out.append({
            'id': 'dwd:' + short, 'source': DWD_SOURCE, 'issuer': 'Deutscher Wetterdienst (DWD)', 'event': headline or info['event'], 'kind': DWD_KIND.get((group or '').upper(), 'other'),
            'severity': _severity(info['severity']), 'urgency': info['urgency'] or 'Unknown', 'certainty': info['certainty'] or 'Unknown',
            'onset': _utc(info['onset']) or _utc(info['effective']), 'ends': ends, 'issued': _utc(cap['sent']), 'updated': _utc(cap['sent']) if cap['msgType'] == 'Update' else None,
            'headline': headline, 'area': '; '.join(names), 'summary': description, 'instruction': instruction, 'url': DWD_URL,
            'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'official' if polys else 'none', 'level': info['severity'].lower(),
            'credit': DWD_CREDIT, 'geoCredit': info['codes'].get('LICENSE') or DWD_GEO_CREDIT, 'licence': DWD_LICENCE, 'lang': 'en' if e else 'de',
            'native': native, 'verbatim': True,
            # Private (leading underscore): kept out of the shared files, used only to build the Germany file the Worker reads.
            '_cells': cells, '_meta': {'providerAlertId': base, 'status': cap['status'], 'msgType': cap['msgType'], 'references': cap['references']},
        })
    return out


def dwd_alerts(fetch, simplify, now):
    """Downloads both batches through [fetch] (called with RAW_ACCEPT) and normalises them. Raises ValueError for anything that must not read as
    'no warnings': a failed download, an unreadable archive, a malformed warning, or a batch whose file is older than 30 minutes or has no date."""
    answers = []
    for url in (DWD_ZIP_DE, DWD_ZIP_EN):
        answer = fetch(url, 40, RAW_ACCEPT)
        if not isinstance(answer, dict) or not isinstance(answer.get('body'), (bytes, bytearray)):
            raise ValueError('DWD: unexpected answer')
        answers.append(answer)
    stamp = (answers[0].get('headers') or {}).get('last-modified')
    try:
        modified = parsedate_to_datetime(stamp).timestamp() if stamp else None
    except (TypeError, ValueError):
        modified = None
    if modified is None:
        raise ValueError('DWD: the batch does not say when it was published')
    if now - modified > MAX_AGE_SECONDS:
        raise ValueError('DWD: the batch is older than 30 minutes')
    return normalize_dwd(_read_zip(answers[0]['body']), _read_zip(answers[1]['body']), simplify, now)


# ---------------------------------------------------------------- Ireland
def load_ie_counties(path=IE_COUNTIES_FILE):
    """{code: {'name', 'polygons'}} from the county outline file. Raises when the file is missing or wrong (Ireland is then a source failure)."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    counties = {c['code']: c for c in data['counties']}
    if len(counties) != 26:
        raise ValueError('Irish county outlines: expected 26 counties')
    return counties


def html_to_text(html):
    """Only the formatting of Met Eireann's HTML description is removed: paragraphs and list items keep their line breaks and wording."""
    t = re.sub(r'<\s*br\s*/?>', '\n', html, flags=re.I)
    t = re.sub(r'</\s*(p|div|h[1-6])\s*>', '\n\n', t, flags=re.I)
    t = re.sub(r'<\s*(ul|ol)[^>]*>', '\n', t, flags=re.I)
    t = re.sub(r'</\s*(ul|ol)\s*>', '\n\n', t, flags=re.I)
    t = re.sub(r'<\s*li[^>]*>', '\n• ', t, flags=re.I)
    t = re.sub(r'</\s*li\s*>', '', t, flags=re.I)
    t = re.sub(r'<[^>]*>', '', t)
    import html as html_lib
    t = html_lib.unescape(t)
    t = '\n'.join(line.rstrip() for line in t.split('\n'))
    t = re.sub(r'\n+(\n• )', r'\1', t)
    t = re.sub(r'\n{3,}', '\n\n', t)
    return t.strip('\n')


MEIE_KIND = (('thunder', 'thunder'), ('rain', 'flood'), ('snow', 'winter'), ('fog', 'haze'), ('high temp', 'heat'), ('heat', 'heat'), ('low temp', 'winter'),
             ('ice', 'winter'), ('frost', 'winter'), ('coastal', 'flood'), ('surge', 'flood'), ('flood', 'flood'), ('fire', 'fire'), ('wind', 'wind'),
             ('gale', 'wind'), ('storm', 'wind'), ('craft', 'wind'))


def normalize_met_eireann(rows, counties, now):
    """One alert per Met Eireann warning. Raises ValueError for anything malformed (never a silent empty list). Expired warnings are removed."""
    if not isinstance(rows, list):
        raise ValueError('Met Eireann: malformed answer')
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Met Eireann: malformed warning')
        cap_id, headline, severity = row.get('capId'), row.get('headline'), row.get('severity')
        ends = _utc(row.get('expiry'))
        regions = row.get('regions')
        if not (isinstance(cap_id, str) and cap_id.strip() and isinstance(headline, str) and headline.strip() and isinstance(severity, str) and ends
                and isinstance(regions, list) and all(isinstance(r, str) and r.strip() for r in regions)):
            raise ValueError('Met Eireann: warning without its identifier, headline, severity, expiry or regions')
        if _epoch(ends) <= now:
            continue                       # expired warnings must be removed
        status = row.get('status') if isinstance(row.get('status'), str) else None
        if status and re.search(r'cancel', status, re.I):
            continue
        named = sorted((counties[r] for r in regions if r in counties), key=lambda c: c['name'])
        polys = [[[[round(p[0], 4), round(p[1], 4)] for p in ring] for ring in poly] for c in named for poly in c['polygons']]
        kind_source = str(row.get('type') or '').lower()
        kind = next((k for needle, k in MEIE_KIND if needle in kind_source), 'other')
        description = row.get('description') if isinstance(row.get('description'), str) else ''
        level = row.get('level')
        out.append({
            'id': 'meie:' + cap_id, 'source': MEIE_SOURCE, 'issuer': 'Met Éireann (the Irish Meteorological Service)', 'event': headline, 'kind': kind,
            'severity': _severity(severity), 'urgency': 'Unknown', 'certainty': row.get('certainty') if isinstance(row.get('certainty'), str) else 'Unknown',
            'onset': _utc(row.get('onset')), 'ends': ends, 'issued': _utc(row.get('issued')), 'updated': _utc(row.get('updated')),
            'headline': headline, 'area': '; '.join(c['name'] for c in named), 'summary': html_to_text(description), 'instruction': None, 'url': MEIE_URL,
            'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'regions' if polys else 'none',
            'level': ('status ' + level.lower()) if isinstance(level, str) else None,
            'credit': MEIE_CREDIT, 'geoCredit': MEIE_COUNTY_CREDIT if polys else None, 'licence': MEIE_LICENCE_URL, 'lang': 'en', 'verbatim': True,
        })
    return out


def met_eireann_alerts(fetch, now, counties=None):
    """Reads the live JSON through [fetch] and normalises it. A copy the CDN says is older than 30 minutes is refused."""
    answer = fetch(MEIE_WARNINGS, 30, RAW_ACCEPT)
    if not isinstance(answer, dict) or not isinstance(answer.get('body'), (bytes, bytearray)) or len(answer['body']) > 1_000_000:
        raise ValueError('Met Eireann: unexpected answer')
    age = (answer.get('headers') or {}).get('age')
    if age is not None:
        try:
            too_old = float(age) > MAX_AGE_SECONDS
        except ValueError:
            too_old = False
        if too_old:
            raise ValueError('Met Eireann: the copy is older than 30 minutes')
    try:
        rows = json.loads(bytes(answer['body']).decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError):
        raise ValueError('Met Eireann: not valid JSON')
    return normalize_met_eireann(rows, counties if counties is not None else load_ie_counties(), now)


# ---------------------------------------------------------------- the Germany file (read by the Worker; the Worker never opens DWD's zip)
DE_SCHEMA = 'olweather.alerts-de.v1'


def _box(rings):
    xs = [p[0] for ring in rings for p in ring]
    ys = [p[1] for ring in rings for p in ring]
    return [min(xs), min(ys), max(xs), max(ys)] if xs else None


def build_de_file(alerts, source, generated_at):
    """The small file the Worker reads for a place in Germany: every DWD warning with its text exactly as published, its districts, and the finer
    outline of each district (stored once, shared by the warnings that name it). [source] is the job's status for DWD in this run:
    {'ok', 'stale', 'unavailable', 'lastOkAt', 'fetchedAt'}. A run that could not read DWD says so here, so the Worker answers 'unavailable'.
    """
    cells, out = {}, []
    for a in alerts:
        if a.get('source') != DWD_SOURCE:
            continue
        ids, rings = [], []
        for c in a['_cells']:
            ids.append(c['id'])
            cells.setdefault(c['id'], {'n': c['n'], 'p': c['p']})
            rings.extend(c['p'])
        meta = a['_meta']
        out.append({
            'id': a['id'], 'providerAlertId': meta['providerAlertId'], 'status': meta['status'], 'msgType': meta['msgType'], 'references': meta['references'],
            'severity': a['severity'], 'urgency': a['urgency'], 'certainty': a['certainty'], 'onset': a['onset'], 'ends': a['ends'], 'issued': a['issued'],
            'updated': a.get('updated'), 'cells': ids, 'box': _box(rings),
            'de': {'event': a['native']['event'], 'headline': a['native']['headline'], 'description': a['native']['summary'], 'instruction': a['native']['instruction']},
            'en': {'event': None, 'headline': a['headline'], 'description': a['summary'], 'instruction': a['instruction']} if a.get('lang') == 'en' else None,
            'group': a.get('kind'), 'geoCredit': a['geoCredit'],
        })
    return {'schema': DE_SCHEMA, 'generatedAt': generated_at, 'source': source, 'credit': DWD_CREDIT, 'cells': cells, 'alerts': out}
