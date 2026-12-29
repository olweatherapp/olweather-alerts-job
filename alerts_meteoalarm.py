"""MeteoAlarm (EUMETNET) official warnings for Europe, read from the MeteoAlarm OGC API EDR. OFF until the owner sets METEOALARM_ENABLED=1.

API (public docs read 2026-12-29: https://api.meteoalarm.org/edr/v1/docs/openapi.json, /edr/v1/collections/warnings, /edr/v1/authentication)
  GET /edr/v1/collections/warnings/locations/ALL   (protected: token sent ONLY as 'Authorization: Bearer <token>', never in a URL or a log)
  query: datetime (sent interval, REQUIRED, both ends, under 24 h live), active (interval; the live API needs both ends), awareness_level ('4; red; Extreme'), page.
  answer: GeoJSON FeatureCollection, metadata {page, page_size, total_count, total_pages}. One feature per CAP <info> x <area> x geometry.
  A feature carries ids, countryCode, geometryType ('exact' | 'bbox' | 'no_geometry'), indexInfo, referencedAlertIds, supersededByAlertId and
  links: rel 'xml' (CAP 1.2 file), rel 'json', rel 'geometry' (exact outline). Event, level, times and text live ONLY in the CAP file.
  A 'bbox' outline is a rectangle around the area and is never drawn: the exact outline is fetched from the 'geometry' link instead.

Licence: CC BY 4.0, "Data provided by EUMETNET members." Every alert names MeteoAlarm / EUMETNET members and the national service (CAP senderName).

Countries with their own national feed in this job (DE DWD, IE Met Eireann, SE SMHI, NO MET Norway) are skipped, so a warning is never shown twice.
Nothing is guessed: a failed or incomplete index, or an index whose CAP files could not be read at all, raises (the source is unavailable,
never "no warnings").
"""
import gzip, html, os, re, time, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone

import alerts_cap_feeds as capf

SOURCE = 'MeteoAlarm'
API = 'https://api.meteoalarm.org/edr/v1/collections/warnings/locations/ALL'
ISSUER = 'MeteoAlarm / EUMETNET members'
CREDIT = 'Source: MeteoAlarm. Data provided by EUMETNET members. Licence: CC BY 4.0.'
LICENCE = 'https://creativecommons.org/licenses/by/4.0/'
URL = 'https://meteoalarm.org/'
# Self-prompt rows (owner rule 2026-12-22). All limits below: WHERE this file, feeds meteoalarm_alerts -> alerts_service._collect -> both KV files;
# WHO: website Earth-Lens and app map users in Europe once the flag is on. STATUS: unsourced, owner decision (no MeteoAlarm rate limit is published).
DETAIL_HOSTS = {'storage.meteoalarm.org'}       # CAP files and outlines are fetched only from here, WITHOUT the token (unverified whether storage needs one)
LEVELS = ('4; red; Extreme', '3; orange; Severe', '2; yellow; Moderate')   # values as listed in /edr/v1/collections/warnings; red first so capped detail fetches serve red first. Green (1) is not a warning and is not asked for
SENT_DAYS = 14             # days: the required 'datetime' (sent) window. A warning sent earlier and still active would be missed; unsourced, owner decision
SENT_WINDOW = timedelta(hours=23)   # one sent interval per request: the API refuses 24 hours or more ('invalid sent_range: daterange must be less than 24 hours', live 2026-12-29); 23 h leaves margin
ACTIVE_DAYS = 7            # days: end of the 'active' window. The API refuses an open end ('invalid active: invalid to date', live 2026-12-29); a warning starting later is picked up on a later run. Unsourced, owner decision
MAX_INDEX_PAGES = 120       # pages per run over all levels (100 features each); more than this RAISES (a cut list must never look complete)
MAX_NEW_DOCS = 150         # new CAP files per run; the rest follow in the next runs (each file is read once, then cached by cap-docs.json)
MAX_NEW_GEOMETRIES = 150   # new exact outlines per run; same rule
TIME_BUDGET = 150          # seconds for this whole reader: the job is killed at 10 minutes, which would take every other feed with it
INDEX_TIMEOUT, DETAIL_TIMEOUT, RETRY_PAUSE = 40, 20, 2   # seconds
SKIP_COUNTRIES = {'DE', 'IE', 'SE', 'NO'}   # own national feed in this job (DWD, Met Eireann, SMHI, MET Norway); behaviour of those feeds is unchanged
# MeteoAlarm awareness levels (CAP profile v2.0, values as the collection lists them) on the job's severity scale: the same colour rule MET Norway uses here.
LEVEL_SEVERITY = {'1': 'Minor', '2': 'Moderate', '3': 'Severe', '4': 'Extreme'}
LEVEL_COLOUR = {'1': 'green', '2': 'yellow', '3': 'orange', '4': 'red'}
# awareness_type number -> the job's map animation family (decorative only, never intensity) and an English name when the CAP file has no <event>.
# 1-10, 12 follow the MET Norway table in alerts_service.hazard_kind; 13-15 added from the collection's list (11 is not in that list).
TYPES = {'1': ('wind', 'Wind'), '2': ('winter', 'Snow/Ice'), '3': ('thunder', 'Thunderstorm'), '4': ('haze', 'Fog'), '5': ('heat', 'High temperature'),
         '6': ('winter', 'Low temperature'), '7': ('flood', 'Coastal event'), '8': ('fire', 'Forest fire'), '9': ('ground', 'Avalanches'),
         '10': ('flood', 'Rain'), '12': ('flood', 'Flooding'), '13': ('flood', 'Rain/Flood'), '14': ('flood', 'Marine hazard'), '15': ('other', 'Drought')}


