#!/usr/bin/env python3
"""
Zecnero Node for umbrelOS: runs zecnerod, puts a password-protected RPC gateway in front
of it, and serves the dashboard.

Three listeners:
  * RPC_PORT (8732)  the RPC gateway, for wallets, miners and the Zecnero Datum app.
                     zecnerod itself only has a random cookie that changes at every start, so
                     the gateway takes a fixed user name and password (HTTP Basic) and adds the
                     cookie. It refuses the methods that stop the node or rewrite its chain.
  * WEB_PORT (3000)  the dashboard, behind Umbrel's login, and /api/mining for Zecnero Datum.
  * P2P_PORT (8733)  zecnerod's own peer-to-peer port.

zecnerod's RPC listens on 127.0.0.1 inside the container only. Standard library only.
"""

import base64
import collections
import hmac
import http.client
import json
import logging
import mimetypes
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("zecnero-node")

PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BLOCK_SECONDS = 75
MAX_RPC_BODY = 16 * 1024 * 1024
# Stopping the node, rewriting its chain or choosing its peers is not for RPC clients.
BLOCKED_METHODS = {"stop", "invalidateblock", "reconsiderblock", "generate", "generatetoaddress", "addnode"}


def env(name, default=""):
    return os.environ.get(name) or default


class Config:
    def __init__(self):
        self.binary = env("ZECNEROD", "/usr/local/bin/zecnerod")
        self.network = env("NETWORK", "Mainnet")
        self.data_dir = env("DATA_DIR", "/data")
        self.web_port = int(env("WEB_PORT", "3000"))
        self.rpc_port = int(env("RPC_PORT", "8732"))
        self.p2p_port = int(env("P2P_PORT", "8733"))
        self.node_rpc_port = int(env("NODE_RPC_PORT", "18232"))
        self.bind = env("BIND", "0.0.0.0")
        self.rpc_user = env("RPC_USER", "umbrel")
        self.rpc_pass = env("RPC_PASS")
        self.device = env("DEVICE_DOMAIN_NAME", "umbrel.local")
        if self.network not in ("Mainnet", "Testnet", "Regtest"):
            raise SystemExit("NETWORK must be Mainnet, Testnet or Regtest")
        if not self.rpc_pass:
            raise SystemExit("RPC_PASS is not set: refusing to run the RPC gateway without a password")


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def toml(value):
    return json.dumps(str(value))       # a JSON string is a valid TOML basic string


