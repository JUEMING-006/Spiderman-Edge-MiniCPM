import http.client
import json
import unittest
from unittest.mock import Mock

from tools.o5_studio_probe import StudioProbe


class StudioProbeTests(unittest.TestCase):
    def setUp(self):
        self.owner = Mock(return_value=True)
        self.probe = StudioProbe(self.owner)
        self.probe.start()
        self.addCleanup(self.probe.close)
        self.spec = self.probe.spec()

    def request(self, body=b'{}', path='/studio', method='POST', auth=True, mime='application/json'):
        c = http.client.HTTPConnection(*self.probe.address, timeout=2)
        self.addCleanup(c.close)
        headers = dict(self.spec['headers']) if auth else {}
        headers['Content-Type'] = mime
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        return r.status, r.read()

    def test_contract(self):
        self.assertEqual(self.probe.address[0], '127.0.0.1')
        self.assertTrue(self.spec['foreground'])
        self.assertFalse(self.spec['background'])
        self.assertFalse(self.spec['parameters']['additionalProperties'])
        self.assertFalse(self.probe.matches('123456'))

    def test_one_new_number_then_unavailable(self):
        status, raw = self.request()
        self.assertEqual(200, status)
        result = json.loads(raw)
        self.assertTrue(result['synthetic'])
        value = result['digits']
        self.assertRegex(value, r'^[1-9][0-9]{5}$')
        self.assertTrue(self.probe.matches(value))
        self.assertFalse(self.probe.matches('000000'))
        status, other = self.request()
        self.assertEqual(503, status)
        self.assertNotIn(value.encode(), other)
        # The handler records each event after writing the response. Join it before reading.
        self.probe.close()
        self.assertNotIn(value, json.dumps(self.probe.audit()))
        self.assertEqual([200, 503], [e['status'] for e in self.probe.audit()])

    def test_bad_requests_do_not_issue(self):
        for body in (b'{"capture":true}', b'null', b'{', b'0', b'[]', b'\xff'):
            self.assertEqual(400, self.request(body)[0])
        self.assertEqual(413, self.request(b' '*257)[0])
        self.assertEqual(404, self.request(path='/wrong')[0])
        self.assertEqual(403, self.request(auth=False)[0])
        self.assertEqual(415, self.request(mime='text/plain')[0])
        self.assertEqual(405, self.request(method='GET')[0])
        self.assertEqual(200, self.request()[0])

    def test_requires_correct_process(self):
        self.owner.return_value=False
        self.assertEqual(403, self.request()[0])
        self.owner.return_value=True
        self.assertEqual(200, self.request()[0])

    def test_close(self):
        self.request()
        self.probe.close()
        with self.assertRaises(OSError):
            self.request()
