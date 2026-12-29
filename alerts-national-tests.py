"""Tests for the national feeds (Canada, Sweden, Hong Kong), the carry-forward rule, the snapshot's source status, and the KV write rule.

Run:  python alerts-national-tests.py     (no network: every feed is a fixture saved on 2026-11-29 or a synthetic case, labelled as such)
The workflow runs this before it builds, so a broken change can never write a file.
"""
import calendar, importlib.util, json, pathlib, sys, tempfile, time, unittest, unittest.mock, urllib.error

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import alerts_service as svc   # noqa: E402


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = load('snapshot_build', 'alerts-snapshot-build.py')
kvw = load('kv_write', 'alerts-kv-write.py')
FIX = HERE / 'fixtures'
ECCC = json.loads((FIX / 'eccc_weather_alerts_2026-11-29.json').read_text(encoding='utf-8'))
SMHI = json.loads((FIX / 'smhi_warnings_2026-11-29.json').read_text(encoding='utf-8'))
HKO = json.loads((FIX / 'hko_warnings_2026-11-29.json').read_text(encoding='utf-8'))
DWD_ZIP_DE = (FIX / 'dwd_district_DE_2026-11-30.zip').read_bytes()
DWD_ZIP_EN = (FIX / 'dwd_district_EN_2026-11-30.zip').read_bytes()
IE_RAIN = (FIX / 'met_eireann_warning_IRELAND_2026-11-30.json').read_bytes()   # real answer, 2026-11-30 about 15:05 UTC
IE_ALL = (FIX / 'met_eireann_warning_ALL_2026-11-30.json').read_bytes()

# The German and Irish fixtures were saved on 2026-11-30 about 15:05 UTC; the job's clock is fixed there so their expiry and freshness rules are testable.
NOW_TS = calendar.timegm(time.strptime('2026-11-30T15:10:00', '%Y-%m-%dT%H:%M:%S'))
svc._clock = lambda: NOW_TS
DWD_LAST_MODIFIED = 'Mon, 30 Nov 2026 15:02:57 GMT'


def raw_answer(body, headers=None):
    return {'body': body, 'headers': headers or {}}


def fake_fetch(overrides=None):
    """A fetch that answers every feed from fixtures. overrides: {url_prefix: value or Exception}."""
    overrides = overrides or {}

    def fetch(url, timeout=40, *a, **k):
        if url == svc.de_ie.DWD_ZIP_DE and url not in overrides:
            return raw_answer(DWD_ZIP_DE, {'last-modified': DWD_LAST_MODIFIED})
        if url == svc.de_ie.DWD_ZIP_EN and url not in overrides:
            return raw_answer(DWD_ZIP_EN, {'last-modified': DWD_LAST_MODIFIED})
        if url == svc.de_ie.MEIE_WARNINGS and url not in overrides:
            return raw_answer(IE_RAIN, {'age': '120'})
        for prefix, value in overrides.items():
            if url.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        if url.startswith(svc.ECCC_ALERTS.split('?')[0]):
            return ECCC
        if url.startswith(svc.SMHI_WARNINGS):
            return SMHI
        if url == svc.HKO_WARNSUM:
            return HKO['warnsum']
        if url == svc.HKO_WARNINFO:
            return HKO['warningInfo']
        if url.startswith('https://api.weather.gov/alerts'):
            return {'features': []}
        if url.startswith('https://api.met.no'):
            return {'features': []}
        if url.startswith(svc.SACHET_WORKER):
            return {'alerts': []}
        raise AssertionError('unexpected fetch: ' + url)
    return fetch


class Eccc(unittest.TestCase):
    def test_one_bulletin_for_four_areas_is_one_warning_covering_all_of_them(self):
        alerts = svc.normalize_eccc(ECCC['features'])
        self.assertEqual(len(ECCC['features']), 6)
        self.assertEqual(len(alerts), 3)
        van = next(a for a in alerts if a['event'] == 'coastal flooding statement')
        self.assertEqual(len(van['polygons']), 4)
        self.assertEqual(len(van['area'].split('; ')), 4)
        self.assertEqual(van['source'], 'ECCC')
        self.assertEqual(van['shape'], 'official')
        self.assertEqual(van['id'], 'eccc:7102541693783250202611290518')

    def test_ended_and_test_messages_are_left_out(self):
        base = ECCC['features'][0]
        def with_props(**p):
            return [dict(base, properties=dict(base['properties'], **p))]
        self.assertEqual(svc.normalize_eccc(with_props(alert_type='ended')), [])
        self.assertEqual(svc.normalize_eccc(with_props(status_en='cancelled')), [])
        self.assertEqual(svc.normalize_eccc(with_props(status_en='test')), [])
        self.assertEqual(svc.normalize_eccc(with_props(alert_name_en='DRAFT warning')), [])
        self.assertEqual(len(svc.normalize_eccc(with_props(status_en='continued'))), 1)

    def test_severity_orders_by_type_without_assuming_colours_match_elsewhere(self):
        self.assertEqual(svc.eccc_severity('warning', 'red'), 'Extreme')
        self.assertEqual(svc.eccc_severity('warning', 'yellow'), 'Severe')
        self.assertEqual(svc.eccc_severity('watch', None), 'Moderate')
        self.assertEqual(svc.eccc_severity('advisory', 'yellow'), 'Minor')
        self.assertEqual(svc.eccc_severity('statement', None), 'Minor')
        self.assertEqual(svc.eccc_severity('x', None), 'Unknown')


class Smhi(unittest.TestCase):
    def test_one_alert_per_warning_area_with_shape_and_english_text(self):
        alerts = svc.normalize_smhi(SMHI)
        self.assertEqual(len(alerts), sum(len(w['warningAreas']) for w in SMHI))
        for a in alerts:
            self.assertEqual(a['source'], 'SMHI')
            self.assertTrue(a['polygons'])
            self.assertEqual(a['shape'], 'official')
        skane = next(a for a in alerts if 'Skåne' in a['area'])
        self.assertIn('water shortage', skane['event'].lower())
        self.assertIsNone(skane['ends'])        # open-ended: stays until SMHI removes it
        self.assertEqual(skane['severity'], 'Minor')

    def test_levels(self):
        self.assertEqual(svc.SMHI_SEVERITY['YELLOW'], 'Moderate')
        self.assertEqual(svc.SMHI_SEVERITY['RED'], 'Extreme')


class Hko(unittest.TestCase):
    def test_real_answer(self):
        alerts = svc.normalize_hko(HKO['warnsum'], HKO['warningInfo'])
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a['event'], 'Fire Danger Warning')
        self.assertEqual(a['severity'], 'Severe')
        self.assertEqual(a['area'], 'Hong Kong (territory-wide)')
        self.assertEqual(a['shape'], 'point')
        self.assertEqual(a['point'], svc.HK_POINT)
        self.assertIn('fire danger warning is Red', a['summary'])

    def test_cancelled_is_left_out_and_empty_is_a_real_all_clear(self):
        summary = {'WHOT': {'name': 'Very Hot Weather Warning', 'code': 'WHOT', 'type': 'Very Hot', 'actionCode': 'CANCEL', 'issueTime': '2026-11-28T06:00:00+08:00'}}
        self.assertEqual(svc.normalize_hko(summary, {}), [])
        self.assertEqual(svc.normalize_hko({}, {}), [])

    def test_malformed_raises_instead_of_looking_like_no_warnings(self):
        for bad in ([], {'WFIRE': {'code': 'x'}}, {'WFIRE': 'nope'}):
            with self.assertRaises(ValueError):
                svc.normalize_hko(bad, {})


class Collect(unittest.TestCase):
    def service(self, fetch, tmp):
        return svc.AlertsService(pathlib.Path(tmp), fetch=fetch)

    def test_all_five_national_sources_are_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.service(fake_fetch(), tmp)._collect()
            for name in ('ECCC', 'SMHI', 'HKO', 'DWD', 'Met Éireann'):
                self.assertTrue(sources[name]['ok'], name)
            self.assertEqual({a['source'] for a in alerts}, {'ECCC', 'SMHI', 'HKO', 'DWD', 'Met Éireann'})

    def test_a_partial_or_malformed_answer_is_a_failure_not_an_all_clear(self):
        partial = dict(ECCC, numberMatched=500)
        with tempfile.TemporaryDirectory() as tmp:
            _, sources = self.service(fake_fetch({svc.ECCC_ALERTS.split('?')[0]: partial, svc.SMHI_WARNINGS: {'oops': 1}, svc.HKO_WARNINFO: urllib.error.URLError('down')}), tmp)._collect()
            for name in ('ECCC', 'SMHI', 'HKO'):
                self.assertFalse(sources[name]['ok'], name)


