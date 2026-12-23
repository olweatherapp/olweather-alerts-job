#!/usr/bin/env python3
"""Builds the saved world forecast file (schema olweather.earthlens.world-grid.v1) from OLWeather's one-call-per-point Worker route.

Land lattice points (838 of 35 x 72 = 2,520, 5 degrees apart) are asked of the Worker, one WeatherAPI call each; the Worker holds
the key, so no key is used or needed here. WeatherAPI answers open-ocean points with 1006 "No matching location found" (since
2026-12-04), so ocean points, and any land point the route fails, come from NOAA GFS (world_gfs.py). If the route is down altogether
the whole file comes from GFS; if GFS is down the file is land-only. Either way the map is never left with an expired file. Compared with the older 3x3 route (nine calls per point, 25 hours) this costs a ninth and holds up to 72 hours.

Writes the file only when it is complete enough to trust: at least 98% of the points must have data and every point is aligned to the same UTC
start hour. A refused run leaves the old file untouched (the caller does not upload anything).

Run:  python world-sampler-point.py --run --out world-grid.json            (default is a dry run that makes no request)
Env:  WORLD_POINT_ENDPOINT overrides the Worker address; WORLD_SAMPLER_USER_AGENT overrides the User-Agent.
"""
import argparse, concurrent.futures, json, math, os, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import world_gfs

SCHEMA = 'olweather.earthlens.world-grid.v1'
POINT_SCHEMA = 'olweather.weather-world-point.v1'
ENDPOINT = os.environ.get('WORLD_POINT_ENDPOINT', 'https://olweather-rc2.olweather-app.workers.dev/api/v1/weather-world-point')
UA = os.environ.get('WORLD_SAMPLER_USER_AGENT', 'OLWeather-world-sampler/1.0 (+https://olweather.com/contact)')
FIELDS = ('t', 'h', 'uv', 'p', 'ws', 'wd', 'c', 'r')
STEP = 5
LATS = [-85 + STEP * i for i in range(35)]       # -85 .. 85
LONS = [-180 + STEP * j for j in range(72)]      # -180 .. 175
MIN_GOOD_SHARE = 0.98
WEATHERAPI_BUDGET_SECONDS = 12 * 60   # with GFS at hand, points not asked by then come from GFS: the run always ends well inside its time limit
SOUTH_OF_WEATHERAPI = -60             # WeatherAPI has no places in Antarctica: those land points come from GFS only
MIN_LAND_ONLY_SHARE = 0.20   # GFS down: a land-only file (about a quarter of the points) still beats an expired one
# 1 = land in GFS's land mask at the lattice point, rows from -85 to 85, columns from -180 to 175 (GFS 1 degree, 2026-12-08).
LAND_MASK = '111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111000000000111111111111111100000001111111111111111111111111111111111111000000000000000000000000111000000000000101110111111111111111111111111111000000000000000000000000000100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000010000000000000000000000000000000000000000000000000000000000000000000000010000000000000000000000000000000000000000000000000000000000000000000000010000000000000000000000000000000000000000000000010000000000000000000000011000000000000000000000000000000000000000000000000000000000000000000000011100000000000000000000000000000000000000011100000000000000000000000000011110000000000000011100000000000000000111111100000000000000000000000000011111000000000000111100100000000000001111111100000000000000000000000000011111100000000000111100100000000000000111111000000000000000000000000000111111110000000000111111010000000000000001101000000000000000000000000000111111110000000000111110000000000000000100000000000000000000000000000001111111110000000000111110000000000000100100011000000000000000000000000001111111000000000001111111000000000001011100000000000000000000000000000000111110000000000001111111100000000000001000000000000000000000000000000010111000000000011111111111110000000000000000000000000000000000000000000110000000000000111111111111110000110001100000000000000000000000000000110100100000000000111111111110111000111011100000000000000000000000000000110000000000000000011111111101110001111111111000000000000000000000000011111110000000000000001111111111101111111111111100000000000000000000000111111111000000000000001111001001111111111111111000110000000000000000000111111111100000000000001100010111101111111111111010000000000000000000000111111110111000000000000111111011101011111111111111100000000000000000000111111111110000000000000011111111111111111111111111110000000000000000011111011110111100000000000000001111111111111111111111100001000000011101111111101000111000000000000001100111111111111111111111111100100010111111111111111110110001100001100000110100111111111111111101111111111000011110010011101000110001111110000000001000000101111111111111111110000000000000000011011110000011111110000000000000000100000111110000010100000000000000000000011111100111111110000000011000000000000010000000000000000000000000000000000000000000000000000000000000000000000000000000000000000'
MAX_BYTES = 256 * 1024
AQI_SCHEMA = 'olweather.earthlens.world-aqi.v1'
# The Worker's `aq` keys (current hour, ug/m3), in the order of the world-aqi.json point rows after lat, lon: pm2_5, pm10, o3, no2, so2, co.
AQ_KEYS = ('pm25', 'pm10', 'o3', 'no2', 'so2', 'co')
AQI_VALID_SECONDS = 6 * 3600   # one job cycle (the job runs every 6 h)