def last_line(text):
    lines = [line for line in ANSI.sub("", text).splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


# --------------------------------------------------------------------------- #
# zecnerod
# --------------------------------------------------------------------------- #
class Node:
    """Writes zecnerod's config, runs it, restarts it when it stops, and stops it cleanly."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.config_file = os.path.join(cfg.data_dir, "zecnerod.toml")
        self.settings_file = os.path.join(cfg.data_dir, "settings.json")
        self.cookie_file = os.path.join(cfg.data_dir, ".cookie")
        self.lines = collections.deque(maxlen=400)
        self.lock = threading.RLock()           # the process and what it was started with
        self.address_lock = threading.Lock()    # one payout change at a time
        self.wake = threading.Event()
        self.stopping = False
        self.proc = None
        self.started_at = None
        self.restarts = 0
        self.error = None
        self.running_address = None             # the miner_address of the running zecnerod
        self.address = self._load_address()

    # ---- settings ---------------------------------------------------------- #
    def _load_address(self):
        try:
            with open(self.settings_file) as f:
                return json.load(f).get("minerAddress") or None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, AttributeError) as e:
            log.error("cannot read %s: %s", self.settings_file, e)
            return None

    def _save_address(self, address):
        tmp = self.settings_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"minerAddress": address}, f)
        os.replace(tmp, self.settings_file)

    def config_text(self, address):
        c = self.cfg
        lines = ["# Written by the Zecnero Node app at every start. Changes here are overwritten.",
                 "[network]",
                 "network = %s" % toml(c.network),
                 # 0.0.0.0, not [::]: Umbrel's Docker network has no IPv6
                 "listen_addr = %s" % toml("%s:%d" % (c.bind, c.p2p_port)),
                 "cache_dir = %s" % toml(os.path.join(c.data_dir, "network")),
                 "[rpc]",
                 "listen_addr = %s" % toml("127.0.0.1:%d" % c.node_rpc_port),
                 "enable_cookie_auth = true",
                 "cookie_dir = %s" % toml(c.data_dir),
                 "[state]",
                 "cache_dir = %s" % toml(c.data_dir),
                 "[tracing]",
                 "use_color = false"]
        if address:
            lines += ["[mining]", "miner_address = %s" % toml(address)]
        return "\n".join(lines) + "\n"

    def check(self, address):
        """Ask zecnerod itself whether it would start with this address. Returns the reason if not."""
        path = self.config_file + ".check"
        with open(path, "w") as f:
            f.write(self.config_text(address))
        try:
            r = subprocess.run([self.cfg.binary, "-c", path, "check-config"],
                               capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return "cannot run zecnerod: %s" % e
        finally:
            os.unlink(path)
        if r.returncode == 0:
            return None
        return explain_address_error(last_line(r.stdout + r.stderr))

    def set_address(self, address):
        """Change who gets the block rewards. zecnerod only reads it at start, so it restarts."""
        with self.address_lock:
            if address == self.address and address == self.running_address:
                return
            reason = self.check(address)
            if reason:
                raise ValueError(reason)
            self._save_address(address)
            self.address = address
            log.info("block rewards now go to %s; restarting zecnerod", address)
            self._terminate()
            self.wake.set()

    # ---- process ----------------------------------------------------------- #
    def run(self):
        fast_failures = 0
        while not self.stopping:
            self.wake.clear()
            address = self.address
            started = time.monotonic()
            try:
                with open(self.config_file, "w") as f:
                    f.write(self.config_text(address))
                with self.lock:
                    if self.stopping:
                        break
                    self.proc = subprocess.Popen(
                        [self.cfg.binary, "-c", self.config_file, "start"], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
                    self.running_address = address
                    self.started_at = time.time()
            except OSError as e:
                self.error = "cannot start zecnerod: %s" % e
                log.error(self.error)
                self.wake.wait(30)
                continue
            log.info("zecnerod started")
            if self.address != address:         # changed while it was starting
                self._terminate()
            with self.proc.stdout as output:
                for raw in output:
                    line = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip()
                    if line:
                        self.lines.append(line)
                        print(line, flush=True)
            code = self.proc.wait()
            with self.lock:
                self.proc = None
                self.running_address = None
                self.started_at = None
            if self.stopping:
                break
            if self.wake.is_set():              # restarted on purpose
                continue
            self.restarts += 1
            fast_failures = fast_failures + 1 if time.monotonic() - started < 120 else 1
            delay = min(300, 5 * 2 ** (fast_failures - 1))
            self.error = "zecnerod stopped (exit code %s): %s" % (code, self.lines[-1] if self.lines else "no output")
            log.error("%s; starting it again in %ds", self.error, delay)
            self.wake.wait(delay)

    def _terminate(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(signal.SIGINT)

    def stop(self, timeout=100):
        self.stopping = True
        self.wake.set()
        self._terminate()
        proc = self.proc
        if proc:
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                log.warning("zecnerod did not stop in time, killing it")
                proc.kill()

    # ---- rpc --------------------------------------------------------------- #
    def auth(self):
        try:
            with open(self.cookie_file) as f:
                cookie = f.read().strip()
        except OSError:
            raise RpcError(-28, "zecnerod is starting")
        return "Basic " + base64.b64encode(cookie.encode()).decode()

    def post(self, body, timeout, on_connect=None):
        """POST to zecnerod's RPC. Returns (HTTP status, body)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.cfg.node_rpc_port, timeout=timeout)
        try:
            conn.request("POST", "/", body, {"Content-Type": "application/json", "Authorization": self.auth()})
            if on_connect:
                on_connect(conn.sock)
            r = conn.getresponse()
            return r.status, r.read()
        except socket.timeout:
            raise RpcError(-1, "zecnerod did not answer in time")
        except (OSError, http.client.HTTPException):
            raise RpcError(-28, "zecnerod is starting or restarting")
        finally:
            conn.close()

    def call(self, method, *params, timeout=15):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})
        status, data = self.post(body, timeout)
        try:
            reply = json.loads(data)
        except ValueError:
            raise RpcError(-1, "HTTP %d from zecnerod" % status)
        if reply.get("error"):
            raise RpcError(reply["error"].get("code"), reply["error"].get("message"))
        return reply.get("result")