class CarryForward(unittest.TestCase):
    def run_pair(self, tmp, second_fetch, gap, mutate=None):
        first = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())
        a1, s1 = first._collect()
        first.carry_forward(a1, s1, now=1_000_000)
        first._save_last_good()
        second = svc.AlertsService(pathlib.Path(tmp), fetch=second_fetch)
        if mutate:
            mutate(second)
        a2, s2 = second._collect()
        return second.carry_forward(a2, s2, now=1_000_000 + gap)

    def test_a_failed_source_keeps_its_last_good_alerts_for_30_minutes_and_says_so(self):
        down = fake_fetch({svc.SMHI_WARNINGS: urllib.error.URLError('down')})
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.run_pair(tmp, down, gap=10 * 60)
        smhi = [a for a in alerts if a['source'] == 'SMHI']
        self.assertTrue(smhi)
        self.assertTrue(all(a.get('stale') for a in smhi))
        self.assertTrue(sources['SMHI']['stale'])
        self.assertFalse(sources['SMHI']['ok'])
        self.assertIn('lastOkAt', sources['SMHI'])
        # sources that were read fine are untouched
        self.assertTrue(sources['ECCC']['ok'])
        self.assertFalse(any(a.get('stale') for a in alerts if a['source'] == 'ECCC'))

    def test_after_30_minutes_nothing_is_carried_and_the_source_is_unavailable(self):
        down = fake_fetch({svc.SMHI_WARNINGS: urllib.error.URLError('down')})
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.run_pair(tmp, down, gap=31 * 60)
        self.assertEqual([a for a in alerts if a['source'] == 'SMHI'], [])
        self.assertTrue(sources['SMHI']['unavailable'])
        self.assertFalse(sources['SMHI']['stale'])

    def test_a_carried_alert_never_outlives_its_own_end_time(self):
        down = fake_fetch({svc.ECCC_ALERTS.split('?')[0]: urllib.error.URLError('down')})
        def expire_soon(service):
            for entry in service.last_good.values():
                for a in entry['alerts']:
                    if a['source'] == 'ECCC':
                        a['ends'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(1_000_000 + 5 * 60))
        with tempfile.TemporaryDirectory() as tmp:
            alerts, _ = self.run_pair(tmp, down, gap=10 * 60, mutate=expire_soon)
        self.assertEqual([a for a in alerts if a['source'] == 'ECCC'], [])

    def test_a_source_that_answers_none_clears_its_old_alerts_at_once(self):
        # The authority says "no warnings" (a good, empty answer): a cancelled warning must not linger.
        none = fake_fetch({svc.SMHI_WARNINGS: []})
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.run_pair(tmp, none, gap=60)
        self.assertEqual([a for a in alerts if a['source'] == 'SMHI'], [])
        self.assertTrue(sources['SMHI']['ok'])
        self.assertFalse(sources['SMHI'].get('stale'))

    def test_no_history_and_a_failure_means_unavailable_not_empty_all_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch({svc.HKO_WARNSUM: urllib.error.URLError('down')}))
            alerts, sources = s._collect()
            alerts, sources = s.carry_forward(alerts, sources, now=5)
        self.assertTrue(sources['HKO']['unavailable'])
        self.assertIsNone(sources['HKO']['lastOkAt'])


class Snapshot(unittest.TestCase):
    def test_compact_carries_source_status_and_stale_flags_and_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch({svc.SMHI_WARNINGS: urllib.error.URLError('down')}))
            s.last_good = {'SMHI': {'t': time.time() - 300, 'alerts': [dict(a) for a in svc.normalize_smhi(SMHI)]}}
            s.refresh()
            out = build.compact(s.snapshot())
        self.assertEqual(out['schema'], 'olweather.alerts-compact.v1')
        self.assertTrue(out['sources']['SMHI']['stale'])
        self.assertFalse(out['sources']['SMHI']['ok'])
        self.assertIn('fetchedAt', out['sources']['ECCC'])
        stale = [a for a in out['alerts'] if a.get('stale')]
        self.assertTrue(stale and all(a['src'] == 'SMHI' for a in stale))
        hk = next(a for a in out['alerts'] if a['src'] == 'HKO')
        self.assertEqual(hk['point'], svc.HK_POINT)
        van = next(a for a in out['alerts'] if a['src'] == 'ECCC' and a['event'] == 'coastal flooding statement')
        self.assertTrue(van['shapes'])
        self.assertEqual(len(van['area'].split('; ')) >= 1, True)


def dwd_xml(zip_bytes):
    import zipfile, io
    z = zipfile.ZipFile(io.BytesIO(zip_bytes))
    return [z.read(n).decode('utf-8') for n in z.namelist()]


def tag(xml, name):
    import re
    m = re.search('<%s>([\\s\\S]*?)</%s>' % (name, name), xml)
    return m.group(1) if m else None


def point_in_ring(lon, lat, ring):
    inside = False
    for i in range(len(ring)):
        (x1, y1), (x2, y2) = ring[i - 1], ring[i]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


class Dwd(unittest.TestCase):
    """Germany (DWD). Real batch of 2026-11-30 (7 of the 22 warnings of that moment) and synthetic cases, labelled as such."""

    def alerts(self):
        return svc.de_ie.normalize_dwd(dwd_xml(DWD_ZIP_DE), dwd_xml(DWD_ZIP_EN), svc.simplify, NOW_TS)

    def test_real_batch_is_read_with_areas_and_outlines(self):
        alerts = self.alerts()
        self.assertEqual(len(alerts), 7)
        for a in alerts:
            self.assertEqual(a['source'], 'DWD')
            self.assertTrue(a['polygons'])
            self.assertEqual(a['shape'], 'official')
            self.assertTrue(a['area'])

    def test_wording_times_and_levels_are_carried_unchanged_with_the_german_original_beside_the_english(self):
        files = dwd_xml(DWD_ZIP_DE)
        english = dwd_xml(DWD_ZIP_EN)
        a = next(x for x in self.alerts() if x['id'].endswith('971b4fff-a914-4e52-8ab9-6baa2a6bb766'))
        de = next(x for x in files if '971b4fff' in tag(x, 'identifier'))
        en = next(x for x in english if '971b4fff' in tag(x, 'identifier'))
        self.assertEqual(a['headline'], tag(en, 'headline'))
        self.assertEqual(a['summary'], tag(en, 'description'))
        self.assertEqual(a['instruction'], tag(en, 'instruction'))
        self.assertEqual(a['native']['headline'], tag(de, 'headline'))
        self.assertEqual(a['native']['summary'], tag(de, 'description'))
        self.assertEqual(a['native']['instruction'], tag(de, 'instruction'))
        self.assertEqual(a['severity'], 'Moderate')
        self.assertEqual(a['certainty'], tag(de, 'certainty'))
        self.assertEqual(a['urgency'], tag(de, 'urgency'))
        self.assertEqual(a['ends'], '2026-11-30T19:00:00Z')            # 20:00 +01:00
        self.assertEqual(a['onset'], svc.de_ie._utc(tag(de, 'onset')))
        self.assertEqual(a['issued'], svc.de_ie._utc(tag(de, 'sent')))
        self.assertEqual(len(a['area'].split('; ')), 8)
        self.assertTrue(a['verbatim'])

    def test_source_credit_and_geodata_credit_travel_with_every_warning(self):
        for a in self.alerts():
            self.assertEqual(a['credit'], 'Quelle: Deutscher Wetterdienst / Source: Deutscher Wetterdienst')
            self.assertIn('GeoBasis-DE / BKG 2021 (Daten modifiziert)', a['geoCredit'])
            self.assertEqual(a['licence'], 'CC BY 4.0')

    def test_an_open_ended_warning_stays_open_and_an_expired_one_is_dropped(self):
        gusts = next(a for a in self.alerts() if a['native']['event'] == 'BÖEN')
        self.assertIsNone(gusts['ends'])
        later = svc.de_ie.normalize_dwd(dwd_xml(DWD_ZIP_DE), dwd_xml(DWD_ZIP_EN), svc.simplify, NOW_TS + 3 * 86400)
        self.assertTrue(any(a['native']['event'] == 'BÖEN' for a in later))     # still in the batch, so still shown
        self.assertEqual([a for a in later if a['ends'] and svc.de_ie._epoch(a['ends']) <= NOW_TS + 3 * 86400], [])
        self.assertLess(len(later), 7)

    def test_outlines_cover_the_districts_they_name(self):
        a = next(x for x in self.alerts() if x['id'].endswith('971b4fff-a914-4e52-8ab9-6baa2a6bb766'))
        lons = [p[0] for poly in a['polygons'] for p in poly[0]]
        lats = [p[1] for poly in a['polygons'] for p in poly[0]]
        self.assertTrue(5.0 < min(lons) and max(lons) < 16.0 and 47.0 < min(lats) and max(lats) < 55.5)

    def test_tests_exercises_cancellations_and_replaced_messages_are_left_out(self):
        de = dwd_xml(DWD_ZIP_DE)
        for status in ('Test', 'Exercise'):
            changed = [x.replace('<status>Actual</status>', '<status>%s</status>' % status) for x in de]
            self.assertEqual(svc.de_ie.normalize_dwd(changed, [], svc.simplify, NOW_TS), [])
        cancelled = [x.replace('<msgType>Alert</msgType>', '<msgType>Cancel</msgType>').replace('<msgType>Update</msgType>', '<msgType>Cancel</msgType>') for x in de]
        self.assertEqual(svc.de_ie.normalize_dwd(cancelled, [], svc.simplify, NOW_TS), [])
        update = next(x for x in de if '<msgType>Update</msgType>' in x)
        old_id = tag(update, 'references').split(',')[1]
        older = update.replace(tag(update, 'identifier'), old_id).replace('<msgType>Update</msgType>', '<msgType>Alert</msgType>')
        replaced = svc.de_ie.normalize_dwd([older, update], [], svc.simplify, NOW_TS)
        self.assertEqual(len(replaced), 1)

    def test_malformed_input_raises_instead_of_looking_like_no_warnings(self):
        for bad in (['not xml'], ['<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><identifier>x</identifier></alert>'],
                    ['<!DOCTYPE a [<!ENTITY e "x">]><alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><identifier>&e;</identifier></alert>']):
            with self.assertRaises(ValueError):
                svc.de_ie.normalize_dwd(bad, [], svc.simplify, NOW_TS)
        for bad_ring in ('47.0,12.0 abc,13.0 48.0,13.0', '97.0,12.0 47.0,13.0 48.0,13.0', '47.0,12.0 47.0,13.0'):
            with self.assertRaises(ValueError):
                svc.de_ie.ring_from_cap_polygon(bad_ring)
        self.assertEqual(svc.de_ie.ring_from_cap_polygon('47.0,12.0 47.0,13.0 48.0,13.0 47.0,12.0 47.0,12.0'), [(12.0, 47.0), (13.0, 47.0), (13.0, 48.0), (12.0, 47.0)])

    def test_an_empty_batch_is_a_real_all_clear_but_a_bad_download_is_a_failure(self):
        import zipfile, io
        buffer = io.BytesIO()
        zipfile.ZipFile(buffer, 'w').close()
        empty = raw_answer(buffer.getvalue(), {'last-modified': DWD_LAST_MODIFIED})
        self.assertEqual(svc.de_ie.dwd_alerts(lambda *a: empty, svc.simplify, NOW_TS), [])
        for answer in (raw_answer(b'<html>maintenance</html>', {'last-modified': DWD_LAST_MODIFIED}), raw_answer(DWD_ZIP_DE[:4000], {'last-modified': DWD_LAST_MODIFIED}), {'oops': 1}):
            with self.assertRaises(ValueError):
                svc.de_ie.dwd_alerts(lambda *a, r=answer: r, svc.simplify, NOW_TS)

    def test_a_batch_older_than_30_minutes_or_without_a_date_is_not_trusted(self):
        def fetch(modified):
            return lambda url, *a: raw_answer(DWD_ZIP_DE if url.endswith('_DE.zip') else DWD_ZIP_EN, {'last-modified': modified} if modified else {})
        with self.assertRaisesRegex(ValueError, 'older than 30 minutes'):
            svc.de_ie.dwd_alerts(fetch('Mon, 30 Nov 2026 14:30:00 GMT'), svc.simplify, NOW_TS)
        with self.assertRaisesRegex(ValueError, 'does not say'):
            svc.de_ie.dwd_alerts(fetch(None), svc.simplify, NOW_TS)
        with self.assertRaisesRegex(ValueError, 'does not say'):
            svc.de_ie.dwd_alerts(fetch('not a date'), svc.simplify, NOW_TS)
        self.assertEqual(len(svc.de_ie.dwd_alerts(fetch('Mon, 30 Nov 2026 14:41:00 GMT'), svc.simplify, NOW_TS)), 7)

    def test_a_zip_bomb_is_refused_before_it_is_inflated(self):
        import zipfile, io
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('big.xml', '<a>' + 'x' * 5_000_000 + '</a>')
        with self.assertRaisesRegex(ValueError, 'too large'):
            svc.de_ie._read_zip(buffer.getvalue())


