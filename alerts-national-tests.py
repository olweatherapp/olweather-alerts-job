"""Tests for the national feeds (Canada, Sweden, Hong Kong), the carry-forward rule, the snapshot's source status, and the KV write rule.

Run:  python alerts-national-tests.py     (no network: every feed is a fixture saved on 2026-11-29 or a synthetic case, labelled as such)
The workflow runs this before it builds, so a broken change can never write a file.
"""
import importlib.util, json, pathlib, sys, tempfile, time, unittest, urllib.error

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


def fake_fetch(overrides=None):
    """A fetch that answers every feed from fixtures. overrides: {url_prefix: value or Exception}."""
    overrides = overrides or {}

    def fetch(url, timeout=40, *a, **k):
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

    def test_all_three_new_sources_are_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            alerts, sources = self.service(fake_fetch(), tmp)._collect()
            for name in ('ECCC', 'SMHI', 'HKO'):
                self.assertTrue(sources[name]['ok'], name)
            self.assertEqual({a['source'] for a in alerts}, {'ECCC', 'SMHI', 'HKO'})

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
        self.assertEqual(kvw.should_write(self.doc(count=4), last, 1000 + 60), (True, 'changed'))
        self.assertEqual(kvw.should_write(text, last, 1000 + 20 * 60), (True, 'heartbeat'))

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


if __name__ == '__main__':
    unittest.main(verbosity=1)
