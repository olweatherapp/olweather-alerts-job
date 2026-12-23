"""Tests for world-sampler-point.py with a fake route (no network). Run: python world-sampler-point-tests.py"""
import importlib.util, json, sys, time, urllib.error
from pathlib import Path

spec = importlib.util.spec_from_file_location('sampler', Path(__file__).with_name('world-sampler-point.py'))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

START = 1795500000 // 3600 * 3600
HOURS = 60
passed = 0


def check(name, cond):
    global passed
    if not cond:
        print('FAIL', name)
        sys.exit(1)
    passed += 1
    print('ok  ', name)


def point(lat, lon, hours=HOURS, start=START, t=None):
    series = lambda base: [base + (k % 7) for k in range(hours)]
    return {'schema': s.POINT_SCHEMA, 'lat': lat, 'lon': lon, 'startEpoch': start, 'hours': hours,
            'fields': {'t': t if t is not None else series(lat / 10.0), 'h': series(50), 'uv': series(3), 'p': series(1010), 'ws': series(10), 'wd': series(90), 'c': series(40), 'r': [0.0] * hours}}


import numpy as np
from datetime import datetime, timezone
CYCLE = datetime.fromtimestamp(START - 6 * 3600, timezone.utc)

def fake_grids():
    one = lambda v: np.full((181, 360), float(v))
    g = {'t': one(288.15), 'h': one(80), 'p': one(101300), 'u': one(-5), 'v': one(0), 'c': one(55), 'r': one(1 / 3600)}
    return {fh: dict(g) for fh in range(0, 121, 3)}

GFS = lambda start, hours: (fake_grids(), CYCLE)
NO_GFS = lambda start, hours: (None, None)

def run(fetch, gfs=GFS, **kw):
    return s.build(HOURS, fetch=fetch, rate=10000, workers=8, sleep=lambda x: None, now=lambda: START + 600, gfs_load=gfs, log=lambda *a: None, **kw)


calls = []
def good(lat, lon, hours):
    calls.append((lat, lon, hours))
    return point(lat, lon)

