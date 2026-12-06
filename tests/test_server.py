import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server import ApiError, Controller, create_server


class Fixture(unittest.TestCase):
    configured = True

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / 'data'
        self.host = self.root / 'host'
        self.host.mkdir()
        self.token_file = self.root / 'token.txt'
        self.token = 'test-secret-do-not-leak-' + 'x' * 48
        self.now = 1800000000.0
        self.calls = []
        self.result = {'success': True, 'status': 'nochg', 'ip': '2408:abcd::42',
                       'message': 'Address unchanged', 'durationMs': 12}
        self.write_host()
        self.controller = self.make_controller()
        if self.configured:
            self.controller.save_config(self.initial_config())

    def initial_config(self, **overrides):
        config = {
            'enabled': True, 'intervalMinutes': 5, 'domain': 'blog.example.com',
            'recordType': 'AAAA', 'addressSource': 'host', 'manualIp': '',
            'hostInterfaceIndex': 6, 'hostSuffixOrigin': 'Dhcp', 'token': self.token,
        }
        config.update(overrides)
        return config

    def tearDown(self):
        self.controller.close()
        self.temporary.cleanup()

    def write_host(self, ip='2408:abcd::42', age=0):
        (self.host / 'ipv6.json').write_text(json.dumps({
            'ip': ip, 'updatedAt': self.now - age,
            'interfaceIndex': 6, 'suffixOrigin': 'Dhcp',
        }), encoding='utf-8')

    def run_update(self):
        self.calls.append(self.now)
        return dict(self.result)

    def make_controller(self, runner=None):
        return Controller(data_dir=self.data, host_dir=self.host, token_file=self.token_file,
                          runner=runner or self.run_update, clock=lambda: self.now)

    def wait_for_log(self, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.controller.status()
            if len(status['logs']) >= count and not status['scheduler']['running']:
                return status
            time.sleep(0.01)
        self.fail('Update did not finish within three seconds')

    def assert_api_error(self, code, callback):
        with self.assertRaises(ApiError) as raised:
            callback()
        self.assertEqual(code, raised.exception.status)
        self.assertTrue(raised.exception.message)


class ControllerTests(Fixture):
    def test_status_reports_fresh_host_without_token(self):
        status = self.controller.status()
        self.assertEqual('blog.example.com', status['config']['domain'])
        self.assertEqual('AAAA', status['config']['recordType'])
        self.assertTrue(status['host']['fresh'])
        self.assertEqual('2408:abcd::42', status['host']['ip'])
        self.assertTrue(status['tokenConfigured'])
        self.assertTrue(status['csrfToken'])
        self.assertNotIn(self.token, json.dumps(status))

    def test_success_statistics_cooldown_and_newest_log_first(self):
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertEqual(1, len(self.calls))
        self.assertTrue(status['logs'][0]['success'])
        self.assertEqual('manual', status['logs'][0]['trigger'])
        self.assertEqual(1, status['summary']['total'])
        self.assertEqual(1, status['summary']['successes'])
        self.assertEqual(0, status['summary']['failures'])
        self.assertIsNotNone(status['summary']['lastSuccess'])
        self.assertEqual(self.now + 300, status['scheduler']['cooldownUntil'])
        self.assert_api_error(429, self.controller.request_update)
        self.now += 301
        self.write_host()
        self.controller.request_update()
        status = self.wait_for_log(2)
        self.assertEqual(2, len(self.calls))
        self.assertEqual(2, status['summary']['total'])
        self.assertGreater(status['logs'][0]['at'], status['logs'][1]['at'])

    def test_failed_runner_still_has_cooldown(self):
        self.result.update(success=False, status='error', message='Provider unavailable')
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertEqual(1, len(self.calls))
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual(1, status['summary']['failures'])
        self.assertEqual(0, status['summary']['successes'])
        self.assert_api_error(429, self.controller.request_update)

    def test_missing_token_fails_without_runner_or_cooldown(self):
        status = self.controller.save_config({'enabled': False, 'clearToken': True})
        self.assert_api_error(400, self.controller.request_update)
        self.assertFalse(status['tokenConfigured'])
        self.assertEqual([], self.calls)
        self.assertIsNone(status['scheduler']['cooldownUntil'])
        self.controller.save_config({'token': self.token})
        self.controller.request_update()
        self.assertTrue(self.wait_for_log()['logs'][0]['success'])

    def test_stale_host_fails_without_runner_or_cooldown(self):
        self.write_host(age=181)
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertFalse(status['host']['fresh'])
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual([], self.calls)
        self.assertIsNone(status['scheduler']['cooldownUntil'])
        self.write_host()
        self.controller.request_update()
        self.assertTrue(self.wait_for_log(2)['logs'][0]['success'])

    def test_invalid_and_nonpublic_addresses_never_reach_runner(self):
        addresses = ['127.0.0.1', '::1', '::', 'fe80::1', 'fd00::1', 'ff02::1',
                     '2001:db8::1', 'not-an-ip', '::ffff:8.8.8.8']
        for index, ip in enumerate(addresses, start=1):
            with self.subTest(ip=ip):
                self.write_host(ip=ip)
                self.controller.request_update()
                status = self.wait_for_log(index)
                self.assertFalse(status['host']['fresh'])
                self.assertFalse(status['logs'][0]['success'])
                self.assertEqual([], self.calls)

    def test_future_and_malformed_host_are_rejected(self):
        self.write_host(age=-31)
        self.controller.request_update()
        self.assertFalse(self.wait_for_log()['logs'][0]['success'])
        (self.host / 'ipv6.json').write_text('{broken', encoding='utf-8')
        self.controller.request_update()
        self.assertFalse(self.wait_for_log(2)['logs'][0]['success'])
        self.assertEqual([], self.calls)

    def test_only_one_runner_executes_at_once(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_runner():
            entered.set()
            release.wait(3)
            return dict(self.result)

        self.controller.close()
        self.controller = self.make_controller(blocked_runner)
        try:
            self.controller.request_update()
            self.assertTrue(entered.wait(1))
            self.assertTrue(self.controller.status()['scheduler']['running'])
            with self.assertRaises(ApiError) as raised:
                self.controller.request_update()
            self.assertIn(raised.exception.status, (409, 429))
        finally:
            release.set()
        self.wait_for_log()

    def test_partial_config_and_pause_persist_across_restart(self):
        status = self.controller.save_config({'enabled': False})
        self.assertFalse(status['config']['enabled'])
        self.assertIsNone(status['scheduler']['nextRunAt'])
        status = self.controller.save_config({'intervalMinutes': 15})
        self.assertFalse(status['config']['enabled'])
        self.assertEqual(15, status['config']['intervalMinutes'])
        self.controller.close()
        self.controller = self.make_controller()
        self.assertEqual(status['config'], self.controller.status()['config'])

    def test_bad_config_preserves_previous_settings(self):
        expected = self.controller.status()['config']
        for payload in [{'unknown': 1}, {'enabled': 1}, {'enabled': 'false'},
                        {'intervalMinutes': True}, {'intervalMinutes': 4},
                        {'intervalMinutes': 1441}, {'intervalMinutes': 5.5},
                        {'intervalMinutes': '5'}, [], None]:
            with self.subTest(payload=payload):
                self.assert_api_error(400, lambda: self.controller.save_config(payload))
                self.assertEqual(expected, self.controller.status()['config'])

    def test_history_statistics_cooldown_persist_across_restart(self):
        self.controller.request_update()
        previous = self.wait_for_log()
        self.controller.close()
        self.controller = self.make_controller()
        status = self.controller.status()
        self.assertEqual(previous['logs'], status['logs'])
        self.assertEqual(previous['summary'], status['summary'])
        self.assertEqual(previous['scheduler']['cooldownUntil'], status['scheduler']['cooldownUntil'])
        self.assert_api_error(429, self.controller.request_update)

    def test_exception_becomes_redacted_failure(self):
        def broken_runner():
            raise RuntimeError('upstream error ' + self.token)

        self.controller.close()
        self.controller = self.make_controller(broken_runner)
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual(1, status['summary']['failures'])
        self.assertNotIn(self.token, json.dumps(status))
        self.assertNotIn(self.token, (self.data / 'state.json').read_text(encoding='utf-8'))

    def test_scheduler_waits_until_due_and_pauses(self):
        self.controller.start()
        self.assertEqual(self.now + 300, self.controller.status()['scheduler']['nextRunAt'])
        time.sleep(0.05)
        self.assertEqual([], self.calls)
        self.now += 300
        self.write_host()
        status = self.wait_for_log()
        self.assertEqual('scheduled', status['logs'][0]['trigger'])
        self.controller.save_config({'enabled': False})
        self.now += 1000
        self.write_host()
        self.controller.wake.set()
        time.sleep(0.05)
        self.assertEqual(1, len(self.calls))
        self.controller.request_update()
        self.assertEqual('manual', self.wait_for_log(2)['logs'][0]['trigger'])

    def test_restart_runs_an_overdue_schedule(self):
        self.controller.close()
        self.now += 301
        self.write_host()
        self.controller = self.make_controller()
        self.controller.start()
        self.assertEqual('scheduled', self.wait_for_log()['logs'][0]['trigger'])
        self.assertEqual(1, len(self.calls))

    def test_inflight_request_persists_full_interval_before_runner(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_runner():
            entered.set()
            release.wait(3)
            return dict(self.result)

        self.controller.close()
        self.controller = self.make_controller(blocked_runner)
        self.controller.save_config({'intervalMinutes': 60})
        started = self.now
        restored = None
        try:
            self.controller.request_update()
            self.assertTrue(entered.wait(1))
            persisted = json.loads((self.data / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(started, persisted['lastRequestAt'])
            self.assertEqual(started + 3600, persisted['nextRunAt'])
            self.now += 301
            self.write_host()
            restored = self.make_controller()
            self.assertEqual(started + 3600, restored.status()['scheduler']['nextRunAt'])
            self.assert_api_error(409, lambda: restored.request_update('scheduled'))
        finally:
            if restored:
                restored.close()
            release.set()
        self.wait_for_log()

    def test_scheduled_request_rechecks_pause_before_starting(self):
        self.now += 300
        self.write_host()
        self.controller.save_config({'enabled': False})
        self.assert_api_error(409, lambda: self.controller.request_update('scheduled'))
        self.assertFalse(self.controller.status()['scheduler']['running'])
        self.assertEqual([], self.calls)

    def test_scheduled_request_rechecks_extended_interval(self):
        self.now += 300
        self.write_host()
        self.controller.save_config({'intervalMinutes': 60})
        self.assert_api_error(409, lambda: self.controller.request_update('scheduled'))
        self.assertFalse(self.controller.status()['scheduler']['running'])
        self.assertEqual([], self.calls)

    def test_exporter_error_prevents_submitting_a_fresh_address(self):
        (self.host / 'last-error.txt').write_text('No public address available', encoding='utf-8')
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertFalse(status['host']['fresh'])
        self.assertIn('No public address', status['host']['error'])
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual([], self.calls)

    def test_invalid_token_format_never_reaches_runner(self):
        for token in ['two words', 'first\nsecond', '\ufefftoken', 'a' * 4097, 123, None]:
            with self.subTest(token=token):
                self.assert_api_error(400, lambda: self.controller.save_config({'token': token}))
                self.assertTrue(self.controller.status()['tokenConfigured'])
                self.assertEqual([], self.calls)

    def test_unconfirmed_provider_status_counts_as_failure(self):
        self.result.update(success=True, status='unexpected')
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual(1, status['summary']['failures'])

    def test_production_runner_sends_resolved_ip_and_keeps_secret_out_of_argv(self):
        response = type('Response', (), {'returncode': 0,
            'stdout': '{"success":true,"status":"nochg","ip":"2408:abcd::42"}',
            'stderr': ''})()
        headers = []

        def mocked_run(command, **kwargs):
            header_arg = next(command[index + 1] for index, item in enumerate(command)
                              if item == '--header' and command[index + 1].startswith('@'))
            header = Path(header_arg[1:])
            self.assertEqual('X-DDNS-Token: ' + self.token + '\n', header.read_text(encoding='ascii'))
            if os.name != 'nt':
                self.assertEqual(0o600, stat.S_IMODE(header.stat().st_mode))
            headers.append(header)
            return response

        with patch('server.subprocess.run', side_effect=mocked_run) as run:
            result = self.controller._invoke_script()
            self.assertTrue(result['success'])
            self.assertEqual('nochg', result['status'])
            self.assertEqual('2408:abcd::42', result['ip'])
            command = run.call_args.args[0]
            self.assertEqual('https://api005.dnshe.com/index.php?m=domain_hub&endpoint=ddns&action=update', command[-1])
            self.assertEqual({'ip': '2408:abcd::42'}, json.loads(command[command.index('--data-binary') + 1]))
            self.assertNotIn(self.token, ' '.join(command))
            self.assertIn('--noproxy', command)
            self.assertIn('-4', command)
            self.assertLessEqual(run.call_args.kwargs['timeout'], 60)
        self.assertTrue(headers)
        self.assertFalse(headers[0].exists())
        response.returncode = 1
        response.stdout = ''
        response.stderr = 'DNSHE request failed'
        with patch('server.subprocess.run', return_value=response):
            self.assertFalse(self.controller._invoke_script()['success'])


class ConfigurationTests(Fixture):
    def test_blank_token_preserves_existing_secret_and_replacement_is_separate(self):
        self.controller.save_config({'token': '', 'intervalMinutes': 15})
        self.assertTrue(self.controller.status()['tokenConfigured'])
        credentials = json.loads((self.data / 'credentials.json').read_text(encoding='utf-8'))
        self.assertEqual(self.token, credentials['token'])
        replacement = 'replacement-token-' + 'y' * 48
        status = self.controller.save_config({'token': replacement})
        self.assertNotIn(replacement, json.dumps(status))
        self.assertNotIn(replacement, (self.data / 'state.json').read_text(encoding='utf-8'))
        credentials = json.loads((self.data / 'credentials.json').read_text(encoding='utf-8'))
        self.assertEqual(replacement, credentials['token'])
        self.assertEqual('blog.example.com', credentials['domain'])
        self.assertEqual('AAAA', credentials['recordType'])
        if os.name != 'nt':
            self.assertEqual(0o600, stat.S_IMODE((self.data / 'credentials.json').stat().st_mode))
        self.controller.close()
        self.controller = self.make_controller()
        self.assertTrue(self.controller.status()['tokenConfigured'])
        self.assertEqual(15, self.controller.status()['config']['intervalMinutes'])

    def test_clear_token_and_disabled_configuration_survive_restart(self):
        status = self.controller.save_config({'enabled': False, 'clearToken': True})
        self.assertFalse(status['tokenConfigured'])
        self.assertFalse(status['config']['enabled'])
        self.assert_api_error(400, lambda: self.controller.save_config({'enabled': True}))
        self.assert_api_error(400, lambda: self.controller.save_config({'token': self.token, 'clearToken': True}))
        self.controller.close()
        self.controller = self.make_controller()
        self.assertFalse(self.controller.status()['tokenConfigured'])
        self.assertFalse(self.controller.status()['config']['enabled'])

    def test_replaced_and_current_secrets_are_redacted_from_failures(self):
        replacement = 'replacement-token-' + 'z' * 48
        self.controller.save_config({'token': replacement})

        def broken_runner():
            raise RuntimeError('Provider echoed ' + self.token + ' and ' + replacement)

        self.controller.runner = broken_runner
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertFalse(status['logs'][0]['success'])
        self.assertIn('[REDACTED]', status['logs'][0]['message'])
        for secret in (self.token, replacement):
            self.assertNotIn(secret, json.dumps(status))
            self.assertNotIn(secret, (self.data / 'state.json').read_text(encoding='utf-8'))

    def test_state_write_failure_rolls_back_secret_and_configuration(self):
        previous = self.controller.status()['config']
        credential = (self.data / 'credentials.json').read_bytes()
        with patch.object(self.controller, '_save', side_effect=OSError('Disk full')):
            with self.assertRaises(OSError):
                self.controller.save_config({'token': 'replacement-token', 'intervalMinutes': 30})
        self.assertEqual(previous, self.controller.status()['config'])
        self.assertEqual(json.loads(credential), json.loads((self.data / 'credentials.json').read_bytes()))
        self.controller.close()
        self.controller = self.make_controller()
        self.assertEqual(previous, self.controller.status()['config'])
        self.assertTrue(self.controller.status()['tokenConfigured'])

    def test_credential_binding_mismatch_does_not_authorize_another_record(self):
        credential = json.loads((self.data / 'credentials.json').read_text(encoding='utf-8'))
        credential['domain'] = 'different.example.com'
        (self.data / 'credentials.json').write_text(json.dumps(credential), encoding='utf-8')
        self.assertFalse(self.controller.status()['tokenConfigured'])
        self.assert_api_error(400, self.controller.request_update)
        self.assertEqual([], self.calls)

    def test_record_identity_requires_new_token_and_updates_credential_binding(self):
        before = self.controller.status()['config']
        self.assert_api_error(400, lambda: self.controller.save_config({'domain': 'other.example.com'}))
        self.assert_api_error(400, lambda: self.controller.save_config({'domain': 'other.example.com', 'token': ''}))
        self.assertEqual(before, self.controller.status()['config'])
        replacement = 'other-record-token-' + 'z' * 48
        status = self.controller.save_config({'domain': 'OTHER.EXAMPLE.COM', 'token': replacement})
        self.assertEqual('other.example.com', status['config']['domain'])
        stored = json.loads((self.data / 'credentials.json').read_text(encoding='utf-8'))
        self.assertEqual('other.example.com', stored['domain'])
        self.assertEqual(replacement, stored['token'])
        self.assert_api_error(400, lambda: self.controller.save_config({
            'recordType': 'A', 'addressSource': 'manual', 'manualIp': '8.8.8.8'}))
        status = self.controller.save_config({
            'recordType': 'A', 'addressSource': 'manual', 'manualIp': '8.8.8.8',
            'token': 'ipv4-token-' + 'q' * 48})
        self.assertEqual('A', status['config']['recordType'])

    def test_identity_can_be_replaced_after_explicitly_clearing_token(self):
        status = self.controller.save_config({
            'enabled': False, 'domain': 'new.example.com', 'clearToken': True})
        self.assertEqual('new.example.com', status['config']['domain'])
        self.assertFalse(status['tokenConfigured'])
        self.assert_api_error(400, self.controller.request_update)

    def test_invalid_full_configuration_is_rejected_without_mutating_config(self):
        bad_values = [
            {'domain': 'https://example.com'}, {'domain': 'example.com/path'},
            {'domain': 'example.com:80'}, {'domain': '-bad.example.com'},
            {'domain': 'a..example.com'}, {'domain': '*.example.com'}, {'domain': 'a b.example.com'},
            {'recordType': 'TXT'}, {'addressSource': 'https://evil.example'},
            {'recordType': 'A', 'addressSource': 'host'},
            {'addressSource': 'manual', 'manualIp': '2001:db8::1'},
            {'addressSource': 'manual', 'manualIp': '127.0.0.1'},
            {'addressSource': 'manual', 'manualIp': '8.8.8.8'},
            {'hostInterfaceIndex': -1}, {'hostInterfaceIndex': 2147483648}, {'hostInterfaceIndex': True},
            {'hostInterfaceIndex': '6'}, {'hostSuffixOrigin': 'Random'},
            {'clearToken': 'yes'}, {'token': 'has spaces'},
        ]
        expected = self.controller.status()['config']
        for changes in bad_values:
            with self.subTest(changes=changes):
                self.assert_api_error(400, lambda: self.controller.save_config(changes))
                self.assertEqual(expected, self.controller.status()['config'])
                self.assertTrue(self.controller.status()['tokenConfigured'])

    def test_running_request_only_allows_schedule_controls(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_runner():
            entered.set()
            release.wait(3)
            return dict(self.result)

        self.controller.close()
        self.controller = self.make_controller(blocked_runner)
        try:
            self.controller.request_update()
            self.assertTrue(entered.wait(1))
            for changes in [
                {'domain': 'other.example.com', 'token': 'new-token'},
                {'token': 'new-token'}, {'clearToken': True},
                {'hostInterfaceIndex': 7}, {'hostSuffixOrigin': 'Link'},
                {'addressSource': 'manual', 'manualIp': '2606:4700:4700::1111'},
            ]:
                with self.subTest(changes=changes):
                    self.assert_api_error(409, lambda: self.controller.save_config(changes))
            status = self.controller.save_config({'enabled': False, 'intervalMinutes': 60})
            self.assertFalse(status['config']['enabled'])
            self.assertEqual(60, status['config']['intervalMinutes'])
        finally:
            release.set()
        self.assertTrue(self.wait_for_log()['logs'][0]['success'])


class AddressSourceTests(Fixture):
    def test_manual_ipv4_does_not_require_host_file_or_freshness(self):
        self.controller.save_config({
            'recordType': 'A', 'addressSource': 'manual', 'manualIp': '8.8.8.8',
            'token': 'ipv4-record-token'})
        (self.host / 'ipv6.json').unlink()
        self.result['ip'] = '8.8.8.8'
        self.now += 86400
        self.controller.request_update()
        status = self.wait_for_log()
        self.assertTrue(status['host']['ready'])
        self.assertTrue(status['logs'][0]['success'])
        self.assertEqual('8.8.8.8', status['logs'][0]['ip'])
        self.assertEqual(1, len(self.calls))

    def test_manual_ipv6_ignores_host_collection_error(self):
        address = '2606:4700:4700::1111'
        self.controller.save_config({'addressSource': 'manual', 'manualIp': address})
        (self.host / 'last-error.txt').write_text('Old exporter error', encoding='utf-8')
        self.result['ip'] = address
        self.controller.request_update()
        self.assertTrue(self.wait_for_log()['logs'][0]['success'])

    def test_manual_address_family_and_public_scope_are_enforced(self):
        for record, address in [
            ('A', '10.0.0.1'), ('A', '192.168.0.1'), ('A', '169.254.1.1'),
            ('A', '100.64.0.1'), ('A', '192.0.2.1'), ('A', '2606:4700:4700::1111'),
            ('AAAA', '8.8.8.8'), ('AAAA', '::1'), ('AAAA', 'fe80::1'),
            ('AAAA', 'fd00::1'), ('AAAA', '2001:db8::1'), ('AAAA', '::ffff:8.8.8.8'),
        ]:
            with self.subTest(record=record, address=address):
                self.assert_api_error(400, lambda: self.controller.save_config({
                    'recordType': record, 'addressSource': 'manual', 'manualIp': address,
                    'token': 'record-specific-token'}))
        self.assertEqual([], self.calls)

    def test_public_ip_is_fetched_at_update_time_and_never_during_status(self):
        self.controller.save_config({
            'recordType': 'A', 'addressSource': 'public', 'token': 'ipv4-record-token'})
        with patch.object(self.controller, '_fetch_public_ip', return_value='8.8.4.4') as fetch:
            status = self.controller.status()
            self.assertTrue(status['host']['ready'])
            fetch.assert_not_called()
            self.result['ip'] = '8.8.4.4'
            self.controller.request_update()
            self.assertTrue(self.wait_for_log()['logs'][0]['success'])
            self.assertEqual(1, fetch.call_count)
            self.now += 301
            fetch.return_value = '1.1.1.1'
            self.result['ip'] = '1.1.1.1'
            self.controller.request_update()
            status = self.wait_for_log(2)
            self.assertEqual('1.1.1.1', status['logs'][0]['ip'])
            self.assertEqual(2, fetch.call_count)

    def test_public_ipv6_is_supported(self):
        address = '2606:4700:4700::1111'
        self.controller.save_config({'addressSource': 'public'})
        with patch.object(self.controller, '_fetch_public_ip', return_value=address):
            self.result['ip'] = address
            self.controller.request_update()
            self.assertTrue(self.wait_for_log()['logs'][0]['success'])

    def test_public_lookup_failure_never_submits_dns(self):
        self.controller.save_config({'addressSource': 'public'})
        with patch.object(self.controller, '_fetch_public_ip', side_effect=OSError('Lookup unavailable')):
            self.controller.request_update()
            status = self.wait_for_log()
        self.assertFalse(status['logs'][0]['success'])
        self.assertEqual([], self.calls)

    def test_public_lookup_time_is_included_before_request_cooldown_begins(self):
        self.controller.save_config({'addressSource': 'public', 'intervalMinutes': 15})
        started = self.now

        def lookup(record_type=None):
            self.now += 20
            return '2408:abcd::42'

        with patch.object(self.controller, '_fetch_public_ip', side_effect=lookup):
            self.controller.request_update()
            status = self.wait_for_log()
        self.assertTrue(status['logs'][0]['success'])
        self.assertEqual(started, status['logs'][0]['at'])
        self.assertEqual(20000, status['logs'][0]['durationMs'])
        self.assertEqual(started + 20 + 300, status['scheduler']['cooldownUntil'])
        self.assertEqual(started + 20 + 900, status['scheduler']['nextRunAt'])

    def test_public_lookup_uses_fixed_family_specific_https_endpoints(self):
        for record, address, url in [('A', '8.8.8.8', 'https://api4.ipify.org'),
                                     ('AAAA', '2606:4700:4700::1111', 'https://api6.ipify.org')]:
            with self.subTest(record=record):
                response = type('Response', (), {'returncode': 0, 'stdout': address + '\n', 'stderr': ''})()
                with patch('server.subprocess.run', return_value=response) as run:
                    self.assertEqual(address, self.controller._fetch_public_ip(record))
                command = run.call_args.args[0]
                self.assertEqual(url, command[-1])
                self.assertIn('-4' if record == 'A' else '-6', command)
                self.assertEqual('=https', command[command.index('--proto') + 1])
                self.assertNotIn('--location', command)
                self.assertNotIn('-L', command)
                self.assertLessEqual(run.call_args.kwargs['timeout'], 30)

    def test_public_lookup_rejects_wrong_family_and_private_results(self):
        self.controller.save_config({'addressSource': 'public'})
        for index, address in enumerate(['8.8.8.8', 'fd00::1', 'not-an-ip'], start=1):
            with self.subTest(address=address):
                with patch.object(self.controller, '_fetch_public_ip', return_value=address):
                    self.controller.request_update()
                    self.assertFalse(self.wait_for_log(index)['logs'][0]['success'])
        self.assertEqual([], self.calls)

    def test_host_selection_must_match_exported_interface_and_suffix(self):
        self.controller.save_config({'hostInterfaceIndex': 7})
        self.controller.request_update()
        self.assertFalse(self.wait_for_log()['logs'][0]['success'])
        self.assertEqual([], self.calls)
        self.controller.save_config({'hostInterfaceIndex': 6, 'hostSuffixOrigin': 'Link'})
        self.controller.request_update()
        self.assertFalse(self.wait_for_log(2)['logs'][0]['success'])
        self.assertEqual([], self.calls)

    def test_provider_must_confirm_the_requested_ip(self):
        self.result['ip'] = '2606:4700:4700::1111'
        self.controller.request_update()
        self.assertFalse(self.wait_for_log()['logs'][0]['success'])


class FreshInstallationTests(Fixture):
    configured = False

    def test_new_installation_starts_without_domain_token_or_external_io(self):
        status = self.controller.status()
        self.assertEqual('', status['config']['domain'])
        self.assertFalse(status['config']['enabled'])
        self.assertFalse(status['tokenConfigured'])
        self.assertIsNone(status['scheduler']['nextRunAt'])
        self.assertEqual([], status['logs'])
        self.assertEqual(0, status['summary']['total'])
        self.assertEqual([], self.calls)
        self.assertEqual(2, json.loads((self.data / 'state.json').read_text())['version'])
        self.assert_api_error(400, self.controller.request_update)
        self.assert_api_error(400, lambda: self.controller.save_config({'enabled': True}))

    def test_complete_first_configuration_and_secret_survive_restart(self):
        status = self.controller.save_config(self.initial_config(intervalMinutes=15))
        self.assertTrue(status['config']['enabled'])
        self.assertTrue(status['tokenConfigured'])
        self.assertEqual(self.now + 900, status['scheduler']['nextRunAt'])
        self.assertNotIn(self.token, json.dumps(status))
        self.controller.close()
        self.controller = self.make_controller()
        restored = self.controller.status()
        self.assertEqual(status['config'], restored['config'])
        self.assertEqual(status['scheduler']['nextRunAt'], restored['scheduler']['nextRunAt'])
        self.assertTrue(restored['tokenConfigured'])
        self.controller.request_update()
        self.assertTrue(self.wait_for_log()['logs'][0]['success'])

    def test_partial_setup_can_be_saved_while_paused(self):
        status = self.controller.save_config({'domain': 'blog.example.com'})
        self.assertEqual('blog.example.com', status['config']['domain'])
        self.assertFalse(status['config']['enabled'])
        self.assertFalse(status['tokenConfigured'])
        self.assert_api_error(400, lambda: self.controller.save_config({'enabled': True}))
        self.controller.save_config({'token': self.token, 'hostInterfaceIndex': 6})
        self.assertTrue(self.controller.save_config({'enabled': True})['config']['enabled'])

    def test_v1_migration_preserves_history_and_imports_explicit_legacy_identity(self):
        self.controller.close()
        entry = {'id': 'old-entry', 'at': self.now - 600, 'trigger': 'scheduled',
                 'success': True, 'status': 'nochg', 'ip': '2408:abcd::42', 'message': 'Old success'}
        old = {'version': 1, 'config': {'enabled': True, 'intervalMinutes': 15},
               'logs': [entry], 'total': 7, 'successes': 6, 'failures': 1,
               'lastRequestAt': self.now - 600, 'lastAttempt': entry, 'lastSuccess': entry,
               'nextRunAt': self.now + 300}
        (self.data / 'state.json').write_text(json.dumps(old), encoding='utf-8')
        self.token_file.write_text(self.token + '\n', encoding='utf-8')
        with patch.dict(os.environ, {'DNSHE_LEGACY_DOMAIN': 'legacy.example.com'}):
            self.controller = self.make_controller()
        status = self.controller.status()
        self.assertEqual('legacy.example.com', status['config']['domain'])
        self.assertEqual('AAAA', status['config']['recordType'])
        self.assertEqual('host', status['config']['addressSource'])
        self.assertTrue(status['config']['enabled'])
        self.assertTrue(status['tokenConfigured'])
        self.assertEqual([{'domain': 'legacy.example.com', 'recordType': 'AAAA', **entry}], status['logs'])
        self.assertEqual(7, status['summary']['total'])
        self.assertEqual(6, status['summary']['successes'])
        self.assertEqual(self.now + 300, status['scheduler']['nextRunAt'])
        self.assertNotIn(self.token, (self.data / 'state.json').read_text())
        self.assertEqual(2, json.loads((self.data / 'state.json').read_text())['version'])
        self.token_file.unlink()
        self.controller.close()
        self.controller = self.make_controller()
        self.assertTrue(self.controller.status()['tokenConfigured'])

    def test_legacy_data_without_explicit_domain_migrates_paused_without_guessing_identity(self):
        self.controller.close()
        old = {'version': 1, 'config': {'enabled': True, 'intervalMinutes': 5},
               'logs': [], 'total': 0, 'successes': 0, 'failures': 0,
               'lastRequestAt': None, 'lastAttempt': None, 'lastSuccess': None,
               'nextRunAt': self.now + 300}
        (self.data / 'state.json').write_text(json.dumps(old), encoding='utf-8')
        self.token_file.write_text(self.token, encoding='utf-8')
        with patch.dict(os.environ, {'DNSHE_LEGACY_DOMAIN': ''}):
            self.controller = self.make_controller()
        status = self.controller.status()
        self.assertEqual('', status['config']['domain'])
        self.assertFalse(status['config']['enabled'])
        self.assertFalse(status['tokenConfigured'])
        self.assertIsNone(status['scheduler']['nextRunAt'])
        self.assertEqual([], self.calls)


class HttpTests(Fixture):
    def setUp(self):
        super().setUp()
        self.server = create_server(self.controller, host='127.0.0.1', port=0)
        self.port = self.server.server_address[1]
        self.serving = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.serving.start()
        self.origin = 'http://127.0.0.1:' + str(self.port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.serving.join(2)
        super().tearDown()

    def request(self, method, path, payload=None, headers=None, raw=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        merged = dict(headers or {})
        body = raw
        if payload is not None:
            body = json.dumps(payload)
            merged.setdefault('Content-Type', 'application/json')
        try:
            connection.request(method, path, body=body, headers=merged)
            response = connection.getresponse()
            text = response.read().decode('utf-8')
            return response.status, dict(response.getheaders()), json.loads(text) if text else None
        finally:
            connection.close()

    def csrf_headers(self):
        code, _, status = self.request('GET', '/api/status')
        self.assertEqual(200, code)
        return {'X-CSRF-Token': status['csrfToken'], 'Origin': self.origin}

    def test_http_status_contract_without_secret(self):
        code, headers, status = self.request('GET', '/api/status')
        self.assertEqual(200, code)
        self.assertIn('application/json', headers['Content-Type'])
        self.assertNotIn(self.token, json.dumps(status))
        self.assertEqual(self.controller.status()['csrfToken'], status['csrfToken'])

    def test_http_config_requires_csrf(self):
        code, _, error = self.request('POST', '/api/config', {'enabled': False})
        self.assertEqual(403, code)
        self.assertIn('error', error)
        code, _, status = self.request('POST', '/api/config', {'enabled': False}, self.csrf_headers())
        self.assertEqual(200, code)
        self.assertFalse(status['config']['enabled'])

    def test_http_first_configuration_and_secret_replacement_never_echo_token(self):
        self.controller.save_config({'enabled': False, 'domain': '', 'clearToken': True})
        headers = self.csrf_headers()
        code, _, status = self.request('POST', '/api/config', self.initial_config(), headers)
        self.assertEqual(200, code)
        self.assertTrue(status['tokenConfigured'])
        self.assertTrue(status['config']['enabled'])
        self.assertNotIn('token', status['config'])
        self.assertNotIn(self.token, json.dumps(status))
        replacement = 'new-http-token-' + 'j' * 48
        code, _, status = self.request('POST', '/api/config', {'token': replacement}, headers)
        self.assertEqual(200, code)
        self.assertNotIn(replacement, json.dumps(status))
        code, _, status = self.request('POST', '/api/config', {'token': ''}, headers)
        self.assertEqual(200, code)
        self.assertTrue(status['tokenConfigured'])
        stored = json.loads((self.data / 'credentials.json').read_text(encoding='utf-8'))
        self.assertEqual(replacement, stored['token'])
        code, _, error = self.request('POST', '/api/config', {'domain': 'other.example.com'}, headers)
        self.assertEqual(400, code)
        self.assertNotIn(replacement, json.dumps(error))

    def test_http_clear_token_requires_pause_and_disables_updates(self):
        headers = self.csrf_headers()
        code, _, _ = self.request('POST', '/api/config', {'clearToken': True}, headers)
        self.assertEqual(400, code)
        code, _, status = self.request('POST', '/api/config', {'enabled': False, 'clearToken': True}, headers)
        self.assertEqual(200, code)
        self.assertFalse(status['tokenConfigured'])
        code, _, error = self.request('POST', '/api/update', {}, headers)
        self.assertEqual(400, code)
        self.assertIn('error', error)
        self.assertEqual([], self.calls)

    def test_http_update_and_retry_after(self):
        headers = self.csrf_headers()
        code, _, result = self.request('POST', '/api/update', {}, headers)
        self.assertEqual(202, code)
        self.assertEqual({'accepted': True}, result)
        self.wait_for_log()
        code, response_headers, result = self.request('POST', '/api/update', {}, headers)
        self.assertEqual(429, code)
        self.assertIn('error', result)
        self.assertGreater(int(response_headers['Retry-After']), 0)
        self.assertGreater(result['retryAfter'], 0)

    def test_http_rejects_foreign_host_port_and_origin(self):
        for host in ['evil.example', '127.0.0.1:1', 'localhost.evil.example:' + str(self.port)]:
            with self.subTest(host=host):
                code, _, _ = self.request('GET', '/api/status', headers={'Host': host})
                self.assertIn(code, (400, 403))
        headers = self.csrf_headers()
        for origin in ['http://evil.example', self.origin + '.evil.example', 'null',
                       'https://127.0.0.1:' + str(self.port)]:
            with self.subTest(origin=origin):
                headers['Origin'] = origin
                code, _, _ = self.request('POST', '/api/config', {'enabled': False}, headers)
                self.assertEqual(403, code)
        self.assertTrue(self.controller.status()['config']['enabled'])

    def test_http_cli_without_origin_still_requires_csrf(self):
        headers = self.csrf_headers()
        headers.pop('Origin')
        code, _, _ = self.request('POST', '/api/config', {'intervalMinutes': 10}, headers)
        self.assertEqual(200, code)
        headers['X-CSRF-Token'] = 'invalid'
        code, _, _ = self.request('POST', '/api/config', {'intervalMinutes': 15}, headers)
        self.assertEqual(403, code)

    def test_http_invalid_json_and_config_return_json_errors(self):
        headers = self.csrf_headers()
        headers['Content-Type'] = 'application/json'
        for raw in ['{broken', '[]', 'null', '{"intervalMinutes":1}']:
            with self.subTest(raw=raw):
                code, _, result = self.request('POST', '/api/config', headers=headers, raw=raw)
                self.assertEqual(400, code)
                self.assertIn('error', result)
                self.assertNotIn(self.token, json.dumps(result))

    def test_http_update_rejects_extra_parameters_and_non_json(self):
        headers = self.csrf_headers()
        code, _, error = self.request('POST', '/api/update', {'ip': '::1'}, headers)
        self.assertEqual(400, code)
        self.assertIn('error', error)
        headers['Content-Type'] = 'text/plain'
        code, _, error = self.request('POST', '/api/update', headers=headers, raw='{}')
        self.assertEqual(415, code)
        self.assertIn('error', error)
        self.assertEqual([], self.calls)


if __name__ == '__main__':
    unittest.main()
