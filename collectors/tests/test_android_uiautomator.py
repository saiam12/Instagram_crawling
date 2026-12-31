from src.reels import android_metric_worker as _remediation_android_metric_worker
import importlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.reels import android_reel_metrics as android


class PersistentAndroidTests(unittest.TestCase):
    def backend(self):
        self.assertIsNotNone(importlib.util.find_spec('src.reels.android_uiautomator'), 'Persistent backend is missing')
        return importlib.import_module('src.reels.android_uiautomator')

    def test_default_enricher_uses_persistent_driver(self):
        enricher = android.AndroidReelMetricsEnricher(adb_path=Path('adb.exe'), device_id='chosen-device')
        self.assertEqual(type(enricher.driver).__name__, 'PersistentAndroidUiDriver')

    def test_session_preserves_login_and_sets_verified_idle_timeout(self):
        m = self.backend()
        lease = Mock()
        lease.acquire.return_value = True
        def reply(url, method, path, payload=None, **kwargs):
            return {'sessionId':'test-session'} if path == '/session' else {}
        with patch.object(m, 'ensure_server'), patch.object(m, '_process_lock', return_value=lease), patch.object(m, 'http_request', side_effect=reply) as request:
            client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
            client.start()
            client.start()
            create = next(c for c in request.call_args_list if c.args[2] == '/session')
            caps = create.args[3]['capabilities']['alwaysMatch']
            self.assertTrue(caps['appium:noReset'])
            self.assertFalse(caps['appium:fullReset'])
            self.assertFalse(caps['appium:autoLaunch'])
            self.assertEqual(caps['appium:udid'], 'chosen-device')
            settings = next(c for c in request.call_args_list if c.args[2].endswith('/appium/settings'))
            self.assertEqual(settings.args[3]['settings']['waitForIdleTimeout'], 0)
            self.assertEqual(sum(c.args[2] == '/session' for c in request.call_args_list), 1)
            client.close()
            lease.release.assert_called_once()

    def test_busy_device_does_not_create_competing_session(self):
        m = self.backend()
        lease = Mock()
        lease.acquire.return_value = False
        with patch.object(m, '_process_lock', return_value=lease), patch.object(m, 'http_request') as request:
            client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
            with self.assertRaisesRegex(android.AndroidMetricsError, 'device busy'):
                client.start()
            request.assert_not_called()

    def test_source_failure_discards_session_for_reconnect(self):
        m = self.backend()
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        client.session_id = 'expired'
        client._lease = Mock()
        lease = client._lease
        with patch.object(m, 'http_request', side_effect=android.AndroidMetricsError('invalid session id')):
            with self.assertRaises(android.AndroidMetricsError):
                client.source(timeout_seconds=1)
        self.assertFalse(client.session_id)
        self.assertIs(client._lease, lease)
        lease.release.assert_not_called()

    def test_source_timeout_does_not_shorten_session_start_budget(self):
        m = self.backend()
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        def started(**kwargs):
            client.session_id = 'ready'
        with patch.object(client, 'start', side_effect=started) as start, patch.object(m, 'http_request', return_value='<hierarchy />'):
            client.source(timeout_seconds=.5)
        start.assert_called_once_with()

    def test_timed_out_start_closes_only_its_late_created_session(self):
        m = self.backend()
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        lease = Mock()
        lease.acquire.return_value = True
        transport_error = android.AndroidMetricsError('connection lost')
        transport_error.__cause__ = TimeoutError('socket timed out')
        def reply(url, method, path, payload=None, **kwargs):
            if method == 'POST' and path == '/session':
                self.assertEqual(kwargs['timeout'], 180)
                raise transport_error
            if path == '/appium/sessions':
                return [{'id':'other', 'capabilities':{'sessionName':'unrelated'}},
                        {'id':'ours', 'capabilities':{'sessionName':client.session_name}}]
            return None
        with patch.object(m, 'ensure_server'), patch.object(m, '_process_lock', return_value=lease), patch.object(m, 'http_request', side_effect=reply) as request:
            with self.assertRaises(android.AndroidMetricsError):
                client.start()
        deletes = [c.args[2] for c in request.call_args_list if c.args[1]=='DELETE']
        self.assertEqual(deletes, ['/session/ours'])
        lease.release.assert_not_called()
        client.close()
        lease.release.assert_called_once()

    def test_start_failure_keeps_lease_until_final_close(self):
        m = self.backend()
        lease = Mock()
        lease.acquire.return_value = True
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        with patch.object(m, '_process_lock', return_value=lease), patch.object(m, 'ensure_server', side_effect=android.AndroidMetricsError('server unavailable')):
            with self.assertRaises(android.AndroidMetricsError):
                client.start()
        lease.release.assert_not_called()
        client.close()
        lease.release.assert_called_once()

    def test_appium_element_tags_are_normalized_for_existing_parser(self):
        m = self.backend()
        driver = m.PersistentAndroidUiDriver(Path('adb.exe'), 'chosen-device')
        driver._client = Mock()
        driver._client.source.return_value = '<hierarchy><android.widget.TextView text="author" resource-id="com.instagram.android:id/clips_author_username" bounds="[0,0][10,10]" /></hierarchy>'
        nodes = android.parse_ui_xml(driver.dump_ui(timeout_seconds=2))
        self.assertEqual(nodes[0].text, 'author')
        self.assertEqual(nodes[0].class_name, 'android.widget.TextView')

    def test_invalid_source_is_retryable_and_resets_session_only_after_repeated_empty_dumps(self):
        m = self.backend()
        driver = m.PersistentAndroidUiDriver(Path('adb.exe'), 'chosen-device')
        driver._client = Mock()
        valid = '<hierarchy><android.widget.TextView text="author" resource-id="com.instagram.android:id/clips_author_username" bounds="[0,0][10,10]" /></hierarchy>'
        driver._client.source.side_effect = ['<hierarchy />', '<hierarchy />', valid, '<hierarchy />', '<hierarchy />', '<hierarchy />']

        # First two transient empty dumps must NOT tear down the live UiAutomator2 session.
        for _ in range(2):
            with self.assertRaisesRegex(android.AndroidMetricsError, 'empty or unreadable screen'):
                driver.dump_ui()
        driver._client.reset_session.assert_not_called()

        # A valid read clears the empty-dump streak.
        self.assertIn('clips_author_username', driver.dump_ui())
        driver._client.reset_session.assert_not_called()

        # Three consecutive empty dumps indicate a poisoned accessibility state and reset the session.
        for _ in range(3):
            with self.assertRaisesRegex(android.AndroidMetricsError, 'empty or unreadable screen'):
                driver.dump_ui()
        driver._client.reset_session.assert_called_once_with()

    def test_ui_reset_retains_device_ownership_until_final_close(self):
        m = self.backend()
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        client.session_id = 'active'
        client._lease = Mock()
        lease = client._lease
        with patch.object(m, 'http_request'):
            client.reset_session()
            lease.release.assert_not_called()
            client.close()
        lease.release.assert_called_once()

    def test_link_confirmation_reuses_only_immediate_reel_snapshot(self):
        m = self.backend()
        driver = m.PersistentAndroidUiDriver(Path('adb.exe'), 'chosen-device')
        driver._client = Mock()
        reel = '<hierarchy><node resource-id="com.instagram.android:id/direct_share_button" bounds="[0,0][10,10]" /></hierarchy>'
        menu = '<hierarchy><node text="Copy link" bounds="[20,20][30,30]" /></hierarchy>'
        driver._client.source.side_effect = [reel, menu, reel]
        driver.dump_ui()
        url = 'https://www.instagram.com/reel/ACTUAL123/'
        with patch.object(android.AdbAndroidUiDriver, 'tap_bounds', return_value=True), patch.object(android, '_read_windows_clipboard_text', side_effect=['before', url]), patch.object(android, '_set_windows_clipboard_text'), patch.object(android.time, 'sleep'):
            self.assertEqual(driver.copy_current_reel_url(), url)
        self.assertEqual(driver._client.source.call_count, 3)

    def test_ready_server_does_not_require_local_installation(self):
        m = self.backend()
        with patch.object(m, 'http_request', return_value={'ready':True}), patch.object(m.subprocess, 'Popen') as spawn:
            m.ensure_server(Path('adb.exe'), 'http://127.0.0.1:4723')
            spawn.assert_not_called()

    def test_missing_runtime_install_failure_has_actionable_setup_message(self):
        m = self.backend()
        with tempfile.TemporaryDirectory() as directory, patch.object(m, 'RUNTIME_DIR', Path(directory)), patch.object(m, 'http_request', side_effect=android.AndroidMetricsError('offline')), patch.object(m.subprocess, 'run', side_effect=OSError('npm unavailable')):
            with self.assertRaisesRegex(android.AndroidMetricsError, 'setup-android-ui.ps1'):
                m.ensure_server(Path('adb.exe'), 'http://127.0.0.1:4723')

    def test_missing_runtime_is_installed_before_starting_local_server(self):
        m = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'node_modules/appium/build/lib/main.js'

            def install(command, **options):
                self.assertEqual(command[0], 'powershell.exe')
                self.assertEqual(Path(command[-1]).name, 'setup-android-ui.ps1')
                script.parent.mkdir(parents=True)
                script.write_text('// installed runtime')

            lock = Mock()
            lock.acquire.return_value = True
            process = Mock(pid=1234)
            process.poll.return_value = None
            with patch.object(m, 'RUNTIME_DIR', root), patch.object(m, 'STATE_DIR', root / 'state'), \
                 patch.object(m, 'http_request', side_effect=[{'ready':False}, {'ready':False}, {'ready':True}]), \
                 patch.object(m.subprocess, 'run', side_effect=install), \
                 patch.object(m.subprocess, 'Popen', return_value=process), \
                 patch.object(m.shutil, 'which', return_value='node.exe'), \
                 patch.object(m, '_process_lock', return_value=lock):
                self.assertEqual(m.ensure_server(Path('adb.exe')), 'http://127.0.0.1:4723')
            self.assertTrue(script.is_file())
            state = root / 'state/server-4723.json'
            self.assertTrue(state.is_file())

    def test_owned_enricher_driver_is_closed_on_reset(self):
        enricher = android.AndroidReelMetricsEnricher()
        driver = Mock(device_id='chosen-device')
        enricher._driver = driver
        enricher.reset_connection()
        driver.close.assert_called_once()
        self.assertEqual(enricher._device_id, 'chosen-device')

    def test_readiness_failure_does_not_consume_durable_job(self):
        from src.reels import instagram_reels_browser as browser
        with tempfile.TemporaryDirectory() as directory:
            browser.enqueue_android_metric_job(directory, {'url':'https://www.instagram.com/reels/CODE/', 'collected_at':'2026-10-27T00:00:00Z'})
            enricher = Mock()
            enricher._ready.return_value = 'UIAutomator runtime missing. Run setup-android-ui.ps1.'
            with patch.object(_remediation_android_metric_worker, 'AndroidReelMetricsEnricher', return_value=enricher):
                self.assertEqual(browser.run_android_metric_worker(directory, attach_existing=False), 1)
            enricher.enrich.assert_not_called()
            self.assertEqual(browser.android_metric_queue_counts(directory)['pending'], 1)

    def test_ensure_server_rotates_oversized_appium_log_and_kills_stale_hung_server(self):
        import json
        m = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'node_modules/appium/build/lib/main.js'
            script.parent.mkdir(parents=True)
            script.write_text('// appium')
            state_dir = root / 'state'
            state_dir.mkdir(parents=True)
            (state_dir / 'server-4723.json').write_text(
                json.dumps({'pid': 43210, 'server_url': 'http://127.0.0.1:4723', 'script': str(script)}),
                encoding='utf-8',
            )
            oversized_log = state_dir / 'appium-4723.log'
            oversized_log.write_bytes(b'x' * 1024)

            lock = Mock()
            lock.acquire.return_value = True
            process = Mock(pid=56789)
            process.poll.return_value = None
            killed_pids: list[int] = []

            with patch.object(m, 'RUNTIME_DIR', root), \
                 patch.object(m, 'STATE_DIR', state_dir), \
                 patch.object(m, '_MAX_APPIUM_LOG_BYTES', 512, create=True), \
                 patch.object(m, '_terminate_stale_local_server', side_effect=lambda p: killed_pids.append(43210)) as reap, \
                 patch.object(m, 'http_request', side_effect=[{'ready': False}, {'ready': False}, {'ready': True}]), \
                 patch.object(m.subprocess, 'Popen', return_value=process), \
                 patch.object(m.shutil, 'which', return_value='node.exe'), \
                 patch.object(m, '_process_lock', return_value=lock):
                self.assertEqual(m.ensure_server(Path('adb.exe')), 'http://127.0.0.1:4723')
            reap.assert_called_once()
            self.assertEqual(killed_pids, [43210])
            self.assertTrue((state_dir / 'appium-4723.log.old').is_file())
            self.assertEqual((state_dir / 'appium-4723.log.old').stat().st_size, 1024)

    def test_unreachable_source_skips_blocking_delete_session_while_http_error_uses_fast_delete(self):
        m = self.backend()
        client = m.UiAutomatorSession(Path('adb.exe'), 'chosen-device')
        client.session_id = 'dead-socket-session'
        client._lease = Mock()
        transport_err = android.AndroidMetricsError('UIAutomator connection unavailable: timed out')
        transport_err.__cause__ = TimeoutError('timed out')

        with patch.object(m, 'http_request', side_effect=transport_err) as req:
            with self.assertRaises(android.AndroidMetricsError):
                client.source(timeout_seconds=1)
        deletes = [c for c in req.call_args_list if c.args[1] == 'DELETE']
        self.assertEqual(deletes, [])
        self.assertEqual(client.session_id, '')

        client.session_id = 'stale-http-session'
        from urllib.error import HTTPError
        http_err = android.AndroidMetricsError('UIAutomator HTTP 404: invalid session id')
        http_err.__cause__ = HTTPError('http://127.0.0.1:4723', 404, 'Not Found', None, None)
        calls = []
        def fake_http(url, method, path, payload=None, **kwargs):
            calls.append((method, path, kwargs.get('timeout')))
            if method == 'GET':
                raise http_err
            return None
        with patch.object(m, 'http_request', side_effect=fake_http):
            with self.assertRaises(android.AndroidMetricsError):
                client.source(timeout_seconds=1)
        delete_calls = [c for c in calls if c[0] == 'DELETE']
        self.assertEqual(len(delete_calls), 1)
        self.assertLessEqual(delete_calls[0][2], 5)
