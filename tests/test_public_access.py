"""Public-origin requests through a trusted local reverse proxy only."""

import http.client
import json
import threading

from server import create_server
from test_server import Fixture


PROXY_HEADER = 'X-DDNS-Proxy-Secret'
PROXY_SECRET = 'proxy-test-secret-' + 'p' * 48
PUBLIC_ORIGIN = 'https://ddns.example.com'


class PublicAccessTests(Fixture):
    def setUp(self):
        super().setUp()
        self.servers = []
        self.server = self.start_server(PUBLIC_ORIGIN, PROXY_SECRET)

    def start_server(self, origin=None, secret=None):
        server = create_server(self.controller, host='127.0.0.1', port=0,
                               public_origin=origin, proxy_secret=secret)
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

    def request(self, method='GET', path='/api/status', headers=None, payload=None, server=None):
        server = server or self.server
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
        supplied = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
        if not any(name.lower() == 'host' for name, _ in supplied):
            supplied.insert(0, ('Host', 'ddns.example.com'))
        body = b'' if payload is None else json.dumps(payload).encode('utf-8')
        try:
            connection.putrequest(method, path, skip_host=True)
            for name, value in supplied:
                connection.putheader(name, value)
            if payload is not None:
                connection.putheader('Content-Type', 'application/json')
                connection.putheader('Content-Length', str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse()
            text = response.read().decode('utf-8')
            return response.status, json.loads(text) if text else None
        finally:
            connection.close()

    def public_headers(self, **extra):
        return {PROXY_HEADER: PROXY_SECRET, **extra}

    def mutation_headers(self, **extra):
        return self.public_headers(Origin=PUBLIC_ORIGIN,
                                   **{'X-CSRF-Token': self.controller.status()['csrfToken'], **extra})

    def assert_denied(self, method='GET', headers=None, payload=None):
        code, response = self.request(method=method, headers=headers, payload=payload)
        self.assertEqual(403, code)
        self.assertIn('error', response)
        self.assertNotIn(PROXY_SECRET, json.dumps(response))
        self.assertNotIn(self.token, json.dumps(response))

    def test_public_read_requires_matching_host_and_proxy_secret(self):
        code, status = self.request(headers=self.public_headers())
        self.assertEqual(200, code)
        self.assertEqual('blog.example.com', status['domain'])
        self.assertEqual(self.controller.status()['csrfToken'], status['csrfToken'])
        self.assertNotIn(PROXY_SECRET, json.dumps(status))
        self.assertNotIn(self.token, json.dumps(status))
        for secret in [None, '', 'incorrect-secret-' + 'q' * 48, 'é' * 48]:
            with self.subTest(secret=secret):
                self.assert_denied(headers={} if secret is None else {PROXY_HEADER: secret})

    def test_unconfigured_public_origin_stays_closed(self):
        local_server = self.start_server()
        code, result = self.request(headers=self.public_headers(), server=local_server)
        self.assertEqual(403, code)
        self.assertIn('error', result)

    def test_public_host_suffix_port_and_syntax_must_match_exactly(self):
        for host in ['ddns.example.com.evil.example', 'evil-ddns.example.com',
                     'ddns.example.com:80', 'ddns.example.com:8443',
                     'ddns.example.com.', 'user@ddns.example.com',
                     'ddns.example.com/path', 'ddns.example.com#fragment']:
            with self.subTest(host=host):
                self.assert_denied(headers=self.public_headers(Host=host))

    def test_public_post_requires_origin_csrf_and_proxy_secret(self):
        code, status = self.request('POST', '/api/config', self.mutation_headers(), {'intervalMinutes': 10})
        self.assertEqual(200, code)
        self.assertEqual(10, status['config']['intervalMinutes'])
        cases = []
        for missing in ['Origin', 'X-CSRF-Token', PROXY_HEADER]:
            headers = self.mutation_headers()
            headers.pop(missing)
            cases.append((missing, headers))
        for origin in ['null', 'http://ddns.example.com', 'https://evil.example',
                       PUBLIC_ORIGIN + '.evil.example', PUBLIC_ORIGIN + '/',
                       PUBLIC_ORIGIN + ':8443']:
            headers = self.mutation_headers()
            headers['Origin'] = origin
            cases.append((origin, headers))
        invalid_csrf = self.mutation_headers()
        invalid_csrf['X-CSRF-Token'] = 'invalid'
        cases.append(('wrong csrf', invalid_csrf))
        for name, headers in cases:
            with self.subTest(case=name):
                self.assert_denied('POST', headers, {'intervalMinutes': 15})
        self.assertEqual(10, self.controller.status()['config']['intervalMinutes'])
        self.assertEqual([], self.calls)

    def test_forwarded_headers_do_not_supply_host_authentication_or_origin(self):
        forwarded = {'X-Forwarded-Host': 'ddns.example.com', 'X-Forwarded-Proto': 'https',
                     'Forwarded': 'for=127.0.0.1;host=ddns.example.com;proto=https'}
        self.assert_denied(headers=self.public_headers(Host='evil.example', **forwarded))
        self.assert_denied(headers=forwarded)
        headers = self.mutation_headers(**forwarded)
        headers.pop('Origin')
        self.assert_denied('POST', headers, {'enabled': False})
        headers['Origin'] = 'https://evil.example'
        self.assert_denied('POST', headers, {'enabled': False})

    def test_duplicate_host_origin_and_proxy_secret_are_rejected(self):
        valid = list(self.mutation_headers().items())
        for name, value in [('Host', 'ddns.example.com'),
                            ('Origin', PUBLIC_ORIGIN), (PROXY_HEADER, PROXY_SECRET)]:
            with self.subTest(header=name):
                headers = [('Host', 'ddns.example.com'), *valid, (name, value)]
                self.assert_denied('POST', headers, {'enabled': False})
        self.assertTrue(self.controller.status()['config']['enabled'])

    def test_local_cli_behavior_is_preserved_with_public_access_configured(self):
        local_authority = '127.0.0.1:' + str(self.server.server_address[1])
        code, status = self.request(headers={'Host': local_authority})
        self.assertEqual(200, code)
        code, status = self.request('POST', '/api/config', {
            'Host': local_authority, 'X-CSRF-Token': status['csrfToken'],
        }, {'intervalMinutes': 10})
        self.assertEqual(200, code)
        self.assertEqual(10, status['config']['intervalMinutes'])

    def test_explicit_public_port_and_default_443_normalization(self):
        port_origin = 'https://ddns.example.com:8443'
        port_server = self.start_server(port_origin, PROXY_SECRET)
        code, _ = self.request(headers=self.public_headers(Host='ddns.example.com:8443'), server=port_server)
        self.assertEqual(200, code)
        code, _ = self.request(headers=self.public_headers(), server=port_server)
        self.assertEqual(403, code)
        code, _ = self.request('POST', '/api/config', self.public_headers(
            Host='ddns.example.com:8443', Origin=port_origin,
            **{'X-CSRF-Token': self.controller.status()['csrfToken']}),
            {'intervalMinutes': 15}, server=port_server)
        self.assertEqual(200, code)
        default_server = self.start_server(PUBLIC_ORIGIN + ':443', PROXY_SECRET)
        code, _ = self.request(headers=self.public_headers(), server=default_server)
        self.assertEqual(200, code)

    def test_invalid_public_origin_and_proxy_secret_configuration_fails_closed(self):
        bad_origins = ['http://ddns.example.com', PUBLIC_ORIGIN + '/', PUBLIC_ORIGIN + '/admin',
                       PUBLIC_ORIGIN + '?query=1', PUBLIC_ORIGIN + '#fragment',
                       'https://user:pass@ddns.example.com', '//ddns.example.com',
                       'https://ddns.example.com:0', 'https://例子.测试']
        for origin in bad_origins:
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                create_server(self.controller, host='127.0.0.1', port=0,
                              public_origin=origin, proxy_secret=PROXY_SECRET)
        for secret in [None, '', 'short', 'has whitespace ' + 'x' * 48, 'é' * 48, 'x' * 4097]:
            with self.subTest(secret=secret), self.assertRaises(ValueError):
                create_server(self.controller, host='127.0.0.1', port=0,
                              public_origin=PUBLIC_ORIGIN, proxy_secret=secret)
