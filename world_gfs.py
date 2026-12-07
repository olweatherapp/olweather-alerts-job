"""NOAA GFS (public domain) for the world file: every lattice point the WeatherAPI route cannot serve.

WeatherAPI answers open-ocean coordinates with 1006 "No matching location found" (since 2026-12-04), so ocean points come from
GFS. GFS is also the backup when the WeatherAPI route fails for a land point or altogether. UV is not in GFS: those points have none.

Source: NOMADS GRIB filter, 1 degree, 3-hourly, only the fields used (about 0.7 MB an hour). Hours in between are interpolated
linearly (wind as u/v, so the direction turns the short way).
"""
import math, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

NOMADS = 'https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_1p00.pl'
STEP_H = 3
QUERY = {'var_TMP': 'on', 'var_RH': 'on', 'var_PRMSL': 'on', 'var_UGRD': 'on', 'var_VGRD': 'on', 'var_TCDC': 'on',
         'var_PRATE': 'on', 'var_LAND': 'on', 'lev_2_m_above_ground': 'on', 'lev_10_m_above_ground': 'on',
         'lev_mean_sea_level': 'on', 'lev_entire_atmosphere': 'on', 'lev_surface': 'on'}


def cycle_url(cycle, fh):
    q = dict(QUERY, dir='/gfs.%s/%02d/atmos' % (cycle.strftime('%Y%m%d'), cycle.hour), file='gfs.t%02dz.pgrb2.1p00.f%03d' % (cycle.hour, fh))
    return NOMADS + '?' + urllib.parse.urlencode(q)


def default_download(url, ua):
    req = urllib.request.Request(url, headers={'User-Agent': ua})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(8_000_000)
    if not data.startswith(b'GRIB'):
        raise ValueError('not a GRIB file')
    return data


def read_grib(data):
    """GRIB bytes -> {code: 181x360 grid} with lat 90..-90 and lon 0..359 (instantaneous fields only)."""
    import pygrib, tempfile
    with tempfile.NamedTemporaryFile(suffix='.grb') as f:
        f.write(data)
        f.flush()
        out = {}
        for m in pygrib.open(f.name):
            if '-' in str(m.stepRange):      # skip the interval averages; keep the value at the hour
                continue
            key = {('2t', 2): 't', ('2r', 2): 'h', ('prmsl', 0): 'p', ('10u', 10): 'u', ('10v', 10): 'v',
                   ('tcc', 0): 'c', ('prate', 0): 'r', ('lsm', 0): 'land'}.get((m.shortName, m.level))
            if key:
                out[key] = m.values
    need = {'t', 'h', 'p', 'u', 'v', 'c', 'r'}
    if not need <= set(out):
        raise ValueError('GFS file is missing ' + ','.join(sorted(need - set(out))))
    return out


def fetch_cycle(cycle, last_fh, download, ua, pause=1.0, sleep=time.sleep):
    """All 3-hourly grids 0..last_fh of one cycle, or raise (a cycle is used whole or not at all)."""
    grids = {}
    for fh in range(0, last_fh + 1, STEP_H):
        for attempt in range(3):
            try:
                grids[fh] = read_grib(download(cycle_url(cycle, fh), ua))
                break
            except Exception:
                if attempt == 2:
                    raise
                sleep(5 * (attempt + 1))
        sleep(pause)    # NOMADS asks for gentle use
    return grids


def load(start_epoch, hours, ua, download=default_download, now=time.time, sleep=time.sleep, log=print):
    """Returns (grids by forecast hour, cycle datetime) for the newest complete cycle covering start..start+hours, or (None, None)."""
    t = datetime.fromtimestamp(now(), timezone.utc)
    newest = t.replace(hour=t.hour // 6 * 6, minute=0, second=0, microsecond=0)
    for back in range(0, 5):                      # newest cycle first, up to a day back
        cycle = newest - timedelta(hours=6 * back)
        first = (start_epoch - cycle.timestamp()) / 3600
        last_fh = int(math.ceil((first + hours - 1) / STEP_H) * STEP_H)
        if first < 0 or last_fh > 120:
            continue
        try:
            grids = fetch_cycle(cycle, last_fh, download, ua, sleep=sleep)
            log('GFS cycle %s used (f000-f%03d)' % (cycle.strftime('%Y-%m-%d %HZ'), last_fh))
            return grids, cycle
        except Exception as e:
            log('GFS cycle %s not usable: %s' % (cycle.strftime('%Y-%m-%d %HZ'), e))
    return None, None


def point(grids, cycle, lat, lon, start_epoch, hours):
    """One lattice point as a world-point body (same shape and rounding as the Worker route), uv always None."""
    row, col = int(round(90 - lat)), int(round(lon)) % 360
    base = start_epoch - cycle.timestamp()
    fields = {k: [] for k in ('t', 'h', 'uv', 'p', 'ws', 'wd', 'c', 'r')}
    for k in range(hours):
        fh = (base / 3600) + k
        a = int(fh // STEP_H * STEP_H)
        b = a + STEP_H if fh > a else a
        w = 0.0 if b == a else (fh - a) / STEP_H
        g = lambda key: float(grids[a][key][row, col]) * (1 - w) + float(grids[b][key][row, col]) * w
        u, v = g('u'), g('v')
        fields['t'].append(round(g('t') - 273.15, 1))
        fields['h'].append(round(min(100.0, max(0.0, g('h')))))
        fields['uv'].append(None)
        fields['p'].append(round(g('p') / 100))
        fields['ws'].append(round(math.hypot(u, v) * 3.6, 1))
        fields['wd'].append(round(math.degrees(math.atan2(-u, -v)) % 360))
        fields['c'].append(round(min(100.0, max(0.0, g('c')))))
        fields['r'].append(round(max(0.0, g('r')) * 3600, 2))
    return {'schema': 'olweather.weather-world-point.v1', 'lat': lat, 'lon': lon, 'startEpoch': start_epoch, 'hours': hours,
            'fields': fields, 'source': 'gfs'}


def is_land(grids, lat, lon):
    land = grids[0].get('land')
    return land is None or float(land[int(round(90 - lat)), int(round(lon)) % 360]) >= 0.5