def explain_address_error(text):
    """zecnerod's reasons talk about its config file, which users of the app never see."""
    if "Not a Zcash address" in text:
        return "That is not a valid Zecnero address."
    if "expected Main" in text:
        return "That address is for another Zecnero network. A Mainnet address starts with N1 or nu1."
    if "Sapling" in text:
        return ("That address can only be paid with Sapling, which Mainnet does not allow. "
                "Use a unified (nu1…) or a mining (N1…) address.")
    if "TEX" in text:
        return "Block rewards can't be paid to a TEX address. Use a unified (nu1…) or a mining (N1…) address."
    return text or "zecnerod refused this address."


# --------------------------------------------------------------------------- #
# status, polled from zecnerod
# --------------------------------------------------------------------------- #
class Monitor:
    def __init__(self, node):
        self.node = node
        self.data = {"state": "starting", "message": "Starting zecnerod"}
        self.version = self._version()

    def _version(self):
        try:
            out = subprocess.run([self.node.cfg.binary, "--version"], capture_output=True, text=True, timeout=30)
            return last_line(out.stdout).split()[-1]
        except (OSError, subprocess.TimeoutExpired, IndexError):
            return None

    def run(self):
        while not self.node.stopping:
            try:
                self.data = self.poll()
            except RpcError as e:
                if self.node.proc is None and self.node.error:
                    self.data = {"state": "error", "message": self.node.error}
                else:
                    self.data = {"state": "starting", "message": e.message}
            except Exception:
                log.exception("status")
            time.sleep(3)

    def optional(self, method, *params):
        try:
            return self.node.call(method, *params)
        except RpcError:
            return None

    def poll(self):
        node = self.node
        info = node.call("getblockchaininfo")
        blocks = int(info.get("blocks") or 0)
        estimated = max(blocks, int(info.get("estimatedheight") or 0))
        peers = node.call("getpeerinfo") or []
        header = self.optional("getblockheader", info["bestblockhash"]) or {}
        tip_time = header.get("time")
        # estimatedheight comes from the clock, not from peers, so it is off by some blocks when
        # they come faster or slower than every 75 s. A recent tip is the better sign.
        fresh = tip_time is not None and time.time() - tip_time < 20 * 60
        synced = node.cfg.network == "Regtest" or bool(peers) and (fresh or blocks >= estimated - 2)
        progress = 1.0 if synced else min(0.9999, blocks / estimated if estimated else 0)
        mempool = self.optional("getmempoolinfo") or {}
        mining = self.optional("getmininginfo") or {}
        support = (self.optional("getdeprecationinfo") or {}).get("end_of_service") or {}
        node.error = None
        if synced:
            state, message = "synced", "Your node has the whole blockchain and is following new blocks."
        elif not peers:
            state, message = "connecting", "Looking for other Zecnero nodes."
        else:
            state, message = "syncing", "Checking every block since the first one."
        return {
            "state": state, "message": message, "chain": info.get("chain"),
            "blocks": blocks, "estimatedHeight": estimated, "progress": progress,
            "bestBlockHash": info.get("bestblockhash"), "tipTime": tip_time,
            "difficulty": info.get("difficulty"), "sizeOnDisk": info.get("size_on_disk"),
            "networkHashrate": mining.get("networkhashps") or mining.get("networksolps"),
            "mempool": mempool.get("size"),
            "peers": [{"address": p.get("addr"), "inbound": bool(p.get("inbound")),
                       "version": (p.get("subver") or "").strip("/"), "ping": p.get("pingtime")} for p in peers],
            "supportEndsHeight": support.get("block_height"),
            "supportEndsIn": (support["block_height"] - blocks) * BLOCK_SECONDS
            if support.get("block_height") is not None else None,
        }

    def status(self):
        node = self.node
        return dict(self.data, version=self.version, network=node.cfg.network, startedAt=node.started_at,
                    restarts=node.restarts, minerAddress=node.address)

    def widget_stats(self):
        d = self.data
        rate, unit = si(d.get("networkHashrate"))
        size, size_unit = si(d.get("sizeOnDisk"), "B")
        known = "blocks" in d
        return {"type": "four-stats", "refresh": "5s", "link": "", "items": [
            {"title": "Connections", "text": str(len(d["peers"])) if known else "-", "subtext": "peers"},
            {"title": "Mempool", "text": str(d.get("mempool") or 0) if known else "-", "subtext": "txs"},
            {"title": "Hashrate", "text": rate, "subtext": unit},
            {"title": "Blockchain size", "text": size, "subtext": size_unit}]}

    def widget_sync(self):
        d = self.data
        progress = d.get("progress", 0)
        label = {"synced": "Synced", "syncing": "In progress", "connecting": "Finding peers",
                 "starting": "Starting", "error": "Stopped"}[d["state"]]
        text = "100%" if d["state"] == "synced" else "%.1f%%" % (int(progress * 1000) / 10)
        return {"type": "text-with-progress", "refresh": "2s", "link": "", "title": "Blockchain sync",
                "text": text, "progressLabel": label, "progress": progress}