class MetEireann(unittest.TestCase):
    """Ireland (Met Eireann). Real answers of 2026-11-30 about 15:05 UTC and synthetic cases, labelled as such."""

    def setUp(self):
        self.counties = svc.de_ie.load_ie_counties()
        self.rows = json.loads(IE_RAIN)

    def alerts(self, rows=None, now=NOW_TS):
        return svc.de_ie.normalize_met_eireann(self.rows if rows is None else rows, self.counties, now)

    def test_the_live_rain_warning_has_its_counties_and_wording_unchanged(self):
        a = self.alerts()[0]
        raw = self.rows[0]
        self.assertEqual(a['source'], 'Met Éireann')
        self.assertEqual(a['event'], raw['headline'])
        self.assertEqual(a['headline'], 'Status Yellow - Rain warning for Cork, Galway, Kerry')
        self.assertEqual(a['area'], 'Cork; Galway; Kerry')
        self.assertEqual(a['severity'], 'Moderate')
        self.assertEqual(a['certainty'], 'Likely')
        self.assertEqual(a['onset'], '2026-12-01T00:00:00Z')
        self.assertEqual(a['ends'], '2026-12-01T14:00:00Z')
        self.assertEqual(a['issued'], '2026-11-30T08:58:26Z')
        self.assertEqual(a['summary'], 'Persistent rain, turning heavy at times.\n\nBe aware of potential impacts:\n• Difficult travelling conditions\n• Localised flooding\n• Outdoor events impacted')
        self.assertEqual(a['shape'], 'regions')
        self.assertTrue(a['polygons'])
        self.assertTrue(a['verbatim'])

    def test_the_credit_names_met_eireann_the_licence_and_the_county_outlines(self):
        a = self.alerts()[0]
        self.assertIn('Copyright Met Éireann', a['credit'])
        self.assertIn('met.ie', a['credit'])
        self.assertIn('CC BY 4.0', a['credit'])
        self.assertIn('Tailte Éireann', a['geoCredit'])
        self.assertIn('Met-%C3%89ireann-Open-Data-Custom-Licence_Final.odt', a['licence'])

    def test_the_outlines_are_the_named_counties(self):
        a = self.alerts()[0]
        def inside(lat, lon):
            return any(point_in_ring(lon, lat, poly[0]) for poly in a['polygons'])
        self.assertTrue(inside(51.8985, -8.4756))     # Cork
        self.assertTrue(inside(53.2707, -9.0568))     # Galway
        self.assertTrue(inside(52.1409, -10.2686))    # Dingle, Kerry
        self.assertFalse(inside(53.3498, -6.2603))    # Dublin
        self.assertFalse(inside(52.6638, -8.6267))    # Limerick

    def test_expired_warnings_are_removed_at_once(self):
        end = svc.de_ie._epoch('2026-12-01T14:00:00Z')
        self.assertEqual(len(self.alerts(now=end - 1)), 1)
        self.assertEqual(self.alerts(now=end), [])
        self.assertEqual(self.alerts(now=end + 3600), [])

    def test_a_marine_warning_has_no_shape_and_is_never_placed_on_land(self):
        marine = [r for r in json.loads(IE_ALL) if all(code.startswith('EI8') for code in r['regions'])]
        self.assertEqual(len(marine), 3)
        for a in svc.de_ie.normalize_met_eireann(marine, self.counties, svc.de_ie._epoch('2026-11-30T15:10:00Z')):
            self.assertEqual(a['polygons'], [])
            self.assertEqual(a['shape'], 'none')
            self.assertIsNone(a['point'])
            self.assertEqual(a['area'], '')

    def test_cancelled_is_left_out_and_an_empty_list_is_a_real_all_clear(self):
        self.assertEqual(self.alerts([dict(self.rows[0], status='Cancelled')]), [])
        self.assertEqual(self.alerts([]), [])

    def test_malformed_input_raises_instead_of_looking_like_no_warnings(self):
        for bad in ({'warnings': []}, None, ['x'], [dict(self.rows[0], expiry='soon')], [{k: v for k, v in self.rows[0].items() if k != 'capId'}],
                    [dict(self.rows[0], regions=['EI04', ''])]):
            with self.assertRaises(ValueError):
                svc.de_ie.normalize_met_eireann(bad, self.counties, NOW_TS)

    def test_html_is_reduced_to_text_without_changing_the_words(self):
        self.assertEqual(svc.de_ie.html_to_text('<p>One &amp; two</p><p>Three<br/>four</p><ul><li>a</li><li>b &lt; c</li></ul>'), 'One & two\n\nThree\nfour\n• a\n• b < c')

    def test_the_county_file_has_the_26_counties_with_the_codes_of_the_live_warning(self):
        self.assertEqual(len(self.counties), 26)
        self.assertEqual([self.counties[c]['name'] for c in ('EI04', 'EI10', 'EI11')], ['Cork', 'Galway', 'Kerry'])

    def test_a_stale_cdn_copy_is_refused_and_a_young_one_accepted(self):
        with self.assertRaisesRegex(ValueError, 'older than 30 minutes'):
            svc.de_ie.met_eireann_alerts(lambda *a: raw_answer(IE_RAIN, {'age': '4000'}), NOW_TS)
        self.assertEqual(len(svc.de_ie.met_eireann_alerts(lambda *a: raw_answer(IE_RAIN, {'age': '234'}), NOW_TS)), 1)
        self.assertEqual(len(svc.de_ie.met_eireann_alerts(lambda *a: raw_answer(b'\xef\xbb\xbf' + IE_RAIN), NOW_TS)), 1)
        for body in (b'', b'<html>upgrade</html>', b'{"warnings": []}'):
            with self.assertRaises(ValueError):
                svc.de_ie.met_eireann_alerts(lambda *a, b=body: raw_answer(b), NOW_TS)