def token():
    return (os.environ.get('METEOALARM_TOKEN') or '').strip()   # strip: a trailing newline makes http.client raise with the token in the message


def enabled():
    return os.environ.get('METEOALARM_ENABLED', '').strip() == '1'


def _host(url):
    return (urllib.parse.urlsplit(url or '').hostname or '').lower()


def _get(fetch, url, timeout, accept, secret=None):
    """One fetch, retried once after a short pause unless the server refused (4xx). Errors never carry the token."""
    for attempt in (0, 1):
        try:
            if secret:
                return fetch(url, timeout, accept, auth='Bearer ' + secret)
            return fetch(url, timeout, accept)
        except Exception as error:
            refused = isinstance(error, urllib.error.HTTPError) and 400 <= error.code < 500
            if attempt or refused:
                message = str(error)
                if isinstance(error, urllib.error.HTTPError):   # the reply body names the refused parameter; first 300 bytes only
                    try:
                        body = error.read(4096)
                        if body[:2] == b'\x1f\x8b':   # the server gzips error replies too
                            body = gzip.decompress(body)
                        message += ' ' + body[:300].decode('utf-8', 'replace')
                    except Exception:
                        pass
                if secret:
                    message = message.replace(secret, '***')
                raise RuntimeError(message[:400]) from None
            time.sleep(RETRY_PAUSE)


def sent_windows(now):
    """Back-to-back sent intervals of SENT_WINDOW covering SENT_DAYS, newest first. The API refuses a sent range of 24 hours or more."""
    start, end, out = now - timedelta(days=SENT_DAYS), now, []
    while end > start:
        out.append((max(start, end - SENT_WINDOW), end))
        end = out[-1][0]
    return out