def default_fetch(lat, lon, hours):
    url = '%s?lat=%d&lon=%d&hours=%d' % (ENDPOINT, lat, lon, hours)
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=45) as r:
        raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('response too large')
    return json.loads(raw)


def valid_point(body, hours):
    """A point answer is usable only if it has the expected schema and every field is a list of `hours` numbers or nulls."""
    if not isinstance(body, dict) or body.get('schema') != POINT_SCHEMA:
        return False
    if not isinstance(body.get('startEpoch'), int) or not isinstance(body.get('hours'), int):
        return False
    f = body.get('fields')
    if not isinstance(f, dict):
        return False
    for code in FIELDS:
        series = f.get(code)
        if not isinstance(series, list) or len(series) != body['hours']:
            return False
        for v in series:
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)):
                return False
    return any(v is not None for v in f['t'])


def aq_row(lat, lon, aq):
    """[lat, lon, pm2_5, pm10, o3, no2, so2, co] from a point's `aq`, or None when it has no usable value (never a request).
    Values are kept only if they are finite numbers >= 0, rounded to 1 decimal; anything else is null."""
    if not isinstance(aq, dict):
        return None
    vals = []
    for k in AQ_KEYS:
        v = aq.get(k)
        ok = not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and v >= 0
        vals.append(round(float(v), 1) if ok else None)
    return [lat, lon] + vals if any(v is not None for v in vals) else None


def world_aqi(rows, now):
    """The world-aqi.json file (schema olweather.earthlens.world-aqi.v1) for rows from aq_row."""
    iso = lambda t: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))
    return {'schema': AQI_SCHEMA, 'generatedAt': iso(now), 'validUntil': iso(now + AQI_VALID_SECONDS), 'points': rows}


class Limiter:
    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.next = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.time()
            at = max(now, self.next)
            self.next = at + self.gap
        if at > now:
            time.sleep(at - now)


