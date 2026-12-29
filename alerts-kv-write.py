"""Writes the two alerts files to Cloudflare KV, but only when something changed (plus a heartbeat so readers can see the file is current).

Why: at a true 5-minute rhythm, writing both keys every run is 576 writes a day, more than half of the free plan's 1,000. Most runs find the same
alerts as the run before. A file is written when its content changed, or when the last write is older than HEARTBEAT_SECONDS (so the file's own
"generatedAt" never looks old to the app, which refuses a file older than 3 hours).

"Content" ignores the volatile timestamps (generatedAt, fetchedAt, per-source fetchedAt) so a run that read the same alerts again is "unchanged".

Edits wait, new warnings never do (2026-12-08: the alerts job used about 770 of the free plan's 1,000 KV writes a day). A change that brings a
warning the last written file did not have (a new event for an area, or a new severity) is written at once. Any other change (a warning's text,
end time or outline updated, a warning expired or cancelled, a source's status) is written once EDIT_GAP_SECONDS have passed since this key's last
write: at most 15 minutes after the write before it, plus the 5 minutes to the next run.

Secrets come only from the environment and are never printed. Any failure to write exits non-zero, so the workflow fails and GitHub emails the owner.
"""
import argparse, hashlib, json, os, pathlib, re, sys, time, urllib.error, urllib.request

HEARTBEAT_SECONDS = 20 * 60
# The Germany file is read by the Worker, which treats a file older than 30 minutes as unavailable; a 10-minute heartbeat keeps a quiet day safely inside that.
# The Brazil file: the Worker treats it as unavailable after 45 minutes; a 20-minute heartbeat (72 writes a day at most) stays inside that.
KEY_HEARTBEATS = {'alerts-de': 10 * 60, 'alerts-br': 20 * 60}
VOLATILE = {'generatedAt', 'fetchedAt'}
EDIT_GAP_SECONDS = 15 * 60
# New warnings from these sources wait for the edit gap like edits do. MeteoAlarm brings map outlines for Europe; WeatherAPI already gives
# the fast text there (owner 2026-12-29: 15 minutes later is fine). Keeps a busy European day under the free plan's 1,000 KV writes a day:
# at most one extra write per 15 minutes per file (96 a day) instead of one per 5-minute run (288).
BATCHED_SOURCES = {'MeteoAlarm'}


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def content_hash(text):
    """Hash of the file's content without its timestamps."""
    return hashlib.sha256(json.dumps(_strip(json.loads(text)), sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def warning_keys(text):
    """One key per warning: source, event, area and severity. A warning re-issued with a new id but the same event, area and severity (an
    update) keeps its key; a new event, a new area or a changed severity is a new key. Without event and area, the id is the key."""
    keys = set()
    for a in json.loads(text).get('alerts') or []:
        if not isinstance(a, dict):
            continue
        event = a.get('event') or (a.get('de') or {}).get('event')
        area = a.get('area') or ','.join(sorted(str(c) for c in a.get('cells') or []))
        if not event and not area:
            keys.add('id:' + str(a.get('id')))
            continue
        keys.add('|'.join(str(x) for x in (a.get('src') or a.get('source'), event, area, a.get('sev', a.get('severity')))))
    return keys


def should_write(text, last, now, heartbeat=HEARTBEAT_SECONDS, edit_gap=EDIT_GAP_SECONDS):
    """(write?, reason). last is {'hash', 'at', 'keys'} from the previous write, or None."""
    if not last or 'hash' not in last:
        return True, 'first write'
    if content_hash(text) != last['hash']:
        fresh = None if 'keys' not in last else {k for k in warning_keys(text) - set(last['keys']) if k.split('|')[0] not in BATCHED_SOURCES}
        if fresh is None or fresh:
            return True, 'new warning'
        if now - float(last.get('at', 0)) >= edit_gap:
            return True, 'changed'
        return False, 'changed, waits for the edit gap'
    if now - float(last.get('at', 0)) >= heartbeat:
        return True, 'heartbeat'
    return False, 'unchanged'


def kv_put(account, namespace, key, text, token, opener=urllib.request.urlopen):
    if not re.fullmatch(r'[0-9a-f]{32}', account) or not re.fullmatch(r'[0-9a-f]{32}', namespace) or not re.fullmatch(r'[a-z0-9-]{1,40}', key):
        raise SystemExit('refusing to write: account, namespace or key has an unexpected shape')
    url = f'https://api.cloudflare.com/client/v4/accounts/{account}/storage/kv/namespaces/{namespace}/values/{key}'
    req = urllib.request.Request(url, data=text.encode('utf-8'), method='PUT',
                                 headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with opener(req, timeout=60) as response:
            if response.status not in (200, 204):
                raise SystemExit(f'KV write for {key} answered {response.status}')
    except urllib.error.HTTPError as error:
        raise SystemExit(f'KV write for {key} failed with HTTP {error.code}')   # never print the body or the token
    except urllib.error.URLError:
        raise SystemExit(f'KV write for {key} failed: network error')


def run(pairs, state_path, account, namespace, token, now=None, opener=urllib.request.urlopen, heartbeat=HEARTBEAT_SECONDS):
    now = time.time() if now is None else now
    state_path = pathlib.Path(state_path)
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    written = []
    for key, file in pairs:
        text = pathlib.Path(file).read_text(encoding='utf-8')
        json.loads(text)   # never write something that is not valid JSON
        write, reason = should_write(text, state.get(key), now, min(heartbeat, KEY_HEARTBEATS.get(key, heartbeat)))
        print(f'{key}: {"write (" + reason + ")" if write else "skip (" + reason + ")"}')
        if write:
            kv_put(account, namespace, key, text, token, opener)
            state[key] = {'hash': content_hash(text), 'at': now, 'keys': sorted(warning_keys(text))}
            written.append(key)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state), encoding='utf-8')
    return written


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--compact', required=True)
    ap.add_argument('--full', required=True)
    ap.add_argument('--state', default='alerts-cache/kv-last-write.json')
    ap.add_argument('--br', help='the small Brazil file (KV key alerts-br); written only when given and present')
    ap.add_argument('--de', help='the small Germany file (KV key alerts-de); written only when given and present')
    args = ap.parse_args()
    token, account, namespace = (os.environ.get(n, '') for n in ('CF_TOKEN', 'CF_ACCOUNT', 'CF_KV'))
    if not (token and account and namespace):
        sys.exit('missing Cloudflare settings in the environment')
    pairs = [('alerts-compact', args.compact), ('alerts', args.full)]
    if args.de and pathlib.Path(args.de).exists():
        pairs.append(('alerts-de', args.de))
    if args.br and pathlib.Path(args.br).exists():
        pairs.append(('alerts-br', args.br))
    run(pairs, args.state, account, namespace, token)


if __name__ == '__main__':
    main()