def index_features(fetch, secret, now, deadline, stats=None):
    """Every warning feature active now or later (red, orange, yellow), deduplicated by feature id. Raises on any failed or cut page.
    Per level (red first, so capped detail fetches serve red first; the index itself carries no level), every sent window in turn."""
    seen, out, pages = set(), [], 0
    active = capf._iso(now) + '/' + capf._iso(now + timedelta(days=ACTIVE_DAYS))
    per_window = {}
    for level in LEVELS:
        for w_start, w_end in sent_windows(now):
            sent = '%s/%s' % (capf._iso(w_start), capf._iso(w_end))
            page, total = 1, 1
            while page <= total:
                pages += 1
                if pages > MAX_INDEX_PAGES:
                    raise ValueError('MeteoAlarm index larger than %d pages: incomplete' % MAX_INDEX_PAGES)
                if time.monotonic() > deadline:
                    raise TimeoutError('MeteoAlarm index not read within the time budget')
                # Spaces as %20 and the interval '/' and ':' literal, as in the API's own examples.
                query = urllib.parse.urlencode({'datetime': sent, 'active': active, 'awareness_level': level, 'page': page},
                                               safe=':/', quote_via=urllib.parse.quote)
                answer = _get(fetch, API + '?' + query, INDEX_TIMEOUT, 'application/geo+json, application/json', secret)
                if answer is None:   # HTTP 204 No Content (live 2026-12-29): nothing in this window at this level
                    break
                if not isinstance(answer, dict) or not isinstance(answer.get('features'), list):
                    raise ValueError('MeteoAlarm answer malformed')
                meta = answer.get('metadata') or {}
                total = meta.get('total_pages')
                if not isinstance(total, int):
                    if answer['features']:
                        raise ValueError('MeteoAlarm answer without total_pages: cannot tell whether the list is complete')
                    total = page
                for f in answer['features']:
                    fid = isinstance(f, dict) and (f.get('id') or (f.get('properties') or {}).get('OBJECTID'))
                    if fid and fid not in seen:
                        seen.add(fid)
                        out.append(f)
                        per_window[capf._iso(w_end)[5:13]] = per_window.get(capf._iso(w_end)[5:13], 0) + 1
                page += 1
    if stats is not None:
        stats.update(index_requests=pages, per_window=per_window)
    return out


def _link(feature, rel):
    for link in feature.get('links') or []:
        if isinstance(link, dict) and link.get('rel') == rel and _host(link.get('href')) in DETAIL_HOSTS:
            return link['href']
    return None


def _params(block):
    out = {}
    for p in re.findall(r'<(?:cap:)?parameter>(.*?)</(?:cap:)?parameter>', block, re.S):
        name, value = capf._text(p, 'valueName'), capf._text(p, 'value')
        if name:
            out[name] = value or ''
    return out


def _raw(block, name):
    """Text of one CAP element with its line breaks kept (verbatim fields); other whitespace runs become one space."""
    m = re.search(r'<(?:cap:)?' + name + r'>(.*?)</(?:cap:)?' + name + '>', block, re.S)
    if not m:
        return None
    value = html.unescape(re.sub(r'<!\[CDATA\[|\]\]>', '', m.group(1)))
    lines = [re.sub(r'[ \t\r\f\v]+', ' ', line).strip() for line in value.split('\n')]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip() or None


def parse_cap(text):
    """CAP 1.2 file with the MeteoAlarm profile -> head fields + one entry per <info> (in file order, which is the features' indexInfo).
    Raises for anything that is not a CAP alert (an HTML error page with a 200, a cut file), so it is never cached; None for a non-Actual alert."""
    text = str(text or '')
    if '<!DOCTYPE' in text or '<!ENTITY' in text:
        raise ValueError('MeteoAlarm CAP: DOCTYPE and ENTITY are not accepted')
    if not re.search(r'<(?:cap:)?alert[\s>]', text):
        raise ValueError('MeteoAlarm CAP: not a CAP alert')
    blocks = re.findall(r'<(?:cap:)?info>(.*?)</(?:cap:)?info>', text, re.S)
    if not blocks:
        raise ValueError('MeteoAlarm CAP: alert without <info>')
    head = re.split(r'<(?:cap:)?info>', text, 1)[0]
    if capf._text(head, 'status') != 'Actual':
        return None
    refs = [r.split(',')[1] for r in (capf._text(head, 'references') or '').split() if len(r.split(',')) >= 2]
    infos = []
    for block in blocks:
        p = _params(block)
        area_blocks = re.findall(r'<(?:cap:)?area>(.*?)</(?:cap:)?area>', block, re.S)
        areas = [a for a in (capf._text(b, 'areaDesc') for b in area_blocks) if a]
        # language-neutral key of the warned area: translations share it, a block for another region does not
        where = sorted(set(re.findall(r'<(?:cap:)?value>([^<]*)</(?:cap:)?value>', ''.join(re.findall(r'<(?:cap:)?geocode>.*?</(?:cap:)?geocode>', block, re.S))))
                       | {capf._text(b, 'polygon') or '' for b in area_blocks})
        onset = capf._utc(capf._text(block, 'onset')) or capf._utc(capf._text(block, 'effective')) or capf._utc(capf._text(head, 'sent'))
        infos.append({
            'language': capf._text(block, 'language') or '', 'event': capf._text(block, 'event'), 'severity': capf._text(block, 'severity'),
            'urgency': capf._text(block, 'urgency'), 'certainty': capf._text(block, 'certainty'), 'onset': capf._iso(onset),
            'expires': capf._iso(capf._utc(capf._text(block, 'expires'))), 'headline': capf._text(block, 'headline'),
            'description': _raw(block, 'description'), 'instruction': _raw(block, 'instruction'), 'sender': capf._text(block, 'senderName'),
            'level': (p.get('awareness_level') or '').split(';')[0].strip(), 'type': (p.get('awareness_type') or '').split(';')[0].strip(),
            'area': ', '.join(dict.fromkeys(areas)), 'where': '|'.join(where),
        })
    return {'identifier': capf._text(head, 'identifier'), 'sent': capf._iso(capf._utc(capf._text(head, 'sent'))), 'msgType': capf._text(head, 'msgType'),
            'references': refs, 'infos': infos}


