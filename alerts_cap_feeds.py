"""Official CAP warning feeds that publish the warned area as a polygon: Brazil (INMET), Mexico (SMN) and South Africa (SAWS).

Each feed is an index (RSS or Atom) that links one CAP 1.2 file per warning. Only recent index entries are opened, and each CAP file is
read once and kept in alerts-cache/cap-docs.json (a CAP file never changes once published), so a 5-minute run fetches only new files.
What is drawn is exactly the issuer's own polygon; a warning without one is left out of the map (nothing is guessed).
Replaced warnings (named in a later file's <references>), cancellations and expired warnings are dropped.

XML is read with regular expressions only (no XML parser, so no entity expansion), like SACHET in alerts_service.py.
"""
import html, json, re, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Sources written to the public file. SAWS waits for its terms (CAP scope Restricted). SMN Mexico is off: its index did not
# answer within 90 s in any run on 2026-12-17; switch it back on once it answers reliably.
PUBLISHED = {'INMET'}

FEEDS = (
    {'source': 'INMET', 'issuer': 'INMET (Instituto Nacional de Meteorologia)', 'index': 'https://apiprevmet3.inmet.gov.br/avisos/rss', 'kind': 'inmet',
     'url': 'https://alertas2.inmet.gov.br/', 'credit': 'Source: INMET, Brazil'},
    {'source': 'SMN Mexico', 'issuer': 'Servicio Meteorológico Nacional (SMN)', 'index': 'https://smn.conagua.gob.mx/tools/PHP/feedsmn/cap.php', 'kind': 'atom', 'slow': True,
     'url': 'https://smn.conagua.gob.mx/', 'credit': 'Source: Servicio Meteorológico Nacional (SMN), CC BY 4.0'},
    {'source': 'SAWS', 'issuer': 'South African Weather Service', 'index': 'https://caps.weathersa.co.za/Home/RssFeed', 'kind': 'saws',
     'url': 'https://www.weathersa.co.za/', 'credit': 'Source: South African Weather Service'},
)
MAX_AGE_DAYS = 3          # index entries older than this are not opened (a warning lasts hours to a few days)
MAX_NEW_PER_RUN = 40      # new CAP files fetched per source per run; the rest follow in the next runs
DOC_TTL = 8 * 86400       # cached CAP files are forgotten after this
SEVERITY = {'Extreme', 'Severe', 'Moderate', 'Minor'}
ALLOWED_HOSTS = ('apiprevmet3.inmet.gov.br', 'smn.conagua.gob.mx', 'www.weathersa.co.za', 'weathersa.co.za')


def _text(block, name):
    m = re.search(r'<(?:cap:)?' + name + r'>(.*?)</(?:cap:)?' + name + '>', block, re.S)
    if not m:
        return None
    value = html.unescape(re.sub(r'<!\[CDATA\[|\]\]>|<[^>]+>', ' ', m.group(1)))
    return re.sub(r'\s+', ' ', value).strip() or None


def _utc(value):
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if d.tzinfo is None:
        return None
    return d.astimezone(timezone.utc)


def _iso(d):
    return d.strftime('%Y-%m-%dT%H:%M:%SZ') if d else None


def _allowed(url):
    m = re.match(r'https?://([^/]+)/', url or '')
    return bool(m) and m.group(1).lower() in ALLOWED_HOSTS