class GermanAndIrishInTheJob(unittest.TestCase):
    def service(self, fetch, tmp):
        return svc.AlertsService(pathlib.Path(tmp), fetch=fetch)

    def test_a_failed_german_or_irish_feed_is_a_failure_not_an_all_clear(self):
        broken = fake_fetch({svc.de_ie.DWD_ZIP_EN: urllib.error.URLError('down'), svc.de_ie.MEIE_WARNINGS: raw_answer(b'<html>x</html>')})
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.service(broken, tmp)._collect()
        self.assertFalse(sources['DWD']['ok'])
        self.assertFalse(sources['Met Éireann']['ok'])
        self.assertEqual([a for a in alerts if a['source'] in ('DWD', 'Met Éireann')], [])

    def test_a_stale_german_batch_is_a_failure(self):
        stale = fake_fetch({svc.de_ie.DWD_ZIP_DE: raw_answer(DWD_ZIP_DE, {'last-modified': 'Mon, 30 Nov 2026 12:00:00 GMT'})})
        with tempfile.TemporaryDirectory() as tmp:
            _, sources = self.service(stale, tmp)._collect()
        self.assertFalse(sources['DWD']['ok'])
        self.assertIn('older than 30 minutes', sources['DWD']['error'])

    def test_last_good_alerts_are_kept_for_30_minutes_marked_stale_then_the_source_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())
            a1, s1 = first._collect()
            first.carry_forward(a1, s1, now=NOW_TS)
            first._save_last_good()
            down = fake_fetch({svc.de_ie.DWD_ZIP_DE: urllib.error.URLError('down'), svc.de_ie.MEIE_WARNINGS: urllib.error.URLError('down')})
            second = svc.AlertsService(pathlib.Path(tmp), fetch=down)
            a2, s2 = second._collect()
            alerts, sources = second.carry_forward(a2, s2, now=NOW_TS + 10 * 60)
            for name in ('DWD', 'Met Éireann'):
                carried = [a for a in alerts if a['source'] == name]
                self.assertTrue(carried, name)
                self.assertTrue(all(a.get('stale') for a in carried))
                self.assertTrue(sources[name]['stale'])
                self.assertFalse(sources[name]['ok'])
            third = svc.AlertsService(pathlib.Path(tmp), fetch=down)
            a3, s3 = third._collect()
            alerts, sources = third.carry_forward(a3, s3, now=NOW_TS + 31 * 60)
            for name in ('DWD', 'Met Éireann'):
                self.assertEqual([a for a in alerts if a['source'] == name], [])
                self.assertTrue(sources[name]['unavailable'])

    def test_a_carried_irish_warning_never_outlives_its_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())
            a1, s1 = first._collect()
            first.carry_forward(a1, s1, now=NOW_TS)
            down = fake_fetch({svc.de_ie.MEIE_WARNINGS: urllib.error.URLError('down')})
            second = svc.AlertsService(pathlib.Path(tmp), fetch=down)
            second.last_good = first.last_good
            a2, s2 = second._collect()
            expiry = svc.de_ie._epoch('2026-12-01T14:00:00Z')
            alerts, _ = second.carry_forward(a2, s2, now=NOW_TS + 20 * 60)
            self.assertTrue([a for a in alerts if a['source'] == 'Met Éireann'])
            second.last_good['Met Éireann']['t'] = expiry - 60
            a3, s3 = second._collect()
            alerts, _ = second.carry_forward(a3, s3, now=expiry + 60)
            self.assertEqual([a for a in alerts if a['source'] == 'Met Éireann'], [])

    def test_the_compact_file_keeps_german_and_irish_text_whole_with_the_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self.service(fake_fetch(), tmp)
            s.refresh()
            state = s.snapshot()
            out = build.compact(state)
        by_src = {}
        for a in out['alerts']:
            by_src.setdefault(a['src'], []).append(a)
        self.assertEqual(len(by_src['DWD']), 7)
        for a in by_src['DWD']:
            self.assertEqual(a['credit'], 'Quelle: Deutscher Wetterdienst / Source: Deutscher Wetterdienst')
            self.assertTrue(a['verbatim'])
            self.assertTrue(a['issued'])
            self.assertTrue(a['shapes'])
        full = {a['id']: a for a in state['alerts']}
        for a in by_src['DWD']:
            self.assertEqual(a['area'], full[a['id']]['area'])                                  # the whole area text, however long
            self.assertTrue(a['summary'].startswith(full[a['id']]['summary']))                   # the whole description, newlines kept
        rain = by_src['Met Éireann'][0]
        self.assertEqual(rain['event'], 'Status Yellow - Rain warning for Cork, Galway, Kerry')
        self.assertIn('\n• Localised flooding', rain['summary'])
        self.assertIn('Copyright Met Éireann', rain['credit'])
        self.assertIn('Tailte Éireann', rain['geoCredit'])
        self.assertTrue(out['sources']['DWD']['ok'])
        self.assertTrue(out['sources']['Met Éireann']['ok'])
        self.assertNotIn('credit', next(a for a in out['alerts'] if a['src'] == 'ECCC'))


class GermanyFile(unittest.TestCase):
    """The small file the Worker reads for a place in Germany: the Worker never opens DWD's zip."""

    def refresh(self, fetch=None):
        with tempfile.TemporaryDirectory() as tmp:
            s = svc.AlertsService(pathlib.Path(tmp), fetch=fetch or fake_fetch())
            s.refresh()
            return s.snapshot(), s.de_inputs

    def test_the_file_carries_every_warning_whole_with_its_districts_and_the_source_status(self):
        state, inputs = self.refresh()
        out = svc.de_ie.build_de_file(inputs['alerts'], inputs['source'], '2026-11-30T15:10:00Z')
        self.assertEqual(out['schema'], 'olweather.alerts-de.v1')
        self.assertEqual(out['credit'], 'Quelle: Deutscher Wetterdienst / Source: Deutscher Wetterdienst')
        self.assertTrue(out['source']['ok'])
        self.assertEqual(len(out['alerts']), 7)
        files = dwd_xml(DWD_ZIP_DE)
        english = dwd_xml(DWD_ZIP_EN)
        a = next(x for x in out['alerts'] if x['id'].endswith('971b4fff-a914-4e52-8ab9-6baa2a6bb766'))
        de = next(x for x in files if '971b4fff' in tag(x, 'identifier'))
        en = next(x for x in english if '971b4fff' in tag(x, 'identifier'))
        self.assertEqual(a['de'], {'event': tag(de, 'event'), 'headline': tag(de, 'headline'), 'description': tag(de, 'description'), 'instruction': tag(de, 'instruction')})
        self.assertEqual(a['en']['headline'], tag(en, 'headline'))
        self.assertEqual(a['en']['description'], tag(en, 'description'))
        self.assertEqual(a['en']['instruction'], tag(en, 'instruction'))
        self.assertEqual(a['severity'], 'Moderate')
        self.assertEqual(a['ends'], '2026-11-30T19:00:00Z')
        self.assertEqual(len(a['cells']), 8)
        for c in a['cells']:
            self.assertTrue(out['cells'][c]['p'])
        w, s, e, n = a['box']
        self.assertTrue(5 < w < e < 16 and 47 < s < n < 55.5)

    def test_districts_are_stored_once_and_shared_by_the_warnings_that_name_them(self):
        _, inputs = self.refresh()
        out = svc.de_ie.build_de_file(inputs['alerts'], inputs['source'], 'x')
        named = [c for a in out['alerts'] for c in a['cells']]
        self.assertLessEqual(len(out['cells']), len(named))

    def test_the_private_geometry_never_reaches_the_shared_files(self):
        state, _ = self.refresh()
        text = json.dumps(state)
        self.assertNotIn('_cells', text)
        self.assertNotIn('_meta', text)
        self.assertNotIn('de_inputs', text)
        out = build.compact(state)
        self.assertNotIn('_cells', json.dumps(out))

    def test_a_run_that_could_not_read_dwd_says_so_in_the_file(self):
        down = fake_fetch({svc.de_ie.DWD_ZIP_DE: urllib.error.URLError('down')})
        with tempfile.TemporaryDirectory() as tmp:
            s = svc.AlertsService(pathlib.Path(tmp), fetch=down)
            s.refresh()
            inputs = s.de_inputs
        out = svc.de_ie.build_de_file(inputs['alerts'], inputs['source'], 'x')
        self.assertFalse(out['source']['ok'])
        self.assertTrue(out['source']['unavailable'])
        self.assertEqual(out['alerts'], [])

    # The whole run is on the fixed clock: the fixtures' own expiry times are real 2026-11-30 times, so a real clock would make this test fail as they pass.
    @unittest.mock.patch('time.time', lambda: NOW_TS)
    def test_a_stale_carried_run_marks_the_file_stale_and_keeps_the_alerts_for_at_most_30_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())
            a1, s1 = first._collect()
            first.carry_forward(a1, s1, now=NOW_TS)
            first._save_last_good()
            second = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch({svc.de_ie.DWD_ZIP_DE: urllib.error.URLError('down')}))
            second.refresh()
            inputs = second.de_inputs
        out = svc.de_ie.build_de_file(inputs['alerts'], inputs['source'], 'x')
        self.assertTrue(out['source']['stale'])
        self.assertFalse(out['source']['ok'])
        self.assertEqual(len(out['alerts']), 7)
        self.assertTrue(all(a['cells'] for a in out['alerts']))

    def test_the_germany_file_is_small_enough_for_the_worker(self):
        _, inputs = self.refresh()
        text = json.dumps(svc.de_ie.build_de_file(inputs['alerts'], inputs['source'], 'x'), separators=(',', ':'), ensure_ascii=False)
        self.assertLess(len(text), 120 * 1024)    # 7 warnings of the saved batch; the whole real batch (22 warnings) is measured in the report

    def test_the_kv_writer_refreshes_the_germany_file_every_10_minutes_even_when_unchanged(self):
        text = '{"a":1}'
        last = {'hash': kvw.content_hash(text), 'at': 1000}
        self.assertEqual(kvw.should_write(text, last, 1000 + 11 * 60, kvw.KEY_HEARTBEATS['alerts-de']), (True, 'heartbeat'))
        self.assertEqual(kvw.should_write(text, last, 1000 + 11 * 60, kvw.HEARTBEAT_SECONDS), (False, 'unchanged'))