w = run(good)
LAND = sum(1 for k, c in enumerate(s.LAND_MASK) if c == '1' and s.LATS[k // 72] > s.SOUTH_OF_WEATHERAPI)
check('one request per land point (%d), none for the ocean' % LAND, len(calls) == LAND and len(set(calls)) == LAND and 600 < LAND < 800)
check('every point has data: land from WeatherAPI, ocean from GFS', w['missingPoints'] == [] and len(w['gfsPoints']) == 2520 - LAND and w['calls'] == LAND)
ocean = w['gfsPoints'][0]
check('a GFS point is converted (K to C, Pa to hPa, m/s to km/h, wind from the east, mm per hour, no UV)',
      w['fields']['t'][ocean][0] == 15.0 and w['fields']['p'][ocean][0] == 1013 and w['fields']['ws'][ocean][0] == 18.0
      and w['fields']['wd'][ocean][0] == 90 and w['fields']['r'][ocean][0] == 1.0 and w['fields']['c'][ocean][0] == 55 and w['fields']['uv'][ocean][0] is None)
check('the file names both sources', 'NOAA GFS' in w['source'] and w['gfs'] != 'unavailable')
w2 = run(good, gfs=NO_GFS)
check('GFS down: a land-only file is still written', len(w2['missingPoints']) == 2520 - LAND and w2['gfs'] == 'unavailable')
check('the lattice is 35 x 72 from -85/-180 with 5 degree steps', w['rows'] == 35 and w['cols'] == 72 and w['lat0'] == -85.0 and w['lon0'] == -180.0 and w['stepDegrees'] == 5.0)
check('every point asks for the requested hours', all(c[2] == HOURS for c in calls))
check('file has the world schema, 60 hours, all 8 fields, 2,520 series each', w['schema'] == s.SCHEMA and w['hours'] == 60 and set(w['fields']) == set(s.FIELDS) and all(len(v) == 2520 and all(len(x) == 60 for x in v) for v in w['fields'].values()))
check('not synthetic and no missing points', w['synthetic'] is False and w['missingPoints'] == [])
check('point order is row (latitude) major', w['fields']['t'][(45 + 85) // 5 * 72 + 38][0] == point(45, 10)['fields']['t'][0] and w['fields']['t'][(50 + 85) // 5 * 72 + 38][0] == point(50, 10)['fields']['t'][0])

# a point that fails every first try but answers on the second pass is not left missing
failed_once = {}
def flaky(lat, lon, hours):
    key = (lat, lon)
    if key in [(45, 10), (0, 20)]:          # Italy and Central Africa: land points
        failed_once[key] = failed_once.get(key, 0) + 1
        if failed_once[key] <= 3:             # the three tries of the main pass all fail
            raise urllib.error.URLError('busy')
    return point(lat, lon)
w = run(flaky, gfs=NO_GFS)
check('a point that fails the main pass is asked again on the second pass and filled', (45 + 85) // 5 * 72 + (10 + 180) // 5 not in w['missingPoints'] and w['calls'] == LAND and failed_once[(45, 10)] == 4)
check('the second pass asks only the failed points (3 failures + 1 success each)', failed_once == {(45, 10): 4, (0, 20): 4})

def land(lat, lon):
    return s.LAND_MASK[(lat + 85) // 5 * 72 + (lon + 180) // 5] == '1'
check('test points are land', all(land(*k) for k in [(45, 10), (0, 20), (20, 20)]))
idx_of = lambda lat, lon: (lat + 85) // 5 * 72 + (lon + 180) // 5

# a land point that keeps failing: GFS fills it (or it stays missing without GFS); a refused (422) point is asked once
asked = []
def stubborn(lat, lon, hours):
    asked.append((lat, lon))
    if (lat, lon) == (45, 10):
        raise urllib.error.URLError('down')
    if (lat, lon) == (0, 20):
        raise urllib.error.HTTPError('u', 422, 'x', {}, None)
    return point(lat, lon)
w = run(stubborn)
check('a failing land point is filled from GFS', idx_of(45, 10) in w['gfsPoints'] and w['missingPoints'] == [])
check('a refused (422) point is asked once only', asked.count((0, 20)) == 1)
check('with GFS a stubborn point is tried twice only, then GFS fills it (no slow second pass)', asked.count((45, 10)) == 2)
asked.clear()
w = run(stubborn, gfs=NO_GFS)
check('without GFS the failing land point is missing and null', idx_of(45, 10) in w['missingPoints'] and all(v is None for v in w['fields']['t'][idx_of(45, 10)]))
check('without GFS a stubborn point gets the second pass (3 + 3 tries)', asked.count((45, 10)) == 6)

# too many dead points and no GFS: no file
def many_dead(lat, lon, hours):
    if lat > 0:
        raise urllib.error.URLError('down')
    return point(lat, lon)
try:
    run(many_dead, gfs=NO_GFS)
    check('too many dead points and no GFS refuse to write', False)
except SystemExit as e:
    check('too many dead points and no GFS refuse to write', 'not writing a file' in str(e))
check('too many dead points with GFS: GFS fills them', run(many_dead)['missingPoints'] == [])

# a point served from an older cache starts earlier and is trimmed to the shared start
def mixed(lat, lon, hours):
    if (lat, lon) == (20, 20):
        return point(lat, lon, hours=HOURS, start=START - 3 * 3600, t=list(range(100, 160)))
    return point(lat, lon)
w = run(mixed)
idx = idx_of(20, 20)
check('the shared start is the latest start and older points are trimmed', w['startEpoch'] == START and w['hours'] == 57 and all(len(x) == 57 for x in w['fields']['t']))
check('trimmed point keeps the right hours (3 dropped)', w['fields']['t'][idx][0] == 103)

# shortest point too short
def short(lat, lon, hours):
    if (lat, lon) == (45, 10):
        return point(lat, lon, hours=20)
    return point(lat, lon)
try:
    run(short)
    check('a too-short point refuses the file', False)
except SystemExit as e:
    check('a too-short point refuses the file', 'covers only' in str(e))

# the route is down: stop early with the real error, never ask all 2,520 points
down_calls = []
def down(lat, lon, hours):
    down_calls.append(1)
    raise urllib.error.HTTPError('u', 502, 'Bad Gateway', {}, None)
try:
    run(down, gfs=NO_GFS)
    check('a dead route and no GFS: no file', False)
except SystemExit as e:
    check('a dead route and no GFS: no file', 'route is down' in str(e) and 'HTTP 502' in str(e) and len(down_calls) < 400)
down_calls.clear()
w3 = run(down)
check('a dead route with GFS: stops asking early, whole file from GFS', len(down_calls) < 400 and w3['missingPoints'] == [] and len(w3['gfsPoints']) == 2520)

# a few failures at the start do not stop a healthy run
flaky_seen = set()
def flaky(lat, lon, hours):
    if len(flaky_seen) < 10 and (lat, lon) not in flaky_seen:
        flaky_seen.add((lat, lon))
        raise urllib.error.HTTPError('u', 502, 'Bad Gateway', {}, None)
    return point(lat, lon)
check('a few early failures do not stop the run', run(flaky)['rows'] == 35)

# Antarctica is never asked of WeatherAPI
check('no request south of 60S', all(c[0] > -60 for c in calls))

# a slow WeatherAPI cannot outlast the budget: the rest comes from GFS
ticks = [0.0]
def slow(lat, lon, hours):
    ticks[0] += 10.0                 # every request "takes" 10 s of the clock
    return point(lat, lon)
wb = s.build(HOURS, fetch=slow, rate=10000, workers=1, sleep=lambda x: None, now=lambda: START + 600, gfs_load=GFS, log=lambda *a: None,
             budget=600, clock=lambda: ticks[0])
check('after the budget no more WeatherAPI requests; GFS fills the rest and the file is complete',
      ticks[0] <= 610 + 10 and wb['missingPoints'] == [] and 0 < wb['calls'] < LAND)

# the file is the shape the app and website parse
json.dumps(w)
check('the file is plain JSON', True)

# air quality: rides on the points already fetched (the Worker's `aq`), never an extra request, written as a separate small file
AQ = {'pm25': 12.34, 'pm10': 20, 'o3': 55.04, 'no2': 3.7, 'so2': 1.15, 'co': 233.61}
aq_calls = []
def with_aq(lat, lon, hours):
    aq_calls.append((lat, lon))
    b = point(lat, lon)
    if (lat, lon) == (45, 10):
        b['aq'] = AQ
    elif (lat, lon) == (0, 20):
        b['aq'] = {'pm25': None, 'pm10': 'x', 'o3': -1, 'no2': float('nan'), 'so2': True, 'co': 250}
    elif (lat, lon) == (20, 20):
        b['aq'] = {'pm25': None}                  # nothing usable: not listed
    elif (lat, lon) == (25, 20):
        b['aq'] = 'junk'                          # malformed: ignored, the point still counts
    return b
rows = []
wa = run(with_aq, aq_out=rows)
check('air quality adds no request (one per land point, as without it)', len(aq_calls) == LAND and len(set(aq_calls)) == LAND)
check('a malformed aq never fails a point or the world file', wa['missingPoints'] == [] and wa['calls'] == LAND and idx_of(25, 20) not in wa['gfsPoints'])
check('the world file has no air quality in it', 'aq' not in json.dumps(wa) and 'points' not in wa)
check('only points with a usable value are listed, in lattice order', [r[:2] for r in rows] == [[0, 20], [45, 10]])
check('row is lat, lon, pm2_5, pm10, o3, no2, so2, co rounded to 1 decimal', rows[1] == [45, 10, 12.3, 20.0, 55.0, 3.7, 1.1, 233.6] or rows[1] == [45, 10, 12.3, 20.0, 55.0, 3.7, 1.2, 233.6])
check('bad values (null, text, negative, NaN, true) are null', rows[0] == [0, 20, None, None, None, None, None, 250.0])
check('GFS points never carry air quality', all(idx_of(r[0], r[1]) not in wa['gfsPoints'] for r in rows))
rows_none = []
run(good, aq_out=rows_none)
check('points without aq (cached before the Worker carried it) give no rows', rows_none == [])
check('build without aq_out still works as before', run(with_aq)['missingPoints'] == [])
f = s.world_aqi(rows, START + 600)
check('world-aqi file matches the contract (schema, ISO UTC times, valid 6 h)',
      f['schema'] == 'olweather.earthlens.world-aqi.v1' and f['generatedAt'] == time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(START + 600))
      and f['validUntil'] == time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(START + 600 + 6 * 3600)) and f['points'] == rows and set(f) == {'schema', 'generatedAt', 'validUntil', 'points'})
big = s.world_aqi([[-85 + 5 * (k % 35), -180 + 5 * (k % 72), 123.4, 234.5, 345.6, 45.6, 12.3, 1234.5] for k in range(838)], START)
size = len(json.dumps(big, separators=(',', ':')))
print('     world-aqi.json for 838 points, all values 3-4 digits: %d bytes' % size)
check('838 points stay well under the 200 KB check', size < 200 * 1024)
print(passed, 'tests passed')
