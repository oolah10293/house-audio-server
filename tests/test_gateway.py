import http.client
import json
import struct
import pathlib
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'pi_input'))
from gateway import Registry, make_server


class StubNode(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ('/track/1.wav', '/track/2.wav'):
            self.send_error(404)
            return
        data = b'\x55' * 4096
        body = struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + len(data), b'WAVE', b'fmt ', 16, 1, 2, 44100, 176400, 4, 16, b'data', len(data)) + data
        self.send_response(200)
        self.send_header('Content-Type', 'audio/wav')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        # Track 2 deliberately drops its connection before the declared WAV
        # body is complete, reproducing a READ CD failure after HTTP 200.
        if self.path == '/track/2.wav':
            self.wfile.write(body[:1024])
            self.wfile.flush()
            self.close_connection = True
        else:
            self.wfile.write(body)
    def log_message(self, *args):
        pass


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = ThreadingHTTPServer(('127.0.0.1', 0), StubNode)
        cls.server = make_server('127.0.0.1', 0)
        for srv in (cls.node, cls.server):
            threading.Thread(target=srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for srv in (cls.node, cls.server):
            srv.shutdown()
            srv.server_close()

    def request(self, method, path, data=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=4)
        conn.request(method, path, body=json.dumps(data).encode() if data is not None else None,
                     headers={'Content-Type':'application/json'} if data is not None else {})
        response = conn.getresponse()
        out = response.status, response.read()
        conn.close()
        return out

    def test_registry_bad_data(self):
        r = Registry()
        with self.assertRaises(ValueError):
            r.register({'sourceId':'../bad', 'name':'test', 'kind':'cd'}, '192.168.1.20')
        with self.assertRaises(ValueError):
            r.register({'sourceId':'x', 'name':'ok', 'kind':'cd', 'tracks':[1]}, '127.0.0.1')
        with self.assertRaises(ValueError):
            r.register({'sourceId':'x', 'name':'ok', 'kind':'cd', 'tracks':[True]}, '192.168.1.20')

    def test_disc_revision_and_boot_session_are_validated_and_visible(self):
        r = Registry(clock=lambda: 100)
        data = {"sourceId": "cd1", "name": "LiteOn", "kind": "cd",
                "status": "ready", "tracks": [1, 2], "bootSession": "aabbccdd00112233",
                "discRevision": 1}
        r.register(data, "192.168.1.20")
        self.assertEqual(r.list()[0]["bootSession"], "aabbccdd00112233")
        self.assertEqual(r.list()[0]["discRevision"], 1)
        data["discRevision"] = 2
        r.register(data, "192.168.1.20")
        self.assertEqual(r.list()[0]["discRevision"], 2)
        for patch in ({"bootSession": "no"}, {"discRevision": -1},
                      {"discRevision": True}, {"bootSession": ""},
                      {"discRevision": 0}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                r.register({**data, **patch}, "192.168.1.20")
        # Old source versions remain discoverable but cannot request autoplay.
        r.register({"sourceId": "legacy", "name": "CD", "kind": "cd",
                    "tracks": [1]}, "192.168.1.20")
        self.assertEqual(next(src for src in r.list() if src["sourceId"] == "legacy")["discRevision"], 0)

    def test_registry_heartbeat_expiry(self):
        clock = [100.0]
        r = Registry(clock=lambda: clock[0])
        r.register({'sourceId':'cd1','name':'CD','kind':'cd','tracks':[1]}, '192.168.1.20')
        self.assertTrue(r.get_track('cd1', 1))
        clock[0] += 18
        with self.assertRaises(KeyError):
            r.get_track('cd1', 1)
        self.assertFalse(r.list()[0]['available'])

    def test_api_list_and_refuse_unregistered(self):
        code, body = self.request('GET', '/sources')
        self.assertEqual(code, 200)
        self.assertIn('sources', json.loads(body))
        code, body = self.request('GET','/audio/unknown/1.wav')
        self.assertEqual(code,404)

    def test_proxy_wav(self):
        # Register as a LAN address, then override the runtime stub for local-only test.
        self.server.RequestHandlerClass.registry.register({
            'sourceId':'cdtest','name':'CD test','kind':'cd','port':self.node.server_port,
            'tracks':[1,2]}, '192.168.1.20')
        with self.server.RequestHandlerClass.registry.lock:
            self.server.RequestHandlerClass.registry.sources['cdtest'].ip = '127.0.0.1'
        code, body = self.request('GET','/audio/cdtest/1.wav')
        self.assertEqual(code, 200)
        self.assertEqual(len(body), 4140)
        self.assertTrue(body.startswith(b'RIFF'))
        code, body = self.request('HEAD','/audio/cdtest/1.wav')
        self.assertEqual(code, 200)
        self.assertEqual(body, b'')
        code, _ = self.request('GET','/audio/cdtest/3.wav')
        self.assertEqual(code, 404)

    def test_proxy_truncated_wav_closes_mpd_connection(self):
        # A source-side aborted READ CD must not leave the gateway's HTTP/1.1
        # connection alive while MPD expects the advertised Content-Length.
        self.server.RequestHandlerClass.registry.register({
            'sourceId':'cdshort','name':'CD short','kind':'cd','port':self.node.server_port,
            'tracks':[2]}, '192.168.1.20')
        with self.server.RequestHandlerClass.registry.lock:
            self.server.RequestHandlerClass.registry.sources['cdshort'].ip = '127.0.0.1'
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        try:
            conn.request('GET', '/audio/cdshort/2.wav')
            result = conn.getresponse()
            self.assertEqual(result.status, 200)
            self.assertEqual(result.getheader('Connection'), 'close')
            with self.assertRaises(http.client.IncompleteRead) as caught:
                result.read()
            self.assertEqual(len(caught.exception.partial), 1024)
        finally:
            conn.close()

    def test_proxy_stalled_upstream_closes_instead_of_hanging(self):
        class Stall(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'audio/wav')
                self.send_header('Content-Length', '100000')
                self.send_header('Connection', 'close')
                self.end_headers()
                time.sleep(3)

            def log_message(self, *args):
                pass

        class DaemonServer(ThreadingHTTPServer):
            daemon_threads = True

        node = DaemonServer(('127.0.0.1', 0), Stall)
        threading.Thread(target=node.serve_forever, daemon=True).start()
        handler = self.server.RequestHandlerClass
        previous = handler.upstream_timeout
        handler.upstream_timeout = 0.4
        self.addCleanup(setattr, handler, 'upstream_timeout', previous)
        self.addCleanup(node.shutdown)
        self.addCleanup(node.server_close)
        handler.registry.register({
            'sourceId': 'cdstall', 'name': 'CD stall', 'kind': 'cd',
            'port': node.server_port, 'tracks': [1]}, '192.168.1.20')
        with handler.registry.lock:
            handler.registry.sources['cdstall'].ip = '127.0.0.1'
        started = time.monotonic()
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        try:
            conn.request('GET', '/audio/cdstall/1.wav')
            result = conn.getresponse()
            self.assertEqual(result.status, 200)
            self.assertEqual(result.getheader('Connection'), 'close')
            with self.assertRaises(http.client.IncompleteRead):
                result.read()
        finally:
            conn.close()
        self.assertLess(time.monotonic() - started, 2.0)

    def test_register_http(self):
        code, body = self.request('POST','/register', {'sourceId':'x','name':'CD', 'kind':'cd','tracks':[1]})
        self.assertEqual(code,400)  # loopback refused in production


if __name__ == '__main__':
    unittest.main()
