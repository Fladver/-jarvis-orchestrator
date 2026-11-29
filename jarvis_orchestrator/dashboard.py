"""Optional loopback-only progress panel over the same durable engine state."""
from __future__ import annotations

from contextlib import closing
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
import webbrowser


MAX_RESPONSE = 1_048_576


def create_dashboard_server(store, *, port=0, token=None):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError('port must be an integer from 0 to 65535')
    session_token = token or secrets.token_urlsafe(32)
    template = Path(__file__).with_name('resources').joinpath('dashboard.html').read_text(encoding='utf-8')

    class Handler(BaseHTTPRequestHandler):
        server_version = 'Jarvis'
        sys_version = ''

        def log_message(self, *_args):
            # No URL fragments, tokens, task text or diagnostics in HTTP logs.
            pass

        def _headers(self, code, kind='application/json; charset=utf-8', *, size=None, nonce=None):
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Connection', 'close')
            self.close_connection = True
            self.send_header('Content-Security-Policy', "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                             + (f"script-src 'nonce-{nonce}'; " if nonce else "script-src 'none'; ")
                             + "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            if size is not None:
                self.send_header('Content-Length', str(size))
            self.end_headers()

        def _json(self, code, value):
            from .mcp import _bounded_json
            text = _bounded_json(value, MAX_RESPONSE)
            if text is None:
                code, text = 413, '{"error":"Run history is too large for the panel; use jarvis status RUN_ID."}'
            data = text.encode('ascii')
            self._headers(code, size=len(data))
            self.wfile.write(data)

        def _local(self):
            allowed = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
            host = self.headers.get('Host', '')
            origin = self.headers.get('Origin')
            if host not in allowed or (origin is not None and origin not in {'http://' + x for x in allowed}):
                self._json(403, {'error': 'Only this loopback origin may access Jarvis'})
                return False
            return True

        def _authorized(self):
            if not self._local():
                return False
            supplied = self.headers.get('Authorization', '')
            if not hmac.compare_digest(supplied.encode('utf-8'), ('Bearer ' + session_token).encode('ascii')):
                self._json(401, {'error': 'Open the complete private URL printed by jarvis dashboard'})
                return False
            return True

        def do_GET(self):
            if self.path in {'/', '/index.html'}:
                if not self._local():
                    return
                nonce = secrets.token_urlsafe(24)
                data = template.replace('__SCRIPT_NONCE__', nonce).encode('utf-8')
                self._headers(200, 'text/html; charset=utf-8', size=len(data), nonce=nonce)
                self.wfile.write(data)
                return
            if not self._authorized():
                return
            try:
                if self.path == '/api/runs':
                    self._json(200, {'runs': store.list_runs()})
                    return
                prefix = '/api/runs/'
                if self.path.startswith(prefix):
                    run_id = self.path[len(prefix):]
                    store.validate_run_id(run_id)
                    status = store.status(run_id, max_bytes=600000)
                    run = store.get_run(run_id)
                    status['limits'] = run['definition']['limits']
                    with closing(store._connect()) as db:
                        row = db.execute('SELECT payload FROM product_plans WHERE run_id=?', (run_id,)).fetchone()
                    status['goal'] = json.loads(row[0])['goal'] if row else run['name']
                    status['can_apply'] = row is not None and run['status'] == 'accepted'
                    self._json(200, status)
                    return
                self._json(404, {'error': 'Unknown route'})
            except (ValueError, KeyError, RuntimeError, OSError, sqlite3.Error) as error:
                self._json(400, {'error': str(error)[:8000]})

        def do_POST(self):
            if not self._authorized():
                return
            try:
                if self.headers.get('Transfer-Encoding'):
                    raise ValueError('Chunked requests are not supported')
                length = int(self.headers.get('Content-Length', '-1'))
                if not 0 <= length <= 4096 or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ValueError('Expected a bounded JSON request')
                self.connection.settimeout(5)
                data = self.rfile.read(length)
                if len(data) != length or json.loads(data or b'{}') != {}:
                    raise ValueError('Action bodies must be empty JSON objects')
                parts = self.path.split('/')
                if len(parts) != 5 or parts[:3] != ['', 'api', 'runs']:
                    raise ValueError('Unknown action route')
                run_id, action = parts[3:]
                store.validate_run_id(run_id)
                from .cli import assert_operator
                assert_operator()
                if action == 'cancel':
                    result = store.request_cancel(run_id, summary=True)
                elif action == 'resume':
                    from .mcp import MCPServer
                    result = MCPServer(store.state_dir)._launch(run_id, resume=True)
                elif action == 'apply':
                    from .service import ProjectService
                    result = ProjectService(store).apply(run_id)
                else:
                    raise ValueError('Unknown action')
                self._json(200, result)
            except (ValueError, KeyError, RuntimeError, OSError, sqlite3.Error) as error:
                self._json(400, {'error': str(error)[:8000]})

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

        def get_request(self):
            sock, address = super().get_request()
            sock.settimeout(5)
            return sock, address

    server = Server(('127.0.0.1', port), Handler)
    server.private_url = f'http://127.0.0.1:{server.server_port}/#{session_token}'
    return server


def serve_dashboard(store, *, port=0, open_browser=True):
    from .cli import assert_operator
    assert_operator()
    server = create_dashboard_server(store, port=port)
    print('Jarvis local progress panel: ' + server.private_url, flush=True)
    print('Keep this terminal open. Ctrl-C closes the panel; workers keep their own durable state.', flush=True)
    if open_browser:
        webbrowser.open(server.private_url)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