class KvWrite(unittest.TestCase):
    def doc(self, generated='2026-11-29T10:00:00Z', count=3):
        return json.dumps({'schema': 'olweather.alerts-compact.v1', 'generatedAt': generated,
                           'sources': {'ECCC': {'ok': True, 'count': count, 'fetchedAt': generated}}, 'alerts': [{'id': str(i)} for i in range(count)]})

    def test_ignores_timestamps_but_not_content(self):
        self.assertEqual(kvw.content_hash(self.doc('2026-11-29T10:00:00Z')), kvw.content_hash(self.doc('2026-11-29T10:05:00Z')))
        self.assertNotEqual(kvw.content_hash(self.doc(count=3)), kvw.content_hash(self.doc(count=4)))

    def test_write_rule(self):
        text = self.doc()
        last = {'hash': kvw.content_hash(text), 'at': 1000}
        self.assertEqual(kvw.should_write(text, None, 5000), (True, 'first write'))
        self.assertEqual(kvw.should_write(text, last, 1000 + 5 * 60), (False, 'unchanged'))
        self.assertEqual(kvw.should_write(self.doc(count=4), last, 1000 + 60), (True, 'new warning'))
        self.assertEqual(kvw.should_write(text, last, 1000 + 20 * 60), (True, 'heartbeat'))

    def warn(self, *alerts, ok=True):
        return json.dumps({'schema': 'olweather.alerts-compact.v1', 'generatedAt': '2026-12-08T00:00:00Z', 'sources': {'NWS': {'ok': ok}},
                           'alerts': [{'id': i, 'src': 'NWS', 'event': e, 'area': ar, 'sev': sv, 'ends': en} for i, e, ar, sv, en in alerts]})

    def last_of(self, text, at=1000):
        return {'hash': kvw.content_hash(text), 'at': at, 'keys': sorted(kvw.warning_keys(text))}

    def test_new_meteoalarm_warnings_wait_for_the_edit_gap(self):
        # Owner 2026-12-29: MeteoAlarm is for map outlines, WeatherAPI already gives the fast text; new Europe warnings may wait 15 min
        # so a busy European day cannot push KV past the free plan's 1,000 writes a day (job already ~770).
        old = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'))
        new = json.loads(old)
        new['alerts'].append({'id': 'm', 'src': 'MeteoAlarm', 'event': 'Wind', 'area': 'Lazio', 'sev': 2, 'ends': 'x'})
        new = json.dumps(new)
        self.assertEqual(kvw.should_write(new, self.last_of(old), 1000 + 60), (False, 'changed, waits for the edit gap'))
        self.assertEqual(kvw.should_write(new, self.last_of(old), 1000 + 15 * 60), (True, 'changed'))

    def test_a_new_warning_is_written_at_once(self):
        old = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'))
        new = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'), ('b', 'Tornado Warning', 'Dallas, TX', 4, 'y'))
        self.assertEqual(kvw.should_write(new, self.last_of(old), 1000 + 60), (True, 'new warning'))

    def test_a_higher_severity_or_a_new_area_is_written_at_once(self):
        old = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'))
        self.assertEqual(kvw.should_write(self.warn(('a2', 'Flood Watch', 'King, WA', 3, 'x')), self.last_of(old), 1060)[0], True)
        self.assertEqual(kvw.should_write(self.warn(('a', 'Flood Watch', 'King, WA; Pierce, WA', 2, 'x')), self.last_of(old), 1060)[0], True)

    def test_an_update_waits_at_most_the_edit_gap(self):
        old = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'))
        upd = self.warn(('a2', 'Flood Watch', 'King, WA', 2, 'later'))      # same warning re-issued with a new id and end time
        last = self.last_of(old)
        self.assertEqual(kvw.should_write(upd, last, 1000 + 5 * 60), (False, 'changed, waits for the edit gap'))
        self.assertEqual(kvw.should_write(upd, last, 1000 + 15 * 60), (True, 'changed'))
        gone = self.warn()                                                   # expired or cancelled
        self.assertEqual(kvw.should_write(gone, last, 1000 + 10 * 60)[0], False)
        self.assertEqual(kvw.should_write(gone, last, 1000 + 15 * 60), (True, 'changed'))

    def test_an_old_state_without_keys_writes_once(self):
        old = self.warn(('a', 'Flood Watch', 'King, WA', 2, 'x'))
        self.assertEqual(kvw.should_write(self.warn(('a', 'Flood Watch', 'King, WA', 2, 'y')), {'hash': kvw.content_hash(old), 'at': 1000}, 1060), (True, 'new warning'))

    def test_germany_keys_use_event_and_districts(self):
        de = json.dumps({'alerts': [{'id': 'x1', 'severity': 'Moderate', 'cells': ['B', 'A'], 'de': {'event': 'GLÄTTE'}}]})
        self.assertEqual(kvw.warning_keys(de), {'None|GLÄTTE|A,B|Moderate'})

    def test_a_busy_day_stays_well_under_the_free_limit_and_no_edit_waits_over_20_minutes(self):
        # every 5-minute run sees an updated warning, and every hour a new one: the worst ordinary day
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            writes, last_change_at, worst = [], {}, [0]
            class Resp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False
            opener = lambda req, timeout=60: (writes.append(req.full_url), Resp())[1]
            pending = {}
            for i in range(288):
                now = 1_000_000 + i * 300
                rows = [('n%d' % h, 'Warning %d' % h, 'Area %d' % h, 3, 'v') for h in range(i // 12 + 1)]
                rows.append(('u', 'Flood Watch', 'King, WA', 2, 'edit %d' % i))
                text = self.warn(*rows)
                for key, name in (('alerts-compact', 'a.json'), ('alerts', 'b.json')):
                    (tmp / name).write_text(text, encoding='utf-8')
                    pending.setdefault(key, now)
                done = kvw.run([('alerts-compact', tmp / 'a.json'), ('alerts', tmp / 'b.json')], tmp / 'state.json', 'a' * 32, 'a' * 32, 'tok', now=now, opener=opener)
                for key in done:
                    worst[0] = max(worst[0], now - pending.pop(key))
            self.assertLessEqual(len(writes), 2 * (24 * 4 + 24 + 1))         # an edit write every 15 minutes at most, plus 24 new warnings
            self.assertLessEqual(worst[0], 20 * 60)                           # no change waits over 15 minutes plus one 5-minute run

    def test_a_day_of_unchanged_runs_writes_far_fewer_than_288_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / 'a.json').write_text(self.doc(), encoding='utf-8')
            (tmp / 'b.json').write_text(self.doc(), encoding='utf-8')
            writes = []
            class Resp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False
            opener = lambda req, timeout=60: (writes.append(req.full_url), Resp())[1]
            acct = ns = 'a' * 32
            for i in range(288):
                kvw.run([('alerts-compact', tmp / 'a.json'), ('alerts', tmp / 'b.json')], tmp / 'state.json', acct, ns, 'tok', now=1_000_000 + i * 300, opener=opener)
            self.assertLessEqual(len(writes), 2 * (24 * 3 + 1))   # first write + a heartbeat every 20 minutes (rounded up to the 5-minute rhythm: 4 runs)
            self.assertLess(len(writes), 288 * 2 / 3)

    def test_a_failed_write_stops_the_job_without_leaking_the_token(self):
        def boom(req, timeout=60):
            raise urllib.error.HTTPError(req.full_url, 403, 'secret body tok', {}, None)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / 'a.json').write_text(self.doc(), encoding='utf-8')
            with self.assertRaises(SystemExit) as caught:
                kvw.run([('alerts-compact', tmp / 'a.json')], tmp / 's.json', 'a' * 32, 'b' * 32, 'tok', opener=boom)
        self.assertNotIn('tok', str(caught.exception))
        self.assertNotIn('secret body', str(caught.exception))

    def test_refuses_odd_ids_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / 'bad.json').write_text('not json', encoding='utf-8')
            with self.assertRaises(ValueError):
                kvw.run([('alerts-compact', tmp / 'bad.json')], tmp / 's.json', 'a' * 32, 'b' * 32, 'tok')
            (tmp / 'ok.json').write_text(self.doc(), encoding='utf-8')
            with self.assertRaises(SystemExit):
                kvw.run([('alerts-compact', tmp / 'ok.json')], tmp / 's.json', '../evil', 'b' * 32, 'tok')



# ---------------------------------------------------------------- Brazil (INMET), Mexico (SMN), South Africa (SAWS): real files saved 2026-12-17
import alerts_cap_feeds as capf   # noqa: E402
from datetime import datetime as _dt, timedelta as _td, timezone as _tz   # noqa: E402
CAP_NOW = _dt(2026, 12, 17, 9, 0, tzinfo=_tz.utc)


def _fix(name):
    return (FIX / name).read_text(encoding='utf-8')