def _geometry_of(answer):
    """GeoJSON Geometry, Feature or FeatureCollection -> list of Polygon/MultiPolygon geometries."""
    if not isinstance(answer, dict):
        return []
    if answer.get('type') == 'FeatureCollection':
        return [g for f in answer.get('features') or [] for g in _geometry_of(f)]
    if answer.get('type') == 'Feature':
        return _geometry_of(answer.get('geometry'))
    return [answer] if answer.get('type') in ('Polygon', 'MultiPolygon') else []


def to_alerts(alert_id, doc, features, now, polys_of):
    """One CAP file + its features -> job alerts. <info> blocks that only translate each other (same level, type, times and area codes) become one
    alert (English text when present, else the first); a block with a different level, type, time or area is its own alert. Green (level 1) is
    not a warning and is left out. polys_of(feature) gives a feature's exact outline; it is asked only for the chosen block's features."""
    groups = {}
    for i, info in enumerate(doc['infos']):
        if info['level'] != '1':
            groups.setdefault((info['level'], info['type'], info['onset'], info['expires'], info['where']), []).append(i)
    out = []
    for (level, kind_code, _, _, _), members in groups.items():
        pick = next((i for i in members if doc['infos'][i]['language'].lower().startswith('en')), members[0])
        info = doc['infos'][pick]
        end = capf._utc(info['expires'])
        if end is None or end <= now:
            continue   # expired (or open-ended without an end, which a MeteoAlarm warning must not be): dropped
        polys = [poly for f in features if (f.get('properties') or {}).get('indexInfo', 0) == pick for poly in polys_of(f)]
        sender = info['sender']
        kind, name = TYPES.get(kind_code, ('other', None))
        text = '\n\n'.join(x for x in (info['headline'], info['description']) if x and x != info['event'])
        country = (features[0].get('properties') or {}).get('countryCode') if features else None
        out.append({
            'id': 'meteoalarm:' + alert_id + ('' if len(groups) == 1 else ':%d' % pick), 'source': SOURCE,
            'issuer': ISSUER + (' · ' + sender if sender else ''), 'event': info['event'] or name or 'Warning', 'kind': kind,
            'severity': LEVEL_SEVERITY.get(level) or (info['severity'] if info['severity'] in capf.SEVERITY else 'Unknown'),
            'urgency': info['urgency'] or 'Unknown', 'certainty': info['certainty'] or 'Unknown', 'onset': info['onset'], 'ends': info['expires'],
            'issued': doc.get('sent'), 'headline': info['headline'], 'area': info['area'], 'summary': text, 'instruction': info['instruction'],
            'url': URL, 'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'official' if polys else 'none',
            'level': LEVEL_COLOUR.get(level), 'country': country, 'lang': info['language'] or None,
            'credit': CREDIT, 'geoCredit': None, 'licence': LICENCE, 'verbatim': True,
        })
    return out