def si(value, unit="H/s"):
    if value is None:
        return "-", unit
    value = float(value)
    for prefix in ("", "K", "M", "G", "T"):
        if value < 1000 or prefix == "T":
            break
        value /= 1000
    text = "%d" % value if prefix == "" or value >= 100 else "%.1f" % value
    return text, prefix + unit


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #
class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, handler, app, max_threads=128):
        self.app = app
        self.slots = threading.BoundedSemaphore(max_threads)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            log.exception("request from %s", client_address[0])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    server_version, sys_version = "zecnero-node", ""

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def send(self, code, body, content_type="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def authorized(self):
        kind, _, encoded = (self.headers.get("Authorization") or "").partition(" ")
        if kind.lower() != "basic":
            return False
        try:
            given = base64.b64decode(encoded.strip(), validate=True)
        except ValueError:
            return False
        cfg = self.app.cfg
        return hmac.compare_digest(given, ("%s:%s" % (cfg.rpc_user, cfg.rpc_pass)).encode())

    def body(self, limit):
        """The request body, or None after answering with an error."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0 or length > limit:
            self.close_connection = True
            self.send(413 if length > limit else 411, {"error": "bad request size"})
            return None
        return self.rfile.read(length)


class RpcHandler(Handler):
    """The RPC gateway: checks the password and the method, then passes the request on."""

    def rpc_error(self, http_code, code, message, rid=None, headers=()):
        self.send(http_code, {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
                  headers=headers)

    def do_GET(self):
        if self.path != "/health":
            return self.send(405, {"error": "use POST"}, headers=[("Allow", "POST")])
        d = self.app.monitor.data
        self.send(200, {"height": d.get("blocks"), "peers": len(d.get("peers", ())),
                        "synced": d["state"] == "synced"})

    def do_POST(self):
        if not self.authorized():
            self.close_connection = True        # the body was not read
            return self.rpc_error(401, 401, "wrong RPC user name or password",
                                  headers=[("WWW-Authenticate", 'Basic realm="zecnerod"')])
        raw = self.body(MAX_RPC_BODY)
        if raw is None:
            return
        try:
            request = json.loads(raw)
        except (ValueError, RecursionError):
            return self.rpc_error(400, -32700, "Parse error")
        calls = request if isinstance(request, list) else [request]
        if not calls or not all(isinstance(c, dict) and isinstance(c.get("method"), str) for c in calls):
            return self.rpc_error(400, -32600, "Invalid request")
        for c in calls:
            if c["method"] in BLOCKED_METHODS:
                return self.rpc_error(403, -32601, "%s is not available through the Zecnero Node app" % c["method"],
                                      c.get("id") if not isinstance(request, list) else None)
        # a getblocktemplate long poll is answered when the next block arrives
        timeout = 900 if any(c["method"] == "getblocktemplate" for c in calls) else 120
        watch = ClientWatch(self.connection)
        try:
            # send what was checked, not the original bytes: a duplicate "method" key could
            # otherwise be read differently here and in zecnerod
            status, data = self.app.node.post(json.dumps(request), timeout, watch.start)
        except RpcError as e:
            if watch.gone:
                self.close_connection = True
                return
            return self.rpc_error(503, e.code, e.message)
        finally:
            watch.stop()
        self.send(status if status != 401 else 503, data)


class ClientWatch:
    """Ends a waiting zecnerod request when the client that asked for it hangs up."""

    def __init__(self, client, interval=5):
        self.client, self.interval = client, interval
        self.gone, self.done = False, threading.Event()

    def start(self, upstream):
        self.upstream = upstream
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        poll = select.poll()
        poll.register(self.client, select.POLLIN)
        while not self.done.wait(self.interval):
            # ask first: recv() on a socket with a timeout waits for it, then fails like a hang-up
            if not poll.poll(0):
                continue
            try:
                self.gone = self.client.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                self.gone = True
            if self.gone:
                try:
                    self.upstream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    def stop(self):
        self.done.set()


class WebHandler(Handler):
    """The dashboard. Umbrel's app proxy asks for the Umbrel login before it gets here."""

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        app = self.app
        if path == "/api/status":
            return self.send(200, app.monitor.status())
        if path == "/api/connect":
            c = app.cfg
            return self.send(200, {"host": c.device, "rpcPort": c.rpc_port, "p2pPort": c.p2p_port,
                                   "rpcUser": c.rpc_user, "rpcPass": c.rpc_pass})
        if path == "/api/log":
            return self.send(200, {"lines": list(app.node.lines)[-200:]})
        if path == "/api/widget/stats":
            return self.send(200, app.monitor.widget_stats())
        if path == "/api/widget/sync":
            return self.send(200, app.monitor.widget_sync())
        if path == "/api/mining":
            if not self.authorized():
                return self.send(401, {"error": "wrong RPC user name or password"})
            return self.send(200, self.mining())
        self.static(path)

    do_HEAD = do_GET

    def mining(self):
        node = self.app.node
        return {"address": node.address, "runningAddress": node.running_address, "network": node.cfg.network,
                "state": self.app.monitor.data["state"]}

    def do_POST(self):
        # Only the Zecnero Datum app changes the payout address, with the RPC password.
        if self.path != "/api/mining" or not self.authorized():
            self.close_connection = True
            code = 404 if self.path != "/api/mining" else 401
            return self.send(code, {"error": "not found" if code == 404 else "wrong RPC user name or password"})
        raw = self.body(4096)
        if raw is None:
            return
        try:
            address = json.loads(raw)["address"]
        except (ValueError, KeyError, TypeError):
            address = None
        if not isinstance(address, str) or not re.fullmatch(r"[A-Za-z0-9]{20,600}", address):
            return self.send(400, {"error": "That is not a valid Zecnero address."})
        try:
            self.app.node.set_address(address)
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(200, self.mining())

    def static(self, path):
        name = "index.html" if path == "/" else path.lstrip("/")
        full = os.path.realpath(os.path.join(PUBLIC, name))
        if not full.startswith(PUBLIC + os.sep) or not os.path.isfile(full):
            return self.send(404, {"error": "not found"})
        with open(full, "rb") as f:
            data = f.read()
        kind = "font/woff2" if full.endswith(".woff2") else mimetypes.guess_type(full)[0] or "application/octet-stream"
        cache = "max-age=86400" if "/fonts/" in full else "no-cache"
        self.send(200, data, kind, [("Cache-Control", cache), ("Content-Security-Policy", "default-src 'self'")])


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.node = Node(cfg)
        self.monitor = Monitor(self.node)
        self.web = Server((cfg.bind, cfg.web_port), WebHandler, self)
        self.rpc = Server((cfg.bind, cfg.rpc_port), RpcHandler, self)

    def start(self):
        self.node_thread = threading.Thread(target=self.node.run)
        self.node_thread.start()
        for target in (self.monitor.run, self.web.serve_forever, self.rpc.serve_forever):
            threading.Thread(target=target, daemon=True).start()

    def stop(self):
        self.node.stop()
        self.node_thread.join()
        for server in (self.web, self.rpc):
            server.shutdown()
            server.server_close()


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s")
    app = App(Config())
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    app.start()
    log.info("dashboard on port %d, RPC on port %d", app.cfg.web_port, app.cfg.rpc_port)
    done.wait()
    log.info("stopping zecnerod")
    app.stop()


if __name__ == "__main__":
    main()