class CapFeedTests(unittest.TestCase):
    def test_each_real_cap_file_gives_its_own_polygon_in_lon_lat(self):
        for name, lon_range, lat_range in (('inmet_cap_2026-12-17.xml', (-75, -30), (-35, 6)),
                                           ('smn_mexico_cap_2026-12-17.xml', (-119, -85), (14, 33)),
                                           ('saws_cap_2026-12-17.xml', (16, 33), (-35, -22))):
            doc = capf.parse_cap_doc(_fix(name), svc.parse_polygon_xml)
            self.assertTrue(doc and doc['polygons'], name)
            lon, lat = doc['polygons'][0][0][0]
            self.assertTrue(lon_range[0] <= lon <= lon_range[1] and lat_range[0] <= lat <= lat_range[1], (name, lon, lat))
            self.assertTrue(doc['identifier'] and doc['expires'] and doc['event'], name)

    def test_saws_newer_file_of_the_same_warning_replaces_the_older(self):
        new = _fix('saws_cap_2026-12-17.xml')   # real 2026-12-16 update; its 2026-12-15 forerunner has the same 32-hex key
        old = new.replace('2026.12.16.10.09.00', '2026.12.15.14.06.40').replace('<sent>2026-12-16T10:09:00', '<sent>2026-12-15T14:06:40')
        index = ('<rss><channel><item><link>http://www.weathersa.co.za/Documents/Warnings/FS_A_20261216_101158.xml</link></item>'
                 '<item><link>http://www.weathersa.co.za/Documents/Warnings/FS_B_20261215_140650.xml</link></item></channel></rss>')
        fetch = lambda url, *a: index if 'RssFeed' in url else (new if 'FS_A' in url else old)
        with tempfile.TemporaryDirectory() as d:
            out = capf.feed_alerts(capf.FEEDS[2], fetch, capf.CapDocCache(d), svc.parse_polygon_xml, svc.hazard_kind, CAP_NOW)
        self.assertEqual([a['id'] for a in out], ['saws:9d01eda6afc2c1f3771c44df8da10c9a2026.12.16.10.09.00'])
        self.assertEqual(out[0]['kind'], 'thunder')

    def test_replaced_cancelled_expired_and_repeated_warnings_are_dropped(self):
        base = {'msgType': 'Alert', 'references': [], 'expires': '2026-12-18T00:00:00Z', 'sent': '2026-12-17T00:00:00Z'}
        docs = [dict(base, identifier='old'), dict(base, identifier='new', msgType='Update', references=['old']),
                dict(base, identifier='gone', msgType='Cancel'), dict(base, identifier='past', expires='2026-12-17T08:00:00Z'),
                dict(base, identifier='twice', sent='2026-12-16T00:00:00Z'), dict(base, identifier='twice', sent='2026-12-17T01:00:00Z', event='newest')]
        kept = capf.current_docs(docs, CAP_NOW)
        self.assertEqual(sorted(d['identifier'] for d in kept), ['new', 'twice'])
        self.assertEqual([d.get('event') for d in kept if d['identifier'] == 'twice'], ['newest'])

    def test_index_opens_only_recent_or_unfinished_entries_on_allowed_hosts(self):
        inmet = capf.index_links('inmet', _fix('inmet_rss_2026-12-17.xml'), CAP_NOW)
        self.assertTrue(inmet and all(u.startswith('https://apiprevmet3.inmet.gov.br/') for u in inmet))
        saws = capf.index_links('saws', _fix('saws_rss_2026-12-17.xml'), CAP_NOW)
        self.assertTrue(all(u.startswith('https://www.weathersa.co.za/') for u in saws))
        self.assertFalse(any('2025' in u for u in saws))   # last year's files are never opened
        mx = capf.index_links('atom', _fix('smn_mexico_atom_2026-12-17.xml'), CAP_NOW)
        self.assertTrue(mx and all(u.startswith('https://smn.conagua.gob.mx/') for u in mx))
        self.assertEqual(capf.index_links('saws', '<item><link>https://evil.example/x_20261217_000000.xml</link></item>', CAP_NOW), [])

    def test_feed_reads_each_cap_once_then_from_cache_and_failure_raises(self):
        calls = []
        cap = _fix('smn_mexico_cap_2026-12-17.xml').replace('2026-12-16T06:00:00-06:00', '2026-12-18T06:00:00-06:00')
        def fetch(url, timeout=30, accept=''):
            calls.append(url)
            return _fix('smn_mexico_atom_2026-12-17.xml') if url.endswith('cap.php') else cap
        feed = capf.FEEDS[1]
        with tempfile.TemporaryDirectory() as d:
            cache = capf.CapDocCache(d)
            first = capf.feed_alerts(feed, fetch, cache, svc.parse_polygon_xml, svc.hazard_kind, CAP_NOW)
            n = len(calls)
            again = capf.feed_alerts(feed, fetch, cache, svc.parse_polygon_xml, svc.hazard_kind, CAP_NOW)
        self.assertTrue(first and first[0]['polygons'] and first[0]['shape'] == 'official')
        self.assertEqual(first[0]['source'], 'SMN Mexico')
        self.assertEqual(first[0]['kind'], 'flood')   # "Aviso de Lluvias"
        self.assertEqual(len(again), len(first))
        self.assertEqual(len(calls) - n, 0)           # second run: nothing (SMN's slow index is reused for 15 min, CAP files cached)

    def test_slow_index_reused_then_refetched_and_old_copy_expires(self):
        feed = capf.FEEDS[1]
        self.assertTrue(feed.get('slow'))
        calls = []
        def ok(url, timeout=30, accept=''):
            calls.append(timeout)
            return '<feed>new</feed>'
        def down(*a, **k):
            raise TimeoutError('slow')
        with tempfile.TemporaryDirectory() as d:
            cache = capf.CapDocCache(d)
            self.assertEqual(capf._index(feed, ok, cache), '<feed>new</feed>')
            self.assertEqual(calls, [90])                                     # one fetch, 90 s allowed
            self.assertEqual(capf._index(feed, down, cache), '<feed>new</feed>')   # fresh copy: no fetch
            cache.docs['index:' + feed['index']]['t'] -= 20 * 60
            self.assertEqual(capf._index(feed, down, cache), '<feed>new</feed>')   # due, fetch fails, 20 min copy used
            cache.docs['index:' + feed['index']]['t'] -= 50 * 60
            with self.assertRaises(TimeoutError):
                capf._index(feed, down, cache)                                # over 1 h: reported unavailable
            cache.save()
            self.assertIn('index:' + feed['index'], capf.CapDocCache(d).docs)  # survives between runs

    def test_only_brazil_is_published_for_now(self):
        self.assertEqual(capf.PUBLISHED, {'INMET'})   # SAWS: terms; SMN Mexico: index too slow

    def test_brazil_file_has_only_inmet_warnings_with_polygons(self):
        poly = [[[[-47.0, -15.0], [-46.0, -15.0], [-46.0, -16.0], [-47.0, -15.0]]]]
        state = {'fetchedAt': '2026-12-17T06:00:00Z', 'sources': {'INMET': {'ok': True, 'count': 2}},
                 'alerts': [{'id': 'inmet:1', 'source': 'INMET', 'event': 'Tempestade', 'severity': 'Moderate', 'polygons': poly, 'zoneIds': []},
                            {'id': 'inmet:2', 'source': 'INMET', 'event': 'x', 'polygons': []},
                            {'id': 'nws:1', 'source': 'NWS', 'event': 'Flood', 'polygons': poly}]}
        out = build.build_br_file(state)
        self.assertEqual(out['schema'], 'olweather.alerts-br.v1')
        self.assertEqual(out['generatedAt'], '2026-12-17T06:00:00Z')
        self.assertTrue(out['source']['ok'])
        self.assertEqual([a['id'] for a in out['alerts']], ['inmet:1'])
        self.assertEqual(out['alerts'][0]['polygons'], poly)
        self.assertNotIn('zoneIds', out['alerts'][0])
        self.assertFalse(build.build_br_file({'alerts': []})['source']['ok'])   # INMET not read: the Worker reports unavailable
        self.assertEqual(kvw.KEY_HEARTBEATS['alerts-br'], 20 * 60)

    def test_weatherapi_pins_are_points_never_official_and_held_back(self):
        self.assertTrue(svc.PUBLISH_TEXT_PINS)   # on since 2026-12-18: the app (5.5.0) and the website say "Government warning via WeatherAPI"
        out = svc.normalize_text_pins({'pins': [
            {'id': 'weatherapi:ab12', 'lat': 43.77, 'lon': 11.25, 'place': 'Florence, Tuscany, Italy', 'event': 'Moderate rain warning',
             'severity': 'Moderate', 'area': 'Toscana', 'message': 'Heavy rain.', 'starts': '2026-12-17T06:00:00.000Z', 'ends': '2026-12-18T22:59:00.000Z'},
            {'id': 'bad'},
        ]})
        self.assertEqual(len(out), 1)
        a = out[0]
        self.assertEqual((a['shape'], a['point'], a['polygons']), ('point', [11.25, 43.77], []))
        self.assertEqual(a['source'], 'WeatherAPI')
        self.assertNotIn('fficial', a['issuer'])
        self.assertEqual(a['kind'], 'flood')
        self.assertIn('Toscana', a['area'])
        with self.assertRaises(ValueError):
            svc.normalize_text_pins({'error': 'x'})

    def test_malformed_index_raises(self):
        with self.assertRaises(ValueError):
            capf.feed_alerts(capf.FEEDS[1], lambda *a, **k: 'not a feed', capf.CapDocCache(tempfile.gettempdir() + '/none'), svc.parse_polygon_xml, svc.hazard_kind, CAP_NOW)

    def test_portuguese_and_spanish_events_get_icons(self):
        self.assertEqual(svc.hazard_kind('INMET', 'Tempestade'), 'thunder')
        self.assertEqual(svc.hazard_kind('INMET', 'Acumulado de Chuva'), 'flood')
        self.assertEqual(svc.hazard_kind('SMN Mexico', 'Aviso de Lluvias'), 'flood')
        self.assertEqual(svc.hazard_kind('INMET', 'Onda de Calor'), 'heat')
        self.assertEqual(svc.hazard_kind('NWS', 'Winter Storm Warning'), 'winter')   # English unchanged