def meteoalarm_alerts(fetch, cache, polygons_of, now=None, secret=None):
    """MeteoAlarm warnings in the job's alert shape, or None when there is no token (skipped, one log line). Raises when the source cannot be
    read, so the caller marks it failed. cache: alerts_cap_feeds.CapDocCache (CAP files and outlines are kept there, keys 'ma:')."""
    secret = secret if secret is not None else token()
    if not secret:
        print('MeteoAlarm: no token, skipped')
        return None
    now = now or datetime.now(timezone.utc)
    deadline = time.monotonic() + TIME_BUDGET
    began, stats = time.monotonic(), {'cap_fail': 0, 'geo_fail': 0}
    features = [f for f in index_features(fetch, secret, now, deadline, stats) if not (f.get('properties') or {}).get('supersededByAlertId')]
    by_alert, replaced = {}, set()
    for f in features:
        p = f.get('properties') or {}
        replaced.update(r for r in p.get('referencedAlertIds') or [] if isinstance(r, str))
        codes = set(re.findall(r'[A-Z]{2}', str(p.get('countryCode') or '')))
        if p.get('alertId') and not (codes and codes <= SKIP_COUNTRIES):   # several codes: skipped only when every one has its own feed
            by_alert.setdefault(p['alertId'], []).append(f)
    budget = {'docs': MAX_NEW_DOCS, 'geo': MAX_NEW_GEOMETRIES}
    # 1. CAP files (each read once, then cached)
    read, docs = 0, []
    for alert_id, feats in by_alert.items():
        if alert_id in replaced:
            continue
        cap_url = _link(feats[0], 'xml') or _link(feats[0], 'canonical')
        if not cap_url:
            continue
        entry = cache.docs.get('ma:cap:' + cap_url)
        if entry is None and budget['docs'] > 0 and time.monotonic() < deadline:
            budget['docs'] -= 1
            try:
                entry = {'t': time.time(), 'doc': parse_cap(_get(fetch, cap_url, DETAIL_TIMEOUT, 'application/cap+xml, application/xml, text/xml'))}
                cache.docs['ma:cap:' + cap_url] = entry
            except Exception:
                stats['cap_fail'] += 1
                entry = None   # not cached: tried again next run
        if not entry:
            continue
        read += 1
        if entry.get('doc'):
            docs.append((alert_id, dict(entry['doc'], expires=max((i['expires'] or '' for i in entry['doc']['infos']), default=None) or None), feats))
    if by_alert and not read:
        raise ValueError('MeteoAlarm: no CAP file could be read')   # features but no details is a failure, never an all-clear

    # 2. outlines, only for the warnings and language blocks that are kept
    def polys_of(f):
        if (f.get('properties') or {}).get('geometryType') == 'exact':
            return [poly for g in _geometry_of(f.get('geometry')) for poly in polygons_of(g)]
        geo_url = _link(f, 'geometry')   # 'bbox' (never drawn) or 'no_geometry': the exact outline, when there is one
        if not geo_url:
            return []
        geo = cache.docs.get('ma:geo:' + geo_url)
        if geo is None and budget['geo'] > 0 and time.monotonic() < deadline:
            budget['geo'] -= 1
            try:
                polys = [poly for g in _geometry_of(_get(fetch, geo_url, DETAIL_TIMEOUT, 'application/geo+json, application/json')) for poly in polygons_of(g)]
            except Exception:
                stats['geo_fail'] += 1
                polys = []
            if polys:   # an empty or odd answer is not cached, so it cannot hide the area for days
                geo = cache.docs['ma:geo:' + geo_url] = {'t': time.time(), 'polys': polys}
        return (geo or {}).get('polys') or []

    keep = {id(d) for d in capf.current_docs([d for _, d, _ in docs], now)}   # cancellations, replaced (CAP <references>) and repeated files
    out = []
    for alert_id, d, feats in docs:
        if id(d) in keep:
            out.extend(to_alerts(alert_id, d, feats, now, polys_of))
    # One log line per run (no token, public counts only): the evidence for SENT_DAYS and for whether the detail host answers from GitHub.
    print('MeteoAlarm: %d index requests, %d features, %d warnings, CAP read %d (new %d, failed %d), outlines new %d (failed %d), budget left %d/%d, %.0fs; features by sent window end %s'
          % (stats.get('index_requests', 0), len(features), len(by_alert), read, MAX_NEW_DOCS - budget['docs'], stats['cap_fail'],
             MAX_NEW_GEOMETRIES - budget['geo'], stats['geo_fail'], budget['docs'], budget['geo'], time.monotonic() - began, stats.get('per_window', {})))
    return out
