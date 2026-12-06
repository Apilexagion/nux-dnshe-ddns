"""Authentication tests use temporary accounts and never contact DNSHE."""

import http.client
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from auth import AuthManager
from server import create_server
from test_server import Fixture


USERNAME = 'test-admin'
PASSWORD = 'temporary-admin-password-42!'
NEW_PASSWORD = 'replacement-admin-password-73!'
PROXY_SECRET = 'temporary-proxy-secret-' + 'x' * 40
PUBLIC_ORIGIN = 'https://ddns.example.com'


class Browser:
    def __init__(self, server, public=False):
        self.server = server
        self.public = public
        self.cookie = None
        self.csrf = None

    def request(self, method, path, payload=None, headers=None, update=True):
        port = self.server.server_address[1]
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        supplied = {
            'Host': 'ddns.example.com' if self.public else '127.0.0.1:' + str(port),
        }
        if self.public:
            supplied['X-DDNS-Proxy-Secret'] = PROXY_SECRET
        if self.cookie:
            supplied['Cookie'] = self.cookie
        if method == 'POST':
            supplied['Origin'] = PUBLIC_ORIGIN if self.public else 'http://' + supplied['Host']
            if self.csrf:
                supplied['X-CSRF-Token'] = self.csrf
        supplied.update(headers or {})
        supplied = {key: value for key, value in supplied.items() if value is not None}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode('utf-8')
            supplied['Content-Type'] = 'application/json'
        try:
            connection.request(method, path, body=body, headers=supplied)
            response = connection.getresponse()
            response_headers = dict(response.getheaders())
            raw = response.read().decode('utf-8')
            result = json.loads(raw) if 'application/json' in response_headers.get('Content-Type', '') else raw
            if update:
                if response_headers.get('Set-Cookie'):
                    cookie = SimpleCookie()
                    cookie.load(response_headers['Set-Cookie'])
                    if 'dnshe_session' in cookie:
                        self.cookie = 'dnshe_session=' + cookie['dnshe_session'].value
                if isinstance(result, dict) and result.get('csrfToken'):
                    self.csrf = result['csrfToken']
            return response.status, response_headers, result
        finally:
            connection.close()

    def session(self):
        return self.request('GET', '/api/auth/session')

    def login(self, username=USERNAME, password=PASSWORD):
        # A reset or account change revokes sessions; a fresh login page fetches
        # the current anonymous cookie and its matching CSRF token first.
        self.session()
        return self.request('POST', '/api/auth/login', {'username': username, 'password': password})


