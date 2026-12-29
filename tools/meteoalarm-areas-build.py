"""Builds meteoalarm-areas.json: MeteoAlarm warning-area outlines (EMMA_ID) plus the code aliases CAP files use (NUTS3, WARNCELL, ...).

Inputs: MeteoAlarm_Geocodes_<date>.json and MeteoAlarm_Geocodes-Aliases_<date>.csv from https://gitlab.com/meteoalarm-pm-group/documents
(MeteoAlarm data, CC BY 4.0, "Data provided by EUMETNET members"). Re-run when MeteoAlarm publishes a new pair.
Usage: python tools/meteoalarm-areas-build.py GEOCODES.json ALIASES.csv [OUT=meteoalarm-areas.json]
"""
import csv, json, pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import alerts_service as svc   # noqa: E402

TOL = 0.004   # degrees (about 400 m): the same Douglas-Peucker tolerance every other official outline in this job uses


def build(geocodes, aliases_rows, source):
    areas = {}
    for f in geocodes['features']:
        p = f.get('properties') or {}
        if p.get('type') == 'EMMA_ID' and p.get('code'):
            polys = svc.polygons_of(f.get('geometry'), tol=TOL)
            if polys:
                areas[p['code']] = {'name': p.get('name') or '', 'country': p.get('country') or '', 'polys': polys}
    aliases = {'%s:%s' % (r['ALIAS_TYPE'], r['ALIAS_CODE']): r['CODE'] for r in aliases_rows if r.get('CODE') in areas}
    return {'source': source, 'licence': 'CC BY 4.0, MeteoAlarm. Data provided by EUMETNET members.', 'tolerance_deg': TOL,
            'areas': areas, 'aliases': aliases}


if __name__ == '__main__':
    geo, ali = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    out = pathlib.Path(sys.argv[3] if len(sys.argv) > 3 else 'meteoalarm-areas.json')
    with ali.open(encoding='utf-8') as fh:
        data = build(json.loads(geo.read_text(encoding='utf-8')), list(csv.DictReader(fh)), '%s + %s' % (geo.name, ali.name))
    text = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
    out.write_text(text, encoding='utf-8')
    print('wrote %s: %d KB, %d areas, %d aliases' % (out, len(text) // 1024, len(data['areas']), len(data['aliases'])))