# ---------------------------------------------------------------- index: which CAP files are recent enough to open
def index_links(kind, text, now):
    """[(cap_url, hint)] of the entries worth opening; hint is a UTC datetime the entry is still relevant until (or newer than)."""
    text = str(text or '')
    cutoff = now - timedelta(days=MAX_AGE_DAYS)
    out = []
    if kind == 'inmet':
        for item in re.findall(r'<item>(.*?)</item>', text, re.S):
            link = _text(item, 'link')
            m = re.search(r'Fim</th><td>(\d{4}-\d{2}-\d{2} \d{2}:\d{2})', item)
            # INMET writes the end in Brasília time (UTC-3); keep it while not ended.
            end = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M').replace(tzinfo=timezone(timedelta(hours=-3))) if m else None
            if link and (end is None or end > now):
                out.append(link)
    elif kind == 'atom':
        for entry in re.findall(r'<entry>(.*?)</entry>', text, re.S):
            m = re.search(r'<link[^>]*type="application/cap\+xml"[^>]*href="([^"]+)"', entry)
            updated = _utc(_text(entry, 'updated'))
            if m and (updated is None or updated > cutoff):
                out.append(html.unescape(m.group(1)))
    elif kind == 'saws':
        for item in re.findall(r'<item>(.*?)</item>', text, re.S):
            link = _text(item, 'link')
            m = re.search(r'_(\d{8})_\d{6}\.xml$', link or '')
            when = datetime.strptime(m.group(1), '%Y%m%d').replace(tzinfo=timezone.utc) if m else None
            if link and (when is None or when > cutoff - timedelta(days=1)):
                out.append(link)
    seen, unique = set(), []
    for link in out:
        link = link.strip()
        if link.startswith('http://'):
            link = 'https://' + link[len('http://'):]
        if link not in seen and _allowed(link):
            seen.add(link)
            unique.append(link)
    return unique


# ---------------------------------------------------------------- one CAP file
def parse_cap_doc(text, parse_polygons):
    """CAP 1.2 file -> dict, or None when it is not a usable public warning. parse_polygons turns the XML into [[ring]] polygons of [lon, lat]."""
    text = str(text or '')
    if '<alert' not in text:
        return None
    head = text.split('<info', 1)[0]
    status, msg_type = _text(head, 'status'), _text(head, 'msgType')
    if status != 'Actual':
        return None
    infos = re.findall(r'<(?:cap:)?info>(.*?)</(?:cap:)?info>', text, re.S)
    if not infos:
        return None
    info = next((i for i in infos if (_text(i, 'language') or '').lower().startswith('en')), infos[0])
    refs = []
    for ref in (_text(head, 'references') or '').split():
        parts = ref.split(',')
        if len(parts) >= 2:
            refs.append(parts[1])
    areas = [a for a in (_text(b, 'areaDesc') for b in re.findall(r'<(?:cap:)?area>(.*?)</(?:cap:)?area>', info, re.S)) if a]
    onset = _utc(_text(info, 'onset')) or _utc(_text(info, 'effective')) or _utc(_text(head, 'sent'))
    return {
        'identifier': _text(head, 'identifier'), 'msgType': msg_type, 'references': refs, 'sent': _iso(_utc(_text(head, 'sent'))),
        'event': _text(info, 'event'), 'severity': _text(info, 'severity'), 'urgency': _text(info, 'urgency'), 'certainty': _text(info, 'certainty'),
        'onset': _iso(onset), 'expires': _iso(_utc(_text(info, 'expires'))), 'headline': _text(info, 'headline'),
        'description': _text(info, 'description'), 'instruction': _text(info, 'instruction'), 'sender': _text(info, 'senderName'),
        'area': ', '.join(dict.fromkeys(areas)), 'polygons': parse_polygons(info),
    }


def current_docs(docs, now):
    """Drop cancellations, expired warnings and every warning a later file replaced (named in its <references>)."""
    replaced = {r for d in docs for r in d.get('references') or []}
    latest = {}
    key = lambda d: d.get('series') or d.get('identifier')
    for d in docs:   # one warning can be published more than once (same identifier, or same SAWS series): keep the newest file
        k = key(d)
        if k and (k not in latest or (d.get('sent') or '') > (latest[k].get('sent') or '')):
            latest[k] = d
    docs = [d for d in docs if key(d) and latest.get(key(d)) is d]
    out = []
    for d in docs:
        if not d.get('identifier') or d['identifier'] in replaced or d.get('msgType') == 'Cancel':
            continue
        end = _utc(d.get('expires'))
        if end is None or end <= now:
            continue
        out.append(d)
    return out


