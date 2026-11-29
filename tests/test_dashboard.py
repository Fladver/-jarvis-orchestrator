import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from jarvis_orchestrator.dashboard import create_dashboard_server
from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.storage import Store


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name)/'state')
        self.token = 'fixture-session-token-' * 3
        self.server = create_dashboard_server(self.store, token=self.token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def request(self, path, *, method='GET', auth=True, headers=None, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        values = {'Authorization':'Bearer '+self.token} if auth else {}
        values.update(headers or {})
        connection.request(method, path, body=body, headers=values)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode('utf-8')

    def test_loopback_only_no_token_in_html_and_csp(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        status, headers, html = self.request('/')
        self.assertEqual(status, 200)
        self.assertNotIn(self.token, html)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertNotIn('__SCRIPT_NONCE__', html)
        self.assertIn('textContent', html)
        self.assertNotIn('innerHTML', html)

    def test_private_data_needs_token_and_matching_origin_and_host(self):
        self.assertEqual(self.request('/api/runs', auth=False)[0], 401)
        self.assertEqual(self.request('/api/runs', headers={'Authorization':'Bearer café'})[0], 401)
        self.assertEqual(self.request('/api/runs', headers={'Host':'attacker.invalid'})[0], 403)
        self.assertEqual(self.request('/api/runs', headers={'Origin':'https://attacker.invalid'})[0], 403)
        status, _, body = self.request('/api/runs')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'runs':[]})

    def test_cancel_targets_only_valid_existing_run_and_needs_authorization(self):
        definition = normalize_definition({'name':'dashboard','backend':{'kind':'command'},
                                           'tasks':[{'id':'work','command':['echo','fixture']}],
                                           'checks':[{'argv':['echo','check']}]})
        run_id = self.store.create(definition, {'root':self.temp.name,'head':'a'*40})
        path = '/api/runs/'+run_id+'/cancel'
        headers = {'Content-Type':'application/json'}
        self.assertEqual(self.request(path, method='POST', auth=False, headers=headers, body='{}')[0], 401)
        self.assertFalse(self.store.get_run(run_id)['cancel_requested'])
        self.assertEqual(self.request(path, method='POST', headers=headers, body='{"command":"rm"}')[0], 400)
        self.assertEqual(self.request('/api/runs/../../cancel', method='POST', headers=headers, body='{}')[0], 400)
        self.assertEqual(self.request(path, method='POST', headers=headers, body='{}')[0], 200)
        self.assertTrue(self.store.get_run(run_id)['cancel_requested'])