def build(hours, fetch=default_fetch, rate=4.0, workers=4, progress=None, retries=3, sleep=time.sleep, now=time.time, second_passes=1, second_pass_pause=20, probe=50,
          gfs_load=None, log=print, budget=WEATHERAPI_BUDGET_SECONDS, clock=time.monotonic, aq_out=None):
    """Returns the world file as a dict, or raises SystemExit with a reason when too few points came back.
    If aq_out is a list, the air-quality rows of the WeatherAPI points (already fetched, no extra request) are appended to it."""
    limiter = Limiter(rate)
    results, lock, done = {}, threading.Lock(), [0]
    total = len(LATS) * len(LONS)
    start0 = int(now()) // 3600 * 3600
    if gfs_load is None:
        gfs_load = lambda start, h: world_gfs.load(start, h, UA, now=now, sleep=sleep, log=log)
    grids, cycle = gfs_load(start0, hours)
    land = [(i, j) for i in range(len(LATS)) for j in range(len(LONS)) if LAND_MASK[i * len(LONS) + j] == '1' and LATS[i] > SOUTH_OF_WEATHERAPI]
    began = clock()
    if grids is not None:
        retries = min(retries, 2)    # GFS fills a failed point, so two quick tries are enough
    # Equator outwards, so the fail-fast probe samples ordinary land, not the Antarctic row.
    land.sort(key=lambda k: abs(LATS[k[0]]))

    refused = set()    # points the route will never serve (400/422): never retried
    # Fail fast: if the first `probe` points all fail, the route is down (not a busy moment). Stop in about a minute with the
    # real error instead of retrying 2,520 points until the job's time limit cancels the run with no message.
    good_count, last_error, stop = [0], [''], threading.Event()

    def ask(i, j):
        """Up to `retries` tries for one point; returns the body or None."""
        for attempt in range(retries):
            if stop.is_set() or (grids is not None and clock() - began > budget):
                return None
            limiter.wait()
            try:
                got = fetch(LATS[i], LONS[j], hours)
                if valid_point(got, hours):
                    return got
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read(300).decode('utf-8', 'replace')
                except Exception:
                    detail = ''
                last_error[0] = 'HTTP %d %s' % (e.code, detail.strip())
                if e.code in (400, 422):
                    refused.add((i, j))
                    return None
                sleep(1 if grids is not None else 2 * (attempt + 1))
            except Exception as e:
                last_error[0] = '%s: %s' % (type(e).__name__, e)
                sleep(1 if grids is not None else 2 * (attempt + 1))
        return None

    def job(i, j):
        body = ask(i, j)
        with lock:
            results[(i, j)] = body
            done[0] += 1
            if body is not None:
                good_count[0] += 1
            elif done[0] >= probe and good_count[0] == 0:
                stop.set()
            if progress and (done[0] % 100 == 0 or done[0] == len(land)):
                progress(done[0], len(land))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(job, i, j) for i, j in land]:
            f.result()
    if stop.is_set():
        msg = 'the first %d points all failed, so the WeatherAPI route is down. Last error: %s' % (probe, last_error[0] or 'invalid answers')
        if grids is None:
            raise SystemExit(msg + '. GFS is unavailable too: not writing a file.')
        log(msg + '. Using GFS for every point.')

    # Second pass: one-off failures (a timeout, a busy moment) are asked again after a pause, so a run rarely ends with gaps.
    # Points the route refused are not asked again, and a point that still fails stays unavailable (never filled from a neighbour).
    # With GFS at hand a point that failed three times is filled from GFS at once: no slow one-by-one second pass (WeatherAPI cannot place
    # inland Antarctica or Greenland either, and those retries alone can outlast the job's time limit).
    for round_ in range(0 if (stop.is_set() or grids is not None) else second_passes):
        again = [k for k, v in results.items() if v is None and k not in refused]
        if not again:
            break
        sleep(second_pass_pause)
        if progress:
            progress(len(land), len(land))
        for k in sorted(again):
            results[k] = ask(*k)

    calls = sum(1 for b in results.values() if b is not None)
    log('WeatherAPI answered %d of %d land points; the rest from GFS.' % (calls, len(land)))
    if aq_out is not None:
        # only WeatherAPI answers carry `aq` (GFS points are filled below); row-major order like the world file
        for (i, j), b in sorted(results.items()):
            row = aq_row(LATS[i], LONS[j], b.get('aq') if isinstance(b, dict) else None)
            if row is not None:
                aq_out.append(row)
    gfs_points = []
    if grids is not None:
        for i in range(len(LATS)):
            for j in range(len(LONS)):
                if results.get((i, j)) is None:
                    results[(i, j)] = world_gfs.point(grids, cycle, LATS[i], LONS[j], start0, hours)
                    gfs_points.append(i * len(LONS) + j)
    good = [b for b in results.values() if b is not None]
    floor = MIN_GOOD_SHARE if grids is not None else MIN_LAND_ONLY_SHARE
    if len(good) < floor * total:
        raise SystemExit('only %d of %d points came back: not writing a file' % (len(good), total))
    # one shared start hour: the latest any point started (a point served from an older cache starts earlier and is trimmed)
    start = max(b['startEpoch'] for b in good)
    usable = min(b['hours'] - (start - b['startEpoch']) // 3600 for b in good)
    if usable < 24:
        raise SystemExit('the shortest point covers only %d hours: not writing a file' % usable)
    usable = min(usable, hours)
    fields = {code: [] for code in FIELDS}
    missing = []
    for i in range(len(LATS)):
        for j in range(len(LONS)):
            b = results.get((i, j))
            if b is None or all(v is None for v in b['fields']['t']):
                missing.append(i * len(LONS) + j)
                for code in FIELDS:
                    fields[code].append([None] * usable)
                continue
            off = (start - b['startEpoch']) // 3600
            for code in FIELDS:
                fields[code].append(b['fields'][code][off:off + usable])
    return {
        'schema': SCHEMA,
        'source': 'WeatherAPI.com via the OLWeather Worker (land) and NOAA GFS (ocean, and land the route could not serve)',
        'gfs': cycle.strftime('%Y-%m-%dT%HZ') if cycle is not None else 'unavailable',
        'gfsPoints': gfs_points,
        'synthetic': False,
        'generatedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now())),
        'startEpoch': start, 'hours': usable, 'stepDegrees': float(STEP),
        'lat0': float(LATS[0]), 'lon0': float(LONS[0]), 'rows': len(LATS), 'cols': len(LONS),
        'calls': calls, 'dateLineStandIn': 'the -180 column was fetched at -179.5',
        'missingPoints': missing, 'fields': fields,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--hours', type=int, default=72, help='hourly frames wanted from the current UTC hour (24..72, default 60)')
    ap.add_argument('--rate', type=float, default=4.0, help='requests per second to the Worker (default 4, about 11 minutes)')
    ap.add_argument('--run', action='store_true', help='really call the Worker (default: dry run, no request)')
    ap.add_argument('--out', default='world-grid.json')
    a = ap.parse_args()
    if not 24 <= a.hours <= 72:
        raise SystemExit('--hours must be 24..72')
    n = len(LATS) * len(LONS)
    nl = LAND_MASK.count('1')
    print('%d points: %d land points, one Worker request (one WeatherAPI call) each, %.1f per second (about %.0f minutes); the rest from NOAA GFS.' % (n, nl, a.rate, nl / a.rate / 60))
    if not a.run:
        print('Dry run only. Add --run to call the Worker.')
        return
    aq_rows = []
    world = build(a.hours, rate=a.rate, progress=lambda d, t: print('  %d / %d' % (d, t), flush=True), aq_out=aq_rows)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.tmp')
    tmp.write_text(json.dumps(world, separators=(',', ':')), encoding='utf-8')
    tmp.replace(out)
    print('Wrote %s (%.2f MB): %d hours from %s, %d of %d points without data.' % (
        out, out.stat().st_size / 1048576, world['hours'], time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(world['startEpoch'])), len(world['missingPoints']), n))
    # Air quality is a separate small file next to the world file. It never fails the run: the world file is already written.
    try:
        if aq_rows:
            aq_out = out.with_name('world-aqi.json')
            aq_tmp = aq_out.with_suffix('.tmp')
            aq_tmp.write_text(json.dumps(world_aqi(aq_rows, time.time()), separators=(',', ':')), encoding='utf-8')
            aq_tmp.replace(aq_out)
            print('Wrote %s (%.1f KB): air quality for %d points.' % (aq_out, aq_out.stat().st_size / 1024, len(aq_rows)))
        else:
            print('No point carried air quality (the Worker may still serve points cached before it did): world-aqi.json not written.')
    except Exception as e:
        print('world-aqi.json not written: %s: %s' % (type(e).__name__, e))


if __name__ == '__main__':
    main()

