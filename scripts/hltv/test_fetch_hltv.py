"""Regression checks for irreversible append-only publishing and retry safety."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fetch_hltv as fetch


def result_html(*ids):
    return ('<div class="big-results"><div class="results-sublist"><div class="standard-headline">'
            'Results for December 4th 2026</div>' + ''.join(
                f'<div class="result-con"><a href="/matches/{i}/a-vs-b">'
                '<div class="team team-won">A &amp; B</div>'
                '<div class="team ">C</div>'
                '<td class="result-score"><span>2</span> - <span>0</span></td>'
                '<span class="event-name">Cup</span></a></div>' for i in ids) + '</div></div>')


DETAIL = ('<div class="team1-gradient"></div><div class="team2-gradient"></div>'
          '<div class="timeAndEvent"><div class="time" data-unix="1796374800000">10:00</div>'
          '<div class="date">4th of December 2026</div><div class="event">Cup</div></div>')
DEMO = 'https://www.hltv.org/download/demo/114417'
MATCH_TIME = '2026-12-04T09:00:00+00:00'


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = patch.multiple(fetch, HERE=str(self.root), DB=str(self.root / 'hltv.db'),
                                    SNAPSHOT=str(self.root / 'matches.json'))
        self.paths.start()
        self.conn = fetch.db()
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.sleep = patch.object(fetch.time, 'sleep')
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.quiet.__exit__(None, None, None)
        self.conn.close()
        self.paths.stop()
        self.tmp.cleanup()

    def store(self, i, **extra):
        fetch.upsert_match(self.conn, {'match_id': i, 'url': f'https://www.hltv.org/matches/{i}/a-vs-b',
                                      'team1': 'old', 'match_date': '2026-12-04', 'source': fetch.SOURCE, **extra})

    def api(self, remote, missing_demo=None):
        missing_demo = missing_demo if missing_demo is not None else set()
        def respond(path, body):
            if path == '/exists':
                return {'existing': [i for i in body['match_ids'] if i in remote],
                        'missing': [i for i in body['match_ids'] if i not in remote],
                        **({'missing_demo': [i for i in body['match_ids'] if i in remote and i in missing_demo]} if body.get('include_demo_status') else {})}
            if path == '/demo-links':
                ids = {m['match_id'] for m in body['matches']}
                filled = len(ids & missing_demo)
                missing_demo.difference_update(ids)
                return {'ok': True, 'filled': filled, 'skipped': len(body['matches']) - filled,
                        'complete': sorted(ids & remote), 'total': len(remote)}
            inserted = sum(m['match_id'] not in remote for m in body)
            remote.update(m['match_id'] for m in body)
            return {'ok': True, 'inserted': inserted, 'skipped': len(body) - inserted, 'total': len(remote)}
        return respond

    def run_collect(self, ids, remote, detail=(DEMO, MATCH_TIME, 'ok'), missing_demo=None, **kwargs):
        with patch.object(fetch, 'fetch_results_page', return_value=(result_html(*ids), 'fixture')), \
                patch.object(fetch, 'api_post', side_effect=self.api(remote, missing_demo)) as api, \
                patch.object(fetch, 'fetch_detail', return_value=detail) as details:
            code = fetch.collect(self.conn, **kwargs)
        return code, api, details

    def test_existing_cloud_records_skip_details_and_upload_without_changing_local_payload(self):
        self.store(1, match_time=None)
        before = dict(self.conn.execute('SELECT * FROM matches').fetchone())
        code, api, details = self.run_collect([1], {1})
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])
        self.assertEqual(dict(self.conn.execute('SELECT * FROM matches').fetchone()), before)

    def test_only_new_matches_are_appended_and_second_run_performs_no_details_or_write(self):
        remote = {1}
        code, api, details = self.run_collect([1, 2], remote)
        self.assertEqual(code, 0)
        self.assertEqual(details.call_count, 1)
        uploaded = api.call_args_list[-1].args[1]
        self.assertEqual([m['match_id'] for m in uploaded], [2])
        self.assertNotIn('no_demo', uploaded[0])
        self.assertEqual(uploaded[0]['match_time'], MATCH_TIME)
        self.assertEqual(remote, {1, 2})
        code, api, details = self.run_collect([1, 2], remote)
        details.assert_not_called()
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])

    def test_failed_details_are_never_uploaded_and_retry_after_leaving_results(self):
        code, api, _ = self.run_collect([1, 2], {1}, detail=(None, None, 'fetch_failed (403)'))
        self.assertEqual(code, 1)
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])
        code, api, details = self.run_collect([1], {1})
        self.assertEqual(code, 0)
        self.assertEqual(details.call_args.args[1]['match_id'], 2)
        self.assertEqual(api.call_args_list[-1].args[1][0]['match_id'], 2)

    def test_failed_upload_reuses_durable_details_on_retry(self):
        real_api = self.api({1})
        def fail_upload(path, body):
            if not path:
                raise RuntimeError('network down')
            return real_api(path, body)
        with patch.object(fetch, 'fetch_results_page', return_value=(result_html(1, 2), 'fixture')), \
                patch.object(fetch, 'api_post', side_effect=fail_upload), \
                patch.object(fetch, 'fetch_detail', return_value=(DEMO, MATCH_TIME, 'ok')):
            with self.assertRaisesRegex(RuntimeError, 'network down'):
                fetch.collect(self.conn)
        code, api, details = self.run_collect([1], {1})
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertEqual(api.call_args_list[-1].args[1][0]['match_id'], 2)

    def test_ambiguous_upload_is_resolved_by_remote_existence(self):
        self.run_collect([2], set(), no_push=True)
        code, api, details = self.run_collect([1], {1, 2})
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertTrue(all(c.args[0] == '/exists' for c in api.call_args_list))

    def test_valid_page_without_demo_is_publishable_with_null_demo(self):
        code, api, _ = self.run_collect([2], set(), detail=(None, MATCH_TIME, 'no_demo'))
        self.assertEqual(code, 0)
        self.assertIsNone(api.call_args_list[-1].args[1][0]['demo_link'])

    def test_archived_details_are_used_only_for_missing_matches(self):
        self.store(2)
        fetch.save_page(self.conn, 'url', 'detail', 2, DETAIL + '<a data-demo-link="/download/demo/114417">Demo</a>')
        code, api, details = self.run_collect([1], {1})
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertEqual(api.call_args_list[-1].args[1][0]['demo_link'], DEMO)

    def test_api_failure_aborts_before_any_detail_or_append(self):
        with patch.object(fetch, 'fetch_results_page', return_value=(result_html(1), 'fixture')), \
                patch.object(fetch, 'api_post', side_effect=RuntimeError('lookup failed')), \
                patch.object(fetch, 'fetch_detail') as details:
            with self.assertRaisesRegex(RuntimeError, 'lookup failed'):
                fetch.collect(self.conn)
            details.assert_not_called()

    def test_invalid_append_ack_does_not_mark_record_synced(self):
        self.store(2)
        with patch.object(fetch, 'api_post', return_value={'ok': True, 'inserted': 0, 'skipped': 0}):
            with self.assertRaisesRegex(RuntimeError, 'acknowledgement'):
                fetch.push_matches(self.conn, [{'match_id': 2}])
        self.assertIsNone(self.conn.execute('SELECT synced_at FROM sync_state WHERE match_id=2').fetchone())

    def test_lookup_batches_all_ids_instead_of_limiting_to_twenty(self):
        with patch.object(fetch, 'api_post', side_effect=self.api(set(range(1, 206)))) as api:
            found = fetch.existing_ids(list(range(1, 206)) + [1])
        self.assertEqual(found, set(range(1, 206)))
        self.assertEqual([len(c.args[1]['match_ids']) for c in api.call_args_list], [100, 100, 5])

    def test_partial_or_overlapping_existence_response_is_rejected(self):
        for response in ({'existing': [1], 'missing': []}, {'existing': [1], 'missing': [1, 2]},
                         {'existing': [True], 'missing': [2]}):
            with self.subTest(response=response), patch.object(fetch, 'api_post', return_value=response):
                with self.assertRaisesRegex(RuntimeError, 'exists response'):
                    fetch.existing_ids([1, 2])

    def test_challenge_and_unrecognized_results_never_trigger_details_or_append(self):
        for html in ('<title>Just a moment...</title>', '<h1>Service unavailable</h1>'):
            with self.subTest(html=html), \
                    patch.object(fetch, 'fetch_results_page', return_value=(html, 'fixture')), \
                    patch.object(fetch, 'api_post') as api, patch.object(fetch, 'fetch_detail') as details:
                with self.assertRaises(RuntimeError):
                    fetch.collect(self.conn)
                api.assert_not_called()
                details.assert_not_called()

    def test_detail_without_actual_match_time_is_not_published(self):
        self.store(2, match_time='2026-12-04')
        code, api, _ = self.run_collect([2], set(), detail=(None, None, 'no_demo'))
        self.assertEqual(code, 1)
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])

    def test_pending_general_results_are_excluded_even_if_old_database_is_reused(self):
        self.conn.execute("INSERT INTO matches (match_id,url,source) VALUES (999,'https://www.hltv.org/matches/999/old',NULL)")
        self.conn.commit()
        code, api, details = self.run_collect([1], {1})
        self.assertEqual(code, 0)
        self.assertEqual(api.call_args.args[1]['match_ids'], [1])
        details.assert_not_called()
        self.assertEqual(fetch.all_matches(self.conn), [])

    def test_match_date_is_taken_from_detail_time_instead_of_list_headline(self):
        _, api, _ = self.run_collect([2], set(), detail=(DEMO, '2026-12-03T23:00:00+00:00', 'ok'))
        self.assertEqual(api.call_args_list[-1].args[1][0]['match_date'], '2026-12-03')
        self.assertEqual(api.call_args_list[-1].args[1][0]['source'], fetch.SOURCE)

    def missing_demo_row(self, i=2):
        self.store(i, demo_link=None, match_time=MATCH_TIME, no_demo=True)
        self.conn.execute('INSERT INTO sync_state (match_id,detail_ready,synced_at) VALUES (?,1,?)', (i, 'already-synced'))
        self.conn.commit()

    def test_synced_missing_demo_is_refetched_after_leaving_featured_and_stops_after_fill(self):
        self.missing_demo_row()
        original = dict(self.conn.execute('SELECT * FROM matches WHERE match_id=2').fetchone())
        fetch.save_page(self.conn, 'url', 'detail', 2, DETAIL)  # stale page without demo
        pending = {2}
        code, api, details = self.run_collect([1], {1, 2}, missing_demo=pending,
                                              detail=(DEMO, '2026-12-05T00:00:00+00:00', 'ok'))
        self.assertEqual(code, 0)
        self.assertEqual(details.call_count, 1)
        self.assertEqual(details.call_args.args[1]['match_id'], 2)
        self.assertEqual(api.call_args_list[-1].args, ('/demo-links', {'matches': [{'match_id': 2, 'demo_link': DEMO}]}))
        current = dict(self.conn.execute('SELECT * FROM matches WHERE match_id=2').fetchone())
        self.assertEqual({k: v for k, v in current.items() if k not in ('demo_link', 'no_demo', 'updated_at')},
                         {k: v for k, v in original.items() if k not in ('demo_link', 'no_demo', 'updated_at')})
        self.assertEqual(pending, set())
        code, api, details = self.run_collect([1], {1, 2}, missing_demo=pending)
        details.assert_not_called()
        self.assertTrue(all(c.args[0] == '/exists' for c in api.call_args_list))
        self.assertEqual(self.conn.execute('SELECT demo_synced FROM sync_state WHERE match_id=2').fetchone()[0], 1)

    def test_synced_match_without_demo_keeps_retrying_instead_of_reusing_no_demo_archive(self):
        self.missing_demo_row()
        fetch.save_page(self.conn, 'url', 'detail', 2, DETAIL)
        for _ in range(2):
            code, api, details = self.run_collect([1], {1, 2}, missing_demo={2}, detail=(None, MATCH_TIME, 'no_demo'))
            self.assertEqual(code, 0)
            self.assertEqual(details.call_count, 1)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])
            state = self.conn.execute('SELECT * FROM sync_state WHERE match_id=2').fetchone()
            self.assertEqual(state['demo_synced'], 0)
            self.assertIsNotNone(state['synced_at'])

    def test_failed_demo_patch_retries_cached_link_without_refetching(self):
        self.missing_demo_row()
        remote, pending = {1, 2}, {2}
        real_api = self.api(remote, pending)
        def fail_patch(path, body):
            if path == '/demo-links':
                raise RuntimeError('patch upload failed')
            return real_api(path, body)
        with patch.object(fetch, 'fetch_results_page', return_value=(result_html(1), 'fixture')), \
                patch.object(fetch, 'api_post', side_effect=fail_patch), \
                patch.object(fetch, 'fetch_detail', return_value=(DEMO, MATCH_TIME, 'ok')):
            with self.assertRaisesRegex(RuntimeError, 'patch upload failed'):
                fetch.collect(self.conn)
        code, api, details = self.run_collect([1], remote, missing_demo=pending)
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertEqual(api.call_args_list[-1].args[0], '/demo-links')

    def test_lost_demo_patch_response_is_resolved_by_cloud_status_without_a_second_write(self):
        self.missing_demo_row()
        remote, pending = {1, 2}, {2}
        real_api = self.api(remote, pending)
        def lose_response(path, body):
            result = real_api(path, body)
            if path == '/demo-links':
                raise RuntimeError('response lost')
            return result
        with patch.object(fetch, 'fetch_results_page', return_value=(result_html(1), 'fixture')), \
                patch.object(fetch, 'api_post', side_effect=lose_response), \
                patch.object(fetch, 'fetch_detail', return_value=(DEMO, MATCH_TIME, 'ok')):
            with self.assertRaisesRegex(RuntimeError, 'response lost'):
                fetch.collect(self.conn)
        code, api, details = self.run_collect([1], remote, missing_demo=pending)
        self.assertEqual(code, 0)
        details.assert_not_called()
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])

    def test_no_push_collects_demo_locally_and_leaves_it_queued_for_a_later_patch(self):
        self.missing_demo_row()
        pending = {2}
        code, api, _ = self.run_collect([1], {1, 2}, missing_demo=pending, no_push=True)
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])
        self.assertEqual(pending, {2})
        self.assertEqual(self.conn.execute('SELECT demo_synced FROM sync_state WHERE match_id=2').fetchone()[0], 0)
        _, api, details = self.run_collect([1], {1, 2}, missing_demo=pending)
        details.assert_not_called()
        self.assertEqual(api.call_args_list[-1].args[0], '/demo-links')

    def test_failed_detail_for_synced_match_stays_in_demo_queue(self):
        self.missing_demo_row()
        code, api, _ = self.run_collect([1], {1, 2}, missing_demo={2}, detail=(None, None, 'fetch_failed (403)'))
        self.assertEqual(code, 1)
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/exists'])
        self.assertEqual(self.conn.execute('SELECT demo_synced FROM sync_state WHERE match_id=2').fetchone()[0], 0)

    def test_missing_demo_status_must_be_valid_before_any_state_is_confirmed(self):
        for response in ({'existing': [1], 'missing': []},
                         {'existing': [1], 'missing': [], 'missing_demo': [2]},
                         {'existing': [1], 'missing': [], 'missing_demo': [True]}):
            with self.subTest(response=response), patch.object(fetch, 'api_post', return_value=response):
                with self.assertRaisesRegex(RuntimeError, 'missing_demo response'):
                    fetch.sync_status([1])

    def test_unsynced_cached_no_demo_is_refreshed_before_publishing(self):
        self.store(2, demo_link=None, match_time=MATCH_TIME, no_demo=True)
        self.conn.execute('INSERT INTO sync_state (match_id,detail_ready) VALUES (2,1)')
        self.conn.commit()
        fetch.save_page(self.conn, 'url', 'detail', 2, DETAIL)
        code, api, details = self.run_collect([2], set())
        self.assertEqual(code, 0)
        self.assertEqual(details.call_count, 1)
        self.assertEqual(api.call_args_list[-1].args[1][0]['demo_link'], DEMO)


class ParsingTests(unittest.TestCase):
    def test_time_comes_from_match_header_not_unrelated_timestamps(self):
        html = '<span data-unix="1600000000000">Other match</span>' + DETAIL
        self.assertEqual(fetch.extract_match_time(html), MATCH_TIME)

    def test_wall_clock_without_timezone_is_not_reported_as_utc(self):
        self.assertIsNone(fetch.extract_match_time('<div class="timeAndEvent"><div class="date">December 4th 2026 10:00</div></div>'))

    def test_invalid_detail_is_not_treated_as_a_match_without_demo(self):
        self.assertEqual(fetch.extract_detail('<h1>503 Service unavailable</h1>')[2], 'invalid_detail')
        self.assertEqual(fetch.extract_detail('<title>Just a moment...</title>')[2], 'challenge')
        self.assertEqual(fetch.extract_detail(DETAIL)[2], 'no_demo')

    def test_wrong_match_and_unexpected_demo_url_are_rejected(self):
        wrong = '<link rel="canonical" href="https://www.hltv.org/matches/123/a-vs-b">' + DETAIL
        self.assertEqual(fetch.extract_detail(wrong, 456)[2], 'invalid_detail')
        self.assertEqual(fetch.extract_detail(DETAIL + '<a data-demo-link="https://example.com/file">')[2], 'invalid_detail')

    def test_dates_and_entity_decoding(self):
        self.assertEqual(fetch.headline_date('4th of December 2026'), '2026-12-04')
        self.assertIsNone(fetch.headline_date('February 31st 2026'))
        self.assertEqual(fetch.parse(result_html(1))[0]['team1'], 'A & B')

    def test_only_featured_section_is_parsed_including_event_tabs(self):
        ordinary = result_html(999).replace('class="big-results"', 'class="results-holder allres"')
        html = ordinary + result_html(1) + result_html(2) + ordinary
        self.assertEqual([m['match_id'] for m in fetch.parse(html)], [1, 2])

    def test_empty_featured_section_does_not_fall_back_to_ordinary_results(self):
        ordinary = result_html(999).replace('class="big-results"', 'class="results-holder allres"')
        self.assertEqual(fetch.parse('<div class="big-results"></div>' + ordinary), [])
        with self.assertRaisesRegex(RuntimeError, 'Featured results section'):
            fetch.parse(ordinary)

    def test_detail_time_is_required_even_with_a_demo_link(self):
        no_time = DETAIL.replace(' data-unix="1796374800000"', '')
        self.assertEqual(fetch.extract_detail(no_time + '<a data-demo-link="/download/demo/114417">Demo</a>')[2], 'missing_match_time')


if __name__ == '__main__':
    unittest.main()