class AuthenticationTests(Fixture):
    @classmethod
    def setUpClass(cls):
        # Reuse a hash fixture, while each test keeps independent files and sessions.
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            manager = AuthManager(Path(directory))
            manager.set_admin(USERNAME, PASSWORD)
            cls.initial_auth = (Path(directory) / 'auth.json').read_bytes()

    def setUp(self):
        super().setUp()
        (self.data / 'auth.json').write_bytes(self.initial_auth)
        self.auth = AuthManager(self.data, clock=lambda: self.now)
        self.servers = []
        self.server = self.start_server()
        self.browser = Browser(self.server)

    def start_server(self, public=False):
        server = create_server(self.controller, host='127.0.0.1', port=0, auth=self.auth,
                               public_origin=PUBLIC_ORIGIN if public else None,
                               proxy_secret=PROXY_SECRET if public else None,
                               public_path='/ddns/' if public else '/')
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
        thread.start()
        self.servers.append((server, thread))
        return server

    def tearDown(self):
        for server, thread in reversed(self.servers):
            server.shutdown()
            server.server_close()
            thread.join(2)
        super().tearDown()

    def assert_login(self, browser=None, username=USERNAME, password=PASSWORD):
        browser = browser or self.browser
        code, headers, body = browser.login(username, password)
        self.assertEqual(200, code, body)
        self.assertTrue(body['authenticated'])
        self.assertEqual(username, body['username'])
        return headers, body

    def test_anonymous_session_and_health_do_not_expose_controller_state(self):
        code, headers, session = self.browser.session()
        self.assertEqual(200, code)
        self.assertFalse(session['authenticated'])
        self.assertTrue(session['configured'])
        self.assertTrue(session['csrfToken'])
        self.assertIn('dnshe_session=', headers['Set-Cookie'])
        for path in ['/api/status', '/api/health']:
            code, _, body = self.browser.request('GET', path)
            if path == '/api/health':
                self.assertEqual((200, {'ok': True}), (code, body))
            else:
                self.assertEqual(401, code)
                self.assertIn('error', body)
                self.assertNotIn('config', body)
        for path, payload in [('/api/config', {'intervalMinutes': 10}), ('/api/update', {})]:
            code, _, body = self.browser.request('POST', path, payload)
            self.assertEqual(401, code)
            self.assertIn('error', body)
        self.assertEqual(5, self.controller.status()['config']['intervalMinutes'])
        self.assertEqual([], self.calls)

    def test_login_requires_session_csrf_and_same_origin(self):
        self.browser.session()
        for headers in [
            {'X-CSRF-Token': None}, {'X-CSRF-Token': 'wrong'},
            {'Origin': 'https://evil.example'}, {'Cookie': None},
        ]:
            with self.subTest(headers=headers):
                code, _, body = self.browser.request('POST', '/api/auth/login',
                    {'username': USERNAME, 'password': PASSWORD}, headers, update=False)
                self.assertEqual(403, code)
                self.assertIn('error', body)

    def test_login_rotates_session_and_csrf_and_allows_sensitive_api(self):
        self.browser.session()
        anonymous_cookie, anonymous_csrf = self.browser.cookie, self.browser.csrf
        _, body = self.assert_login()
        self.assertNotEqual(anonymous_cookie, self.browser.cookie)
        self.assertNotEqual(anonymous_csrf, body['csrfToken'])
        code, _, status = self.browser.request('GET', '/api/status')
        self.assertEqual(200, code)
        self.assertEqual(self.browser.csrf, status['csrfToken'])
        self.assertNotIn(PASSWORD, json.dumps(status))
        self.assertNotIn(self.token, json.dumps(status))
        code, _, _ = self.browser.request('POST', '/api/config', {'intervalMinutes': 10})
        self.assertEqual(200, code)
        stale = Browser(self.server)
        stale.cookie, stale.csrf = anonymous_cookie, anonymous_csrf
        self.assertEqual(401, stale.request('GET', '/api/status')[0])

    def test_page_routes_show_login_until_authenticated_locally_and_through_proxy(self):
        for browser in [self.browser, Browser(self.start_server(public=True), public=True)]:
            with self.subTest(public=browser.public):
                for route in ['overview', 'configuration', 'logs', 'account']:
                    code, headers, html = browser.request('GET', '/' + route)
                    self.assertEqual(200, code)
                    self.assertIn('text/html', headers['Content-Type'])
                    self.assertIn('id="login-form"', html)
                    self.assertNotIn('id="configuration-form"', html)
                    self.assertNotIn('WWW-Authenticate', headers)
                    self.assertNotIn(self.token, html)
                self.assertEqual(401, browser.request('GET', '/api/status')[0])
                self.assert_login(browser)
                for route in ['overview', 'configuration', 'logs', 'account']:
                    code, headers, html = browser.request('GET', '/' + route)
                    self.assertEqual(200, code)
                    self.assertIn('text/html', headers['Content-Type'])
                    self.assertIn('id="configuration-form"', html)
                    self.assertNotIn('id="login-form"', html)
                    self.assertNotIn(self.token, html)
                for path in ['/unknown', '/configuration/settings', '/overview.js', '/api/overview']:
                    self.assertEqual(404, browser.request('GET', path)[0], path)

    def test_page_route_trailing_slash_redirects_stay_inside_the_access_prefix(self):
        for browser in [self.browser, Browser(self.start_server(public=True), public=True)]:
            prefix = '/ddns' if browser.public else ''
            for route in ['overview', 'configuration', 'logs', 'account']:
                with self.subTest(public=browser.public, route=route):
                    code, headers, _ = browser.request('GET', '/' + route + '/')
                    self.assertEqual(308, code)
                    self.assertEqual(prefix + '/' + route, headers['Location'])
                    self.assertNotIn('WWW-Authenticate', headers)
            for path in ['/unknown/', '/configuration/settings/', '/login.js/']:
                self.assertEqual(404, browser.request('GET', path)[0], path)

    def test_wrong_password_and_unknown_username_share_generic_error_and_rate_limit(self):
        self.browser.session()
        with patch('auth.SOURCE_LIMIT', 2), patch('auth.GLOBAL_LIMIT', 20):
            code, _, first = self.browser.login(USERNAME, 'wrong-password-value')
            self.assertEqual(401, code)
            code, _, second = self.browser.login('unknown-account', PASSWORD)
            self.assertEqual(401, code)
            self.assertEqual(first, second)
            self.assertNotIn(USERNAME, json.dumps(first))
            code, headers, error = self.browser.login(USERNAME, PASSWORD)
            self.assertEqual(429, code)
            self.assertGreater(int(headers['Retry-After']), 0)
            self.assertIn('error', error)
            self.now += 301
            self.assert_login()

    def test_cookie_security_attributes_and_public_path(self):
        self.browser.session()
        headers, _ = self.assert_login()
        local = SimpleCookie()
        local.load(headers['Set-Cookie'])
        self.assertTrue(local['dnshe_session']['httponly'])
        self.assertEqual('Strict', local['dnshe_session']['samesite'])
        self.assertEqual('/', local['dnshe_session']['path'])
        self.assertFalse(local['dnshe_session']['secure'])
        self.assertEqual(28800, int(local['dnshe_session']['max-age']))
        public_browser = Browser(self.start_server(public=True), public=True)
        public_browser.session()
        headers, _ = self.assert_login(public_browser)
        public = SimpleCookie()
        public.load(headers['Set-Cookie'])
        self.assertTrue(public['dnshe_session']['httponly'])
        self.assertTrue(public['dnshe_session']['secure'])
        self.assertEqual('Strict', public['dnshe_session']['samesite'])
        self.assertEqual('/ddns/', public['dnshe_session']['path'])

    def test_public_login_requires_origin_proxy_secret_and_csrf(self):
        public = Browser(self.start_server(public=True), public=True)
        public.session()
        for header in ['Origin', 'X-CSRF-Token', 'X-DDNS-Proxy-Secret']:
            with self.subTest(missing=header):
                code, _, _ = public.request('POST', '/api/auth/login',
                    {'username': USERNAME, 'password': PASSWORD}, {header: None}, update=False)
                self.assertEqual(403, code)
        self.assert_login(public)

    def test_account_change_requires_current_password_and_valid_new_values(self):
        self.assert_login()
        before = (self.data / 'auth.json').read_bytes()
        code, _, error = self.browser.request('POST', '/api/auth/account', {
            'currentPassword': 'wrong', 'username': 'replacement-admin', 'newPassword': NEW_PASSWORD})
        self.assertEqual(403, code)
        self.assertIn('error', error)
        self.assertEqual(before, (self.data / 'auth.json').read_bytes())
        for username, password in [('a', NEW_PASSWORD), ('bad user', NEW_PASSWORD),
                                   ('a' * 65, NEW_PASSWORD), ('valid-name', 'short'),
                                   ('valid-name', 'x' * 129), ('valid-name', None),
                                   ('valid-name', False), ('valid-name', [])]:
            with self.subTest(username=username, password_type=type(password).__name__):
                code, _, error = self.browser.request('POST', '/api/auth/account', {
                    'currentPassword': PASSWORD, 'username': username, 'newPassword': password})
                self.assertEqual(400, code)
                self.assertIn('error', error)
                self.assertEqual(before, (self.data / 'auth.json').read_bytes())
        self.assertEqual(200, self.browser.request('GET', '/api/status')[0])

    def test_account_change_invalidates_all_sessions_and_persists_only_hash(self):
        self.assert_login()
        second = Browser(self.server)
        self.assert_login(second)
        code, _, result = self.browser.request('POST', '/api/auth/account', {
            'currentPassword': PASSWORD, 'username': 'replacement-admin', 'newPassword': NEW_PASSWORD})
        self.assertEqual(200, code)
        self.assertTrue(result['reauthenticate'])
        self.assertEqual(401, second.request('GET', '/api/status')[0])
        self.assertEqual(401, self.browser.request('GET', '/api/status')[0])
        encoded = (self.data / 'auth.json').read_text(encoding='utf-8')
        self.assertNotIn(PASSWORD, encoded)
        self.assertNotIn(NEW_PASSWORD, encoded)
        self.assertNotIn(PASSWORD, json.dumps(result))
        record = json.loads(encoded)
        self.assertEqual('pbkdf2-sha256', record['algorithm'])
        self.assertGreaterEqual(record['iterations'], 600000)
        self.assertEqual(64, len(record['passwordHash']))
        self.assertEqual(32, len(record['salt']))
        if os.name != 'nt':
            self.assertEqual(0o600, stat.S_IMODE((self.data / 'auth.json').stat().st_mode))
        self.assertEqual(401, self.browser.login(USERNAME, PASSWORD)[0])
        self.assert_login(username='replacement-admin', password=NEW_PASSWORD)

    def test_six_character_password_can_be_saved_and_used_to_log_in(self):
        self.assert_login()
        previous = Browser(self.server)
        previous.cookie, previous.csrf = self.browser.cookie, self.browser.csrf
        code, _, result = self.browser.request('POST', '/api/auth/account', {
            'currentPassword': PASSWORD, 'username': USERNAME, 'newPassword': 'Abc123'})
        self.assertEqual(200, code, result)
        self.assertTrue(result['reauthenticate'])
        self.assertEqual(401, previous.request('GET', '/api/status')[0])
        self.assertEqual(401, self.browser.login(USERNAME, PASSWORD)[0])
        self.assert_login(password='Abc123')

    def test_username_only_change_keeps_password_and_invalidates_session(self):
        self.assert_login()
        code, _, body = self.browser.request('POST', '/api/auth/account', {
            'currentPassword': PASSWORD, 'username': 'renamed-admin', 'newPassword': ''})
        self.assertEqual(200, code)
        self.assertTrue(body['reauthenticate'])
        self.assertEqual(401, self.browser.request('GET', '/api/status')[0])
        self.assert_login(username='renamed-admin')

    def test_logout_invalidates_cookie_and_requires_csrf(self):
        self.assert_login()
        previous = Browser(self.server)
        previous.cookie, previous.csrf = self.browser.cookie, self.browser.csrf
        code, _, _ = self.browser.request('POST', '/api/auth/logout', {}, {'X-CSRF-Token': None})
        self.assertEqual(403, code)
        self.assertEqual(200, self.browser.request('GET', '/api/status')[0])
        code, _, _ = self.browser.request('POST', '/api/auth/logout', {})
        self.assertEqual(200, code)
        self.assertEqual(401, previous.request('GET', '/api/status')[0])
        self.assertEqual(401, self.browser.request('GET', '/api/status')[0])
        self.assertFalse(self.browser.session()[2]['authenticated'])

    def test_authenticated_session_expires_after_eight_hours(self):
        self.assert_login()
        self.now += 28801
        self.assertEqual(401, self.browser.request('GET', '/api/status')[0])
        self.assertFalse(self.browser.session()[2]['authenticated'])

    def test_cli_reset_revokes_running_server_sessions_and_new_credentials_work(self):
        self.assert_login()
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'auth.py'),
                   'set-admin', '--data-dir', str(self.data), '--username', 'cli-admin', '--password-stdin']
        six_character_password = 'Cli123'
        rejected = subprocess.run(command, input='short\n', capture_output=True, text=True, timeout=10)
        self.assertNotEqual(0, rejected.returncode)
        self.assertNotIn('short', rejected.stdout + rejected.stderr)
        self.assertEqual(200, self.browser.request('GET', '/api/status')[0])
        reset = subprocess.run(command, input=six_character_password + '\n', capture_output=True, text=True, timeout=10)
        self.assertEqual(0, reset.returncode, reset.stderr)
        self.assertNotIn(six_character_password, reset.stdout + reset.stderr)
        self.assertEqual(401, self.browser.request('GET', '/api/status')[0])
        self.assert_login(username='cli-admin', password=six_character_password)

    def test_failed_account_write_preserves_credentials_and_session(self):
        self.assert_login()
        before = (self.data / 'auth.json').read_bytes()
        with patch('auth.os.replace', side_effect=OSError('Simulated disk error')):
            code, _, error = self.browser.request('POST', '/api/auth/account', {
                'currentPassword': PASSWORD, 'username': 'replacement-admin', 'newPassword': NEW_PASSWORD})
        self.assertEqual(500, code)
        self.assertIn('error', error)
        self.assertEqual(before, (self.data / 'auth.json').read_bytes())
        self.assertEqual(200, self.browser.request('GET', '/api/status')[0])
        fresh = Browser(self.server)
        self.assert_login(fresh)

    def test_fresh_auth_store_does_not_create_a_default_account(self):
        fresh_directory = self.root / 'fresh-auth'
        fresh_auth = AuthManager(fresh_directory, clock=lambda: self.now)
        anonymous = fresh_auth.get_session(create=True)
        described = fresh_auth.describe(anonymous)
        self.assertFalse(described['configured'])
        self.assertFalse(described['authenticated'])
        self.assertFalse((fresh_directory / 'auth.json').exists())
        self.assertNotIn(PASSWORD, json.dumps(described))

    def test_surrogate_login_inputs_return_generic_unauthorized(self):
        errors = []
        for username, password in [(USERNAME, '\ud800'), ('\ud800', PASSWORD),
                                   (USERNAME, 'incorrect-password')]:
            with self.subTest(username=username):
                code, _, body = self.browser.login(username, password)
                self.assertEqual(401, code)
                self.assertIn('error', body)
                errors.append(body)
        self.assertEqual(errors[0], errors[1])
        self.assertEqual(errors[1], errors[2])

    def test_corrupted_auth_store_fails_closed_and_cli_can_repair_it(self):
        self.assert_login()
        old = Browser(self.server)
        old.cookie, old.csrf = self.browser.cookie, self.browser.csrf
        (self.data / 'auth.json').write_text('{corrupt', encoding='utf-8')
        code, _, error = old.request('GET', '/api/status')
        self.assertEqual(503, code)
        self.assertIn('error', error)
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'auth.py'),
                   'set-admin', '--data-dir', str(self.data), '--username', 'repair-admin', '--password-stdin']
        result = subprocess.run(command, input=NEW_PASSWORD + '\n', capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn(NEW_PASSWORD, result.stdout + result.stderr)
        self.assertEqual(401, old.request('GET', '/api/status')[0])
        self.assert_login(username='repair-admin', password=NEW_PASSWORD)

    def test_anonymous_session_cache_is_bounded(self):
        with patch('auth.MAX_SESSIONS', 3):
            oldest = self.auth.get_session(create=True)['token']
            for _ in range(6):
                self.auth.get_session(create=True)
            self.assertLessEqual(len(self.auth.sessions), 3)
            self.assertIsNone(self.auth.get_session(oldest))

    def test_invalid_public_cookie_paths_are_rejected(self):
        for path in ['/ddns', '//', '/a/../', '/a%2f/', '/a;/']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                create_server(self.controller, host='127.0.0.1', port=0, auth=self.auth,
                              public_origin=PUBLIC_ORIGIN, proxy_secret=PROXY_SECRET, public_path=path)