def to_alert(feed, d, url, hazard_kind):
    polys = d.get('polygons') or []
    text = ' '.join(x for x in (d.get('headline'), d.get('description')) if x and x != d.get('event'))
    return {
        'id': feed['source'].lower().replace(' ', '-') + ':' + d['identifier'], 'source': feed['source'], 'issuer': feed['issuer'],
        'event': d.get('event') or 'Alert', 'kind': hazard_kind(feed['source'], d.get('event')),
        'severity': d['severity'] if d.get('severity') in SEVERITY else 'Unknown', 'urgency': d.get('urgency') or 'Unknown',
        'certainty': d.get('certainty') or 'Unknown', 'onset': d.get('onset'), 'ends': d.get('expires'), 'headline': d.get('headline'),
        'area': d.get('area'), 'summary': text[:420], 'instruction': (d.get('instruction') or '')[:300] or None, 'url': feed['url'],
        'polygons': polys, 'zoneIds': [], 'zonesTotal': 0, 'point': None, 'shape': 'official' if polys else 'none',
        'credit': feed['credit'], 'capUrl': url,
    }


# ---------------------------------------------------------------- cache + one source
class CapDocCache:
    def __init__(self, cache_dir):
        self.path = Path(cache_dir) / 'cap-docs.json'
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            now = time.time()
            self.docs = {k: v for k, v in data.items() if isinstance(v, dict) and now - v.get('t', 0) < DOC_TTL}
        except (OSError, ValueError):
            self.docs = {}

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(self.docs, separators=(',', ':')), encoding='utf-8')
            tmp.replace(self.path)
        except OSError:
            pass


SLOW_INDEX_EVERY = 15 * 60   # SMN Mexico's index takes 30-210 s to build: fetched this often, the saved copy used in between
SLOW_INDEX_MAX_AGE = 60 * 60  # an older saved copy is not used: the source is reported unavailable instead


def _index(feed, fetch, cache):
    accept = 'application/rss+xml, application/atom+xml, application/xml, text/xml'
    if not feed.get('slow'):
        return fetch(feed['index'], 40, accept)
    key = 'index:' + feed['index']
    saved = cache.docs.get(key)
    age = time.time() - saved['t'] if saved else None
    if saved and age < SLOW_INDEX_EVERY:
        return saved['index']
    try:
        index = fetch(feed['index'], 90, accept)
    except Exception:
        if saved and age < SLOW_INDEX_MAX_AGE:
            return saved['index']
        raise
    cache.docs[key] = {'t': time.time(), 'index': index}
    return index


def feed_alerts(feed, fetch, cache, parse_polygons, hazard_kind, now=None):
    """Alerts of one feed. Raises when the index cannot be read, so the caller marks the source failed (never "no warnings")."""
    now = now or datetime.now(timezone.utc)
    index = _index(feed, fetch, cache)
    if '<rss' not in index and '<feed' not in index:
        raise ValueError(feed['source'] + ' index malformed')
    links = index_links(feed['kind'], index, now)
    fetched = 0
    docs = []
    for url in links:
        entry = cache.docs.get(url)
        if entry is None:
            if fetched >= MAX_NEW_PER_RUN:
                continue
            fetched += 1
            try:
                doc = parse_cap_doc(fetch(url, 30, 'application/cap+xml, application/xml, text/xml'), parse_polygons)
            except Exception:
                continue   # one unreadable file: tried again next run
            entry = {'t': time.time(), 'doc': doc}
            cache.docs[url] = entry
        if entry.get('doc'):
            doc = dict(entry['doc'])
            # SAWS updates carry no <references>; their identifier is a fixed 32-hex warning key plus the issue time, so the key links them.
            m = re.match(r'([0-9a-f]{32})\d{4}\.', doc.get('identifier') or '') if feed['kind'] == 'saws' else None
            if m:
                doc['series'] = 'saws:' + m.group(1)
            docs.append((url, doc))
    keep = {id(d) for d in current_docs([d for _, d in docs], now)}
    return [to_alert(feed, d, url, hazard_kind) for url, d in docs if id(d) in keep]
