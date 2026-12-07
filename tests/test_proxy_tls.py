"""
Tests that odin/proxy.php reaches Flask over verified HTTPS and nothing else.

    .venv/bin/python -m unittest tests.test_proxy_tls -v

The live tests run the real proxy.php under PHP's built-in web server, in front
of small local stand-ins for HPC1. They need `php` (with curl) and `openssl`
and are skipped without them. The file checks at the top need neither.
"""
import contextlib
import http.server
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ODIN = os.path.join(ROOT, 'odin')


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as f:
        return f.read()


def php_has_curl():
    if not (shutil.which('php') and shutil.which('openssl')):
        return False
    listed = subprocess.run(['php', '-m'], capture_output=True, text=True).stdout.lower().split()
    return 'curl' in listed


class RepositoryFiles(unittest.TestCase):
    def test_config_lists_only_https_addresses(self):
        config = read('odin', 'config.php')
        # Addresses in comments do not count. Only whole-line // comments, so the // in a URL stays.
        code = re.sub(r'/\*.*?\*/|^\s*//[^\n]*', '', config, flags=re.S | re.M)
        addresses = re.findall(r"'(\w+://[^']+)'", code)
        self.assertTrue(addresses)
        for address in addresses:
            self.assertTrue(address.startswith('https://'), address)
        self.assertNotIn('verify_tls', code)

    def test_proxy_has_no_way_to_skip_the_certificate_check(self):
        proxy = read('odin', 'proxy.php')
        self.assertNotIn('verify_tls', proxy)
        self.assertNotIn("'http://", proxy)
        self.assertEqual(re.findall(r'CURLOPT_SSL_VERIFYPEER\s*=>\s*([^,]+),', proxy), ['true', 'true'])
        self.assertEqual(re.findall(r'CURLOPT_SSL_VERIFYHOST\s*=>\s*([^,]+),', proxy), ['2', '2'])
        # One curl call probes /health and one sends the request; both are covered.
        self.assertEqual(len(re.findall(r'\bcurl_init\(', proxy)), 2)

    def test_gunicorn_is_only_started_on_loopback(self):
        script = read('run_hpc.sh')
        self.assertIn('BIND_ADDRESS=127.0.0.1\n', script)
        self.assertNotIn('CSUBOT_BIND', script)
        self.assertIn('--bind "$BIND_ADDRESS:5000"', script)


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class StandIn:
    """A local server that answers /ab-sayed/health like Flask and counts the requests it gets."""

    def __init__(self, tls=None):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                body = json.dumps({'status': 'ok', 'tls': bool(tls)}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(php_has_curl(), 'needs php with curl, and openssl')
class LiveProxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='csubot_tls_')
        # A certificate for the name "localhost" only, signed by nobody the system trusts.
        conf = os.path.join(cls.tmp, 'openssl.cnf')
        with open(conf, 'w', encoding='utf-8') as f:
            f.write('[req]\ndistinguished_name = dn\nx509_extensions = ext\nprompt = no\n'
                    '[dn]\nCN = localhost\n'
                    '[ext]\nsubjectAltName = DNS:localhost\nbasicConstraints = critical,CA:TRUE\n')
        cls.cert, cls.key = os.path.join(cls.tmp, 'cert.pem'), os.path.join(cls.tmp, 'key.pem')
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                        '-keyout', cls.key, '-out', cls.cert, '-config', conf],
                       check=True, capture_output=True)
        cls.secure = StandIn(tls=(cls.cert, cls.key))
        cls.plain = StandIn()

    @classmethod
    def tearDownClass(cls):
        cls.secure.close()
        cls.plain.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.secure.hits = self.plain.hits = 0

    @contextlib.contextmanager
    def proxy(self, config, trust_cert=False):
        """Run proxy.php with this config.php body; yields a function that fetches /health through it."""
        home = tempfile.mkdtemp(dir=self.tmp)       # also holds the proxy's 30-second upstream cache
        web = os.path.join(home, 'web')
        os.makedirs(web)
        shutil.copy(os.path.join(ODIN, 'proxy.php'), web)
        with open(os.path.join(web, 'config.php'), 'w', encoding='utf-8') as f:
            f.write('<?php\nreturn ' + config + ';\n')
        port = free_port()
        command = ['php', '-d', 'display_errors=0']
        if trust_cert:
            # PHP hands curl openssl.cafile when it is set, and curl.cainfo otherwise.
            command += ['-d', 'openssl.cafile=' + self.cert, '-d', 'curl.cainfo=' + self.cert]
        command += ['-S', f'127.0.0.1:{port}', '-t', web, os.path.join(web, 'proxy.php')]
        server = subprocess.Popen(command, env=dict(os.environ, HOME=home),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def health():
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=20) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()

        try:
            for _ in range(100):
                with contextlib.suppress(OSError), socket.create_connection(('127.0.0.1', port), timeout=0.2):
                    break
                time.sleep(0.05)
            yield health
        finally:
            server.terminate()
            server.wait(timeout=10)

    def config(self, *upstreams, extra=''):
        listed = ', '.join(f"'{u}'" for u in upstreams)
        return f"['upstreams' => [{listed}], 'flask_prefix' => '/ab-sayed', 'fallback_url' => ''{extra}]"

    def assert_offline(self, reply):
        status, body = reply
        self.assertEqual(status, 503)
        self.assertIn('CSUBot is offline', body)

    def test_trusted_certificate_for_the_right_name_is_used(self):
        with self.proxy(self.config(f'https://localhost:{self.secure.port}'), trust_cert=True) as health:
            status, body = health()
        self.assertEqual((status, json.loads(body)), (200, {'status': 'ok', 'tls': True}))
        self.assertGreaterEqual(self.secure.hits, 1)

    def test_untrusted_certificate_is_refused(self):
        with self.proxy(self.config(f'https://localhost:{self.secure.port}')) as health:
            self.assert_offline(health())
        self.assertEqual(self.secure.hits, 0, 'no request is sent once the certificate is refused')

    def test_the_old_setting_cannot_switch_the_check_off(self):
        config = self.config(f'https://localhost:{self.secure.port}', extra=", 'verify_tls' => false")
        with self.proxy(config) as health:
            self.assert_offline(health())
        self.assertEqual(self.secure.hits, 0)

    def test_certificate_for_another_host_name_is_refused(self):
        # Same trusted certificate, but it names "localhost", not "127.0.0.1".
        with self.proxy(self.config(f'https://127.0.0.1:{self.secure.port}'), trust_cert=True) as health:
            self.assert_offline(health())
        self.assertEqual(self.secure.hits, 0)

    def test_plain_http_upstream_is_never_contacted(self):
        plain = f'http://127.0.0.1:{self.plain.port}'
        legacy = f"['upstream' => '{plain}', 'flask_prefix' => '/ab-sayed', 'fallback_url' => '']"
        for config in [self.config(plain), legacy, "['flask_prefix' => '/ab-sayed']"]:
            with self.proxy(config) as health:
                self.assert_offline(health())
        self.assertEqual(self.plain.hits, 0, 'a healthy plain-HTTP server is still not used')

    def test_no_fallback_from_https_to_http(self):
        """The removed behaviour: HTTPS fails, so the next address, plain HTTP, was used."""
        refused = f'https://localhost:{self.secure.port}'       # certificate not trusted in this run
        with self.proxy(self.config(refused, f'http://127.0.0.1:{self.plain.port}')) as health:
            self.assert_offline(health())
        self.assertEqual((self.secure.hits, self.plain.hits), (0, 0))
        # Listed the other way round, with the certificate trusted: HTTPS is the one used.
        config = self.config(f'http://127.0.0.1:{self.plain.port}', refused)
        with self.proxy(config, trust_cert=True) as health:
            self.assertEqual(health()[0], 200)
        self.assertEqual(self.plain.hits, 0)
        self.assertGreaterEqual(self.secure.hits, 1)


if __name__ == '__main__':
    unittest.main()