import alerts_meteoalarm as ma   # noqa: E402
import contextlib, io, urllib.parse   # noqa: E402
MA = json.loads((FIX / 'meteoalarm_sample.json').read_text(encoding='utf-8'))   # SYNTHETIC, built from the public schema (see its _comment)
MA_NOW = _dt(2026, 12, 29, 12, 0, tzinfo=_tz.utc)
MA_TOKEN = 'test-token-not-real'


class MeteoAlarmFetch:
    """Answers the MeteoAlarm index from the synthetic fixture and records every call (url, auth)."""
    def __init__(self, red=None, caps=None, fail=()):
        self.red = MA['pages']['red'] if red is None else red
        self.caps = MA['caps'] if caps is None else caps
        self.fail, self.calls = fail, []

    def __call__(self, url, timeout=40, accept='', auth=None):
        self.calls.append((url, auth))
        if any(url.startswith(f) for f in self.fail):
            raise urllib.error.URLError('down')
        if url.startswith(ma.API):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            assert q['datetime'] and '/' in q['active'] and not q['active'].endswith('/'), q   # the live API refuses an open end
            if not q['awareness_level'].startswith('4;'):
                return MA['pages']['other']
            return self.red[int(q['page']) - 1]
        if url in self.caps:
            return self.caps[url]
        if url in MA['geometries']:
            return MA['geometries'][url]
        raise urllib.error.HTTPError(url, 404, 'not found', {}, None)


class MeteoAlarm(unittest.TestCase):
    def run_reader(self, fetch, cache=None):
        cache = cache or capf.CapDocCache(tempfile.mkdtemp())
        with unittest.mock.patch.object(ma, 'RETRY_PAUSE', 0):
            return ma.meteoalarm_alerts(fetch, cache, svc.polygons_of, MA_NOW, secret=MA_TOKEN), cache

    def test_mapping_level_type_language_times_and_attribution(self):
        out, _ = self.run_reader(MeteoAlarmFetch())
        by = {a['id']: a for a in out}
        self.assertEqual(set(by), {'meteoalarm:a-at', 'meteoalarm:a-fr', 'meteoalarm:a-es:1', 'meteoalarm:a-es:3'})   # DE skipped (own feed), PL superseded, IT expired; ids keep the English block's number (unchanged since English-first)
        at, fr = by['meteoalarm:a-at'], by['meteoalarm:a-fr']
        self.assertEqual((at['severity'], at['level'], at['kind'], at['event']), ('Extreme', 'red', 'thunder', 'Severe thunderstorm'))
        self.assertEqual((at['onset'], at['ends'], at['issued']), ('2026-12-29T06:00:00Z', '2026-12-30T06:00:00Z', '2026-12-29T06:00:00Z'))
        self.assertEqual(at['issuer'], 'MeteoAlarm / EUMETNET members · GeoSphere Austria')
        self.assertTrue(at['verbatim'] and 'EUMETNET members' in at['credit'] and 'CC BY 4.0' in at['credit'])
        self.assertEqual((at['source'], at['shape'], at['country']), ('MeteoAlarm', 'official', 'AT'))
        # French + English blocks of one warning: one alert, the country's own (French) text, orange = Severe, wind
        self.assertEqual((fr['severity'], fr['level'], fr['kind'], fr['lang']), ('Severe', 'orange', 'wind', 'fr'))

    def test_bbox_is_never_drawn_the_exact_outline_is(self):
        out, _ = self.run_reader(MeteoAlarmFetch())
        fr = next(a for a in out if a['id'] == 'meteoalarm:a-fr')
        xs = [pt[0] for poly in fr['polygons'] for ring in poly for pt in ring]
        self.assertTrue(xs and min(xs) >= 2.2 and max(xs) <= 2.5, xs)   # the linked outline (2.2-2.5), not the 2-4 degree bbox

    def test_only_the_chosen_language_blocks_outline_is_fetched(self):
        fetch = MeteoAlarmFetch()
        self.run_reader(fetch)
        urls = [u for u, _ in fetch.calls]
        self.assertIn('https://storage.meteoalarm.org/api/features/g-fr-fr.geojson', urls)   # French block (the country's own language)
        self.assertNotIn('https://storage.meteoalarm.org/api/features/g-fr.geojson', urls)

    def test_translations_merge_but_two_regions_stay_two_alerts_with_line_breaks_kept(self):
        out, _ = self.run_reader(MeteoAlarmFetch())
        es = sorted((a for a in out if a['id'].startswith('meteoalarm:a-es')), key=lambda a: a['id'])
        self.assertEqual([(a['area'], a['event'], a['severity'], a['kind']) for a in es], [('Madrid', 'Lluvias', 'Moderate', 'flood'), ('Valencia', 'Lluvias', 'Moderate', 'flood')])
        self.assertEqual([round(a['polygons'][0][0][0][0]) for a in es], [-4, -1])
        self.assertEqual(es[0]['summary'], 'Line one.\nLine two.')   # headline equals the event, so only the description; its line break is kept

    def test_html_or_cut_bodies_raise_and_are_never_cached_cap_prefix_accepted(self):
        for body in ('<html><body>Service unavailable</body></html>', '<alert xmlns="x"><identifier>a</identifier>'):
            with self.assertRaises(ValueError):
                ma.parse_cap(body)
        caps = {u: '<html>maintenance</html>' for u in MA['caps']}
        with self.assertRaises(ValueError):
            self.run_reader(MeteoAlarmFetch(caps=caps))   # every CAP answer is HTML: a failure, not an all-clear
        _, cache = self.run_reader(MeteoAlarmFetch(caps=dict(MA['caps'], **{'https://storage.meteoalarm.org/api/warnings/a-fr.xml': '<html/>'})))
        self.assertNotIn('ma:cap:https://storage.meteoalarm.org/api/warnings/a-fr.xml', cache.docs)
        prefixed = MA['caps']['https://storage.meteoalarm.org/api/warnings/a-at.xml'].replace('<alert xmlns=', '<cap:alert xmlns:cap=').replace('</alert>', '</cap:alert>')
        self.assertEqual(ma.parse_cap(prefixed)['infos'][0]['level'], '4')
        green = prefixed.replace('4; red; Extreme', '1; green; Minor')
        self.assertEqual(ma.to_alerts('g', ma.parse_cap(green), [], MA_NOW, lambda f: []), [])   # green is not a warning

    def test_answer_without_total_pages_raises(self):
        page = json.loads(json.dumps(MA['pages']['red'][0]))
        del page['metadata']
        with self.assertRaises(ValueError):
            self.run_reader(MeteoAlarmFetch(red=[page]))

    def test_real_fetch_sends_the_token_as_an_unredirected_header_only(self):
        seen = {}
        class Answer:
            headers = {'content-type': 'application/json'}
            chunks = [b'{}', b'']
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read1(self, n): return self.chunks.pop(0)
        def urlopen(req, timeout=None):
            seen['req'] = req
            return Answer()
        with unittest.mock.patch.object(svc.urllib.request, 'urlopen', urlopen):
            self.assertEqual(svc._get_json(ma.API, 5, 'application/json', auth='Bearer x'), {})
        req = seen['req']
        self.assertEqual(req.unredirected_hdrs.get('Authorization'), 'Bearer x')
        self.assertNotIn('Authorization', req.headers)
        self.assertEqual(req.full_url, ma.API)   # nothing secret in the URL

    def test_pagination_stops_at_total_pages_and_a_cut_index_raises(self):
        fetch = MeteoAlarmFetch()
        self.run_reader(fetch)
        index = [u for u, _ in fetch.calls if u.startswith(ma.API)]
        self.assertEqual(len(index), 4)   # red pages 1-2, orange 1, yellow 1
        big = json.loads(json.dumps(MA['pages']['red'][0]))
        big['metadata']['total_pages'] = ma.MAX_INDEX_PAGES + 5
        with self.assertRaises(ValueError):
            self.run_reader(MeteoAlarmFetch(red=[big] * (ma.MAX_INDEX_PAGES + 5)))

    def test_index_query_encodes_spaces_as_percent20_and_keeps_interval_slashes(self):
        # First live test run 2026-12-29: MeteoAlarm answered HTTP 400. urlencode wrote '4;+red;+Extreme' and '%2F' in the intervals.
        fetch = MeteoAlarmFetch()
        self.run_reader(fetch)
        index = [u for u, _ in fetch.calls if u.startswith(ma.API)]
        self.assertTrue(index)
        for url in index:
            query = url.split('?', 1)[1]
            self.assertNotIn('+', query, url)
            self.assertNotIn('%2F', query, url)
            self.assertIn('awareness_level=4%3B%20red%3B%20Extreme', url) if 'red' in url else None
            self.assertRegex(query, r'datetime=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ/\d{4}')
            # Live test run 2026-12-29: 'invalid active: invalid to date' for an open end ('now/'); the end must be explicit.
            self.assertRegex(query, r'active=2026-\d\d-\d\dT\d\d:\d\d:\d\dZ/\d{4}-\d\d-\d\dT')

    def test_refused_request_error_carries_the_server_reason_without_the_token(self):
        # Live test run 2026-12-29: 'HTTP Error 400: Bad Request' only; the reply body says which parameter is wrong.
        def refused(url, timeout=40, accept='', auth=None):
            raise urllib.error.HTTPError(url, 400, 'Bad Request', {}, io.BytesIO(('{"detail": "active: bad interval; got ' + auth + '"}').encode()))
        with self.assertRaises(RuntimeError) as caught:
            self.run_reader(refused)
        self.assertIn('active: bad interval', str(caught.exception))
        self.assertNotIn(MA_TOKEN, str(caught.exception))

    def test_refused_request_reason_is_unzipped_when_the_server_gzips_it(self):
        # Live test run 2026-12-29: the 400 body came back gzip-compressed and the log showed raw bytes.
        import gzip
        def refused(url, timeout=40, accept='', auth=None):
            raise urllib.error.HTTPError(url, 400, 'Bad Request', {'Content-Encoding': 'gzip'}, io.BytesIO(gzip.compress(b'{"errors": [{"detail": "Invalid active"}]}')))
        with self.assertRaises(RuntimeError) as caught:
            self.run_reader(refused)
        self.assertIn('Invalid active', str(caught.exception))

    def test_token_only_to_the_api_host_and_never_in_an_error(self):
        fetch = MeteoAlarmFetch()
        self.run_reader(fetch)
        for url, auth in fetch.calls:
            self.assertEqual(auth, 'Bearer ' + MA_TOKEN if url.startswith(ma.API) else None, url)
            self.assertNotIn(MA_TOKEN, url)
        def leaky(url, timeout=40, accept='', auth=None):
            raise ValueError('Invalid header value %r' % auth)
        with self.assertRaises(RuntimeError) as caught:
            self.run_reader(leaky)
        self.assertNotIn(MA_TOKEN, str(caught.exception))

    def test_missing_token_skips_without_any_request(self):
        calls = []
        buf = io.StringIO()
        with unittest.mock.patch.dict('os.environ', {'METEOALARM_TOKEN': '  '}), contextlib.redirect_stdout(buf):
            self.assertIsNone(ma.meteoalarm_alerts(lambda *a, **k: calls.append(a), capf.CapDocCache(tempfile.mkdtemp()), svc.polygons_of, MA_NOW))
        self.assertEqual(calls, [])
        self.assertEqual(buf.getvalue(), 'MeteoAlarm: no token, skipped\n')

    def test_expired_alert_is_dropped(self):
        fetch = MeteoAlarmFetch()
        out, _ = self.run_reader(fetch)
        self.assertIn('https://storage.meteoalarm.org/api/warnings/a-it-old.xml', [u for u, _ in fetch.calls])   # read, then dropped as expired
        self.assertNotIn('meteoalarm:a-it-old', [a['id'] for a in out])
        for a in out:
            self.assertGreater(a['ends'], '2026-12-29T12:00:00Z')

    def test_empty_answer_is_a_real_all_clear_but_unreadable_details_are_a_failure(self):
        empty = MA['pages']['other']
        out, _ = self.run_reader(MeteoAlarmFetch(red=[empty]))
        self.assertEqual(out, [])
        with self.assertRaises(ValueError):
            self.run_reader(MeteoAlarmFetch(caps={}))   # features exist but no CAP file could be read
        with self.assertRaises(RuntimeError):
            self.run_reader(MeteoAlarmFetch(fail=(ma.API,)))   # index down (retried once) = failure

    def test_cap_files_and_outlines_are_read_once_then_cached(self):
        out1, cache = self.run_reader(MeteoAlarmFetch())
        fetch = MeteoAlarmFetch()
        out2, _ = self.run_reader(fetch, cache)
        self.assertEqual(out1, out2)
        self.assertEqual([u for u, _ in fetch.calls if not u.startswith(ma.API)], [])

    def test_attribution_survives_the_compact_file(self):
        out, _ = self.run_reader(MeteoAlarmFetch())
        item = next(a for a in build.compact({'alerts': out, 'sources': {}})['alerts'] if a['id'] == 'meteoalarm:a-at')
        self.assertTrue(item['issuer'].startswith('MeteoAlarm / EUMETNET members'))
        self.assertEqual((item['credit'], item['licence'], item['issued']), (ma.CREDIT, ma.LICENCE, '2026-12-29T06:00:00Z'))

    def test_flag_off_by_default_no_request_and_no_source_entry(self):
        # The Atom reader needs no token; the switch METEOALARM_ENABLED alone decides.
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(ma, 'atom_alerts') as reader:
            os_env = __import__('os').environ
            os_env.pop('METEOALARM_ENABLED', None)
            _, sources = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())._collect()
            reader.assert_not_called()
            self.assertNotIn('MeteoAlarm', sources)
            os_env['METEOALARM_ENABLED'] = '1'
            try:
                reader.return_value = [{'shape': 'official', 'source': 'MeteoAlarm'}]
                alerts, sources = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())._collect()
                self.assertEqual(sources['MeteoAlarm'], {'ok': True, 'count': 1, 'ownShape': 1})
                reader.return_value = []   # a real all-clear is ok with count 0
                _, sources = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())._collect()
                self.assertEqual(sources['MeteoAlarm']['count'], 0)
                reader.side_effect = RuntimeError('down')
                _, sources = svc.AlertsService(pathlib.Path(tmp), fetch=fake_fetch())._collect()
                self.assertFalse(sources['MeteoAlarm']['ok'])
            finally:
                os_env.pop('METEOALARM_ENABLED', None)

