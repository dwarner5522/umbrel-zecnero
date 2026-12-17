"""Runs the app against a real zecnerod on Regtest.

    ZECNEROD=/path/to/zecnerod python3 -m unittest discover -s tests -v
"""
import base64
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
import server  # noqa: E402

N_TEST = "nmFd2Dgdzcxo1Bm6zHQhqjUrCvtKBR8Rwni"       # zecnerod's own example addresses
N_MAIN = "N1AMG58pkc6yxPpVow5wP3zRReXna1mENrt"
SAPLING_MAIN = "ns1xl84ekz6stprmvrp39s77mf9t953nqjndwlcjtzfrr3cgjjez87639xm4u9pfuvylrhec3jt659"
BINARY = os.environ.get("ZECNEROD", "/usr/local/bin/zecnerod")


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


def wait_for(check, what, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out waiting for " + what)


def environment(network, data_dir):
    web, rpc, p2p, inner = free_ports(4)
    os.environ.update(ZECNEROD=BINARY, NETWORK=network, DATA_DIR=data_dir, WEB_PORT=str(web), RPC_PORT=str(rpc),
                      P2P_PORT=str(p2p), NODE_RPC_PORT=str(inner), BIND="127.0.0.1", RPC_USER="umbrel",
                      RPC_PASS="secret", DEVICE_DOMAIN_NAME="umbrel.local")
    return server.Config()


@unittest.skipUnless(os.access(BINARY, os.X_OK), "needs zecnerod")
class NodeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.app = server.App(environment("Regtest", cls.dir.name))
        cls.app.start()
        cls.addClassCleanup(cls.cleanup)
        wait_for(lambda: cls.app.monitor.data["state"] == "synced", "zecnerod")

    @classmethod
    def cleanup(cls):
        if not cls.app.node.stopping:
            cls.app.stop()
        cls.dir.cleanup()

    def request(self, port, method, path, body=None, auth="umbrel:secret"):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        c.request(method, path, body if body is None or isinstance(body, str) else json.dumps(body), headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def rpc(self, body, **kw):
        return self.request(self.app.cfg.rpc_port, "POST", "/", body, **kw)

    def web(self, method, path, body=None, **kw):
        return self.request(self.app.cfg.web_port, method, path, body, **kw)

    def test_password(self):
        call = {"id": 1, "method": "getblockcount", "params": []}
        status, reply = self.rpc(call)
        self.assertEqual((status, reply["result"]), (200, self.app.monitor.data["blocks"]))
        for wrong in (None, "umbrel:nope", "other:secret", "umbrel"):
            self.assertEqual(self.rpc(call, auth=wrong)[0], 401)

    def test_batch(self):
        status, reply = self.rpc([{"jsonrpc": "2.0", "id": i, "method": m, "params": []}
                                  for i, m in enumerate(("getblockcount", "getbestblockhash"))])
        self.assertEqual(status, 200)
        self.assertEqual(len(reply), 2)

    def test_blocked_methods(self):
        for body in ({"id": 1, "method": "stop"}, [{"id": 1, "method": "getinfo"}, {"id": 2, "method": "stop"}],
                     '{"id":1,"method":"getinfo","method":"stop"}'):
            self.assertEqual(self.rpc(body)[0], 403)
        self.assertEqual(self.rpc('{"id":1,"method":"stop","method":"getblockcount"}')[0], 200)
        for bad in ("nope", "[]", "{}", "[[]]", '{"method":5}'):
            self.assertEqual(self.rpc(bad)[0], 400)
        self.assertIsNotNone(self.app.node.proc)

    def test_dashboard(self):
        status, s = self.web("GET", "/api/status", auth=None)
        self.assertEqual((status, s["state"], s["network"]), (200, "synced", "Regtest"))
        self.assertTrue(s["version"])
        self.assertEqual(self.web("GET", "/api/widget/sync")[1]["text"], "100%")
        self.assertEqual(len(self.web("GET", "/api/widget/stats")[1]["items"]), 4)
        self.assertEqual(self.web("GET", "/../server.py")[0], 404)
        self.assertEqual(self.web("GET", "/%2e%2e/server.py")[0], 404)
        self.assertEqual(self.request(self.app.cfg.rpc_port, "GET", "/health", auth=None)[1]["synced"], True)

    def test_mining_address(self):
        self.assertEqual(self.web("GET", "/api/mining", auth=None)[0], 401)
        self.assertEqual(self.web("POST", "/api/mining", {"address": N_TEST}, auth=None)[0], 401)
        for bad in (N_MAIN, "garbage" * 5, 'x"\n[rpc]', 7, None):
            status, reply = self.web("POST", "/api/mining", {"address": bad})
            self.assertEqual(status, 400, bad)
            self.assertIsNone(self.app.node.address)
        before = self.app.node.proc.pid
        self.assertEqual(self.web("POST", "/api/mining", {"address": N_TEST})[0], 200)
        wait_for(lambda: self.web("GET", "/api/mining")[1]["runningAddress"] == N_TEST, "the new address")

        def template():
            status, reply = self.rpc({"id": 1, "method": "getblocktemplate", "params": []})
            return status == 200 and reply.get("result")
        self.assertIn("coinbasetxn", wait_for(template, "a block template"))
        self.assertNotEqual(self.app.node.proc.pid, before)
        self.assertEqual(self.app.node.restarts, 0)
        self.assertEqual(self.app.node._load_address(), N_TEST)
        pid = self.app.node.proc.pid
        self.web("POST", "/api/mining", {"address": N_TEST})        # nothing to change, no restart
        self.assertEqual(self.app.node.proc.pid, pid)

    def test_z_restart_and_stop(self):
        self.app.node.proc.kill()
        wait_for(lambda: self.app.node.restarts == 1, "the crash to be noticed")
        wait_for(lambda: self.app.monitor.data["state"] == "synced" and self.app.node.proc, "the restart")
        proc = self.app.node.proc
        self.app.stop()
        self.assertIsNotNone(proc.poll())
        self.assertNotEqual(proc.returncode, -9)


class ClientWatchTest(unittest.TestCase):
    def test_quiet_client_is_kept_and_a_hangup_noticed(self):
        client, ours = socket.socketpair()
        upstream, far_end = socket.socketpair()
        with client, ours, upstream, far_end:
            ours.settimeout(0.1)            # shorter than the wait below, as in a long poll
            far_end.settimeout(0.6)
            watch = server.ClientWatch(ours, interval=0.02)
            watch.start(upstream)
            with self.assertRaises(TimeoutError):
                far_end.recv(1)
            self.assertFalse(watch.gone)
            client.close()
            far_end.settimeout(10)
            self.assertEqual(far_end.recv(1), b"")
            self.assertTrue(watch.gone)


@unittest.skipUnless(os.access(BINARY, os.X_OK), "needs zecnerod")
class MainnetAddressTest(unittest.TestCase):
    def test_reasons(self):
        with tempfile.TemporaryDirectory() as d:
            node = server.Node(environment("Mainnet", d))
            self.assertIsNone(node.check(N_MAIN))
            self.assertIsNone(node.check(None))
            self.assertIn("Sapling", node.check(SAPLING_MAIN))
            self.assertIn("another Zecnero network", node.check(N_TEST))
            self.assertIn("not a valid", node.check("garbage"))


if __name__ == "__main__":
    unittest.main()