MA_ATOM_FR = (FIX / 'meteoalarm_atom_france.xml').read_text(encoding='utf-8')   # REAL France feed, 2026-12-29 (CC BY 4.0, MeteoAlarm)
MA_CAP_FR = (FIX / 'meteoalarm_cap_france.xml').read_text(encoding='utf-8')     # REAL CAP file from that feed (NUTS3 FR302, Pas-de-Calais)
MA_ATOM_EMPTY = '<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>empty</title></feed>'


class AtomFetch:
    """France answers its real feed; every CAP link answers the one real CAP file; other countries are empty. Records every URL."""
    def __init__(self, fail=()):
        self.calls, self.fail = [], fail

    def __call__(self, url, timeout=40, accept='', auth=None):
        self.calls.append((url, auth))
        if '*/*' not in accept:   # live 2026-12-29: feeds.meteoalarm.org answers 406 unless the Accept header allows */*
            raise urllib.error.HTTPError(url, 406, 'Not Acceptable', {}, None)
        if any(f in url for f in self.fail):
            raise urllib.error.URLError('down')
        if url.startswith(ma.ATOM):
            return MA_ATOM_FR if url.endswith('-france') else MA_ATOM_EMPTY
        if url.startswith('https://feeds.meteoalarm.org/api/v1/warnings/'):
            return MA_CAP_FR
        raise urllib.error.HTTPError(url, 404, 'not found', {}, None)


class MeteoAlarmAtom(unittest.TestCase):
    NOW = _dt(2026, 12, 29, 18, 0, tzinfo=_tz.utc)

    def run_atom(self, fetch, cache=None, now=None):
        cache = cache or capf.CapDocCache(tempfile.mkdtemp())
        return ma.atom_alerts(fetch, cache, now or self.NOW), cache

    def test_real_france_warning_gets_its_area_outline_from_the_bundled_file(self):
        alerts, _ = self.run_atom(AtomFetch())
        self.assertTrue(alerts)
        a = alerts[0]
        self.assertEqual(a['shape'], 'official')
        self.assertTrue(a['polygons'])
        self.assertEqual(a['country'], 'FR')
        self.assertEqual(a['licence'], ma.LICENCE)
        lon, lat = a['polygons'][0][0][0]
        self.assertTrue(1.5 < lon < 3.0 and 50.0 < lat < 51.2, (lon, lat))   # Pas-de-Calais

    def test_no_token_and_countries_with_their_own_feed_are_never_read(self):
        fetch = AtomFetch()
        self.run_atom(fetch)
        self.assertTrue(all(auth is None for _, auth in fetch.calls))
        for slug in ('germany', 'ireland', 'norway', 'sweden'):
            self.assertFalse(any(u.endswith('-' + slug) for u, _ in fetch.calls), slug)

    def test_cap_files_are_read_once_then_cached(self):
        first = AtomFetch()
        _, cache = self.run_atom(first)
        again = AtomFetch()
        self.run_atom(again, cache)
        self.assertFalse([u for u, _ in again.calls if '/api/v1/warnings/' in u])

    def test_a_failed_country_feed_uses_its_last_good_list_briefly_then_fails(self):
        _, cache = self.run_atom(AtomFetch())
        kept, _ = self.run_atom(AtomFetch(fail=('-france',)), cache, self.NOW + _td(minutes=10))
        self.assertTrue(kept)
        with self.assertRaises(RuntimeError):
            self.run_atom(AtomFetch(fail=('-france',)), cache, self.NOW + _td(minutes=ma.FEED_STALE_MINUTES + 1))
        with self.assertRaises(RuntimeError):
            self.run_atom(AtomFetch(fail=('-france',)))   # nothing saved: a missing country is never "no warnings"

    def test_expired_warning_is_dropped(self):
        alerts, _ = self.run_atom(AtomFetch(), now=_dt(2026, 12, 31, 1, 0, tzinfo=_tz.utc))
        self.assertEqual(alerts, [])

    def test_real_france_warning_shows_in_french_first_and_carries_its_language(self):
        a = self.run_atom(AtomFetch())[0][0]
        self.assertEqual((a['event'], a['lang']), ('Vigilance jaune inondations', 'fr'))   # the CAP file has fr-FR and en-GB blocks
        item = build.compact({'alerts': [a]})['alerts'][0]
        self.assertEqual((item['event'], item['lang']), ('Vigilance jaune inondations', 'fr'))

    def test_bundled_areas_file_is_complete_and_licensed(self):
        areas = ma.areas()
        self.assertGreater(len(areas['areas']), 1900)
        self.assertEqual(areas['aliases']['NUTS3:FR302'], 'FR069')
        self.assertIn('CC BY 4.0', areas['licence'])

if __name__ == '__main__':
    unittest.main(verbosity=1)
