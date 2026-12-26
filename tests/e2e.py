#!/usr/bin/env python3
"""End-to-end tests for the built relay binary. Standard library only.

Everything runs on 127.0.0.1: the relay binary, and in-process destination
servers from tests/fixtures/sink.py. Nothing touches the public internet.

    python3 tests/e2e.py [path/to/blood-webhooks]

The binary defaults to build/blood-webhooks.
"""

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "fixtures"))
from sink import start_sink  # noqa: E402

BINARY = os.path.abspath(os.path.join(HERE, "..", "build", "blood-webhooks"))
TOKEN = "e2e-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def wait_for(check, timeout=15.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class Relay:
    """A running relay process with its own data directory and captured output."""

    def __init__(self, data_dir, destinations, token=TOKEN):
        self.port = free_port()
        self.data_dir = data_dir
        self.log_path = os.path.join(os.path.dirname(data_dir), f"relay-{self.port}.log")
        args = [BINARY, "--port", str(self.port), "--data-dir", data_dir]
        for d in destinations:
            args += ["--to", d]
        env = dict(os.environ)
        env.pop("RELAY_TOKEN", None)
        if token:
            env["RELAY_TOKEN"] = token
        self.log = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(args, stdout=self.log, stderr=subprocess.STDOUT, env=env)
        wait_for(self._up, what="relay to listen")

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def _up(self):
        if self.proc.poll() is not None:
            raise AssertionError(f"relay exited early:\n{self.output()}")
        try:
            return request("GET", self.base + "/healthz")[0] == 200
        except OSError:
            return False

    def output(self):
        if not self.log.closed:
            self.log.flush()
        with open(self.log_path, encoding="utf-8") as f:
            return f.read()

    def deliveries(self):
        return read_jsonl(os.path.join(self.data_dir, "deliveries.jsonl"))

    def webhooks(self):
        return read_jsonl(os.path.join(self.data_dir, "webhooks.jsonl"))

    def stop(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()
        return self.proc.returncode


class RelayEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.sinks = []
        self.relays = []

    def tearDown(self):
        for r in self.relays:
            r.stop()
        for s in self.sinks:
            s.stop()
        self.tmp.cleanup()

    def sink(self, **kw):
        s = start_sink(**kw)
        self.sinks.append(s)
        return s

    def relay(self, destinations, token=TOKEN):
        r = Relay(self.data_dir, destinations, token)
        self.relays.append(r)
        return r

    def test_stores_forwards_retries_and_lists(self):
        flaky = self.sink(fail_first=2)
        healthy = self.sink()
        down = self.sink(status=503)
        relay = self.relay([flaky.url, healthy.url, down.url])

        body = b'{"event":"invoice.paid","amount":4200}'
        status, _, answer = request(
            "POST",
            relay.base + "/stripe/events?source=test",
            body,
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer sender-secret",
                "Stripe-Signature": "t=1,v1=abc",
            },
        )
        self.assertEqual(status, 202, answer)
        accepted = json.loads(answer)
        wid = accepted["id"]
        self.assertTrue(accepted["stored"])
        self.assertEqual(accepted["forwarding_to"], 3)

        # The webhook is on disk before forwarding finishes, with secrets redacted.
        stored = relay.webhooks()
        self.assertEqual(len(stored), 1)
        w = stored[0]
        self.assertEqual(w["id"], wid)
        self.assertEqual(w["path"], "/stripe/events")
        self.assertEqual(w["query"], "source=test")
        self.assertEqual(w["body"], body.decode())
        self.assertRegex(w["received_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
        stored_headers = {h["name"].lower(): h["value"] for h in w["headers"]}
        self.assertEqual(stored_headers["authorization"], "[redacted]")
        self.assertEqual(stored_headers["stripe-signature"], "[redacted]")
        self.assertEqual(stored_headers["content-type"], "application/json")
        with open(os.path.join(self.data_dir, "webhooks.jsonl"), encoding="utf-8") as f:
            self.assertNotIn("sender-secret", f.read())

        deliveries = wait_for(lambda: len(relay.deliveries()) == 3 and relay.deliveries(), what="3 deliveries")
        by_dest = {d["destination"]: d for d in deliveries}
        self.assertEqual((by_dest[flaky.url]["ok"], by_dest[flaky.url]["attempts"]), (True, 3))
        self.assertEqual((by_dest[healthy.url]["ok"], by_dest[healthy.url]["attempts"]), (True, 1))
        self.assertEqual((by_dest[down.url]["ok"], by_dest[down.url]["attempts"]), (False, 4))
        self.assertEqual(by_dest[down.url]["status"], 503)

        self.assertEqual(len(flaky.requests()), 3)
        self.assertEqual(len(healthy.requests()), 1)
        self.assertEqual(len(down.requests()), 4)
        got = healthy.requests()[0]
        self.assertEqual(base64.b64decode(got["body_b64"]), body)
        self.assertEqual(got["path"], "/in")
        self.assertEqual(got["headers"]["content-type"], "application/json")
        self.assertEqual(got["headers"]["stripe-signature"], "t=1,v1=abc")
        self.assertEqual(got["headers"]["authorization"], "Bearer sender-secret")
        self.assertEqual(got["headers"]["x-webhook-relay-id"], wid)
        self.assertEqual(got["headers"]["x-webhook-relay-path"], "/stripe/events")

        out = relay.output()
        self.assertIn(f"received POST /stripe/events ({len(body)} bytes) as {wid}", out)
        self.assertIn(f"forwarded {wid} -> {flaky.url}: ok 200 after 3 attempts", out)
        self.assertIn(f"forwarded {wid} -> {healthy.url}: ok 200 after 1 attempt", out)
        self.assertIn(f"forwarded {wid} -> {down.url}: FAILED after 4 attempts (destination answered 503)", out)

        self.assertEqual(request("GET", relay.base + "/webhooks")[0], 401)
        self.assertEqual(request("GET", relay.base + "/webhooks", headers={"Authorization": "Bearer nope"})[0], 401)
        status, _, listed = request("GET", relay.base + "/webhooks", headers={"Authorization": "Bearer " + TOKEN})
        self.assertEqual(status, 200)
        listing = json.loads(listed)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["webhooks"][0]["webhook"]["id"], wid)
        self.assertEqual(len(listing["webhooks"][0]["deliveries"]), 3)

    def test_binary_body_round_trips(self):
        healthy = self.sink()
        relay = self.relay([healthy.url])
        body = bytes(range(256))
        status, _, _ = request("POST", relay.base + "/bin", body, {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 202)
        wait_for(lambda: healthy.requests(), what="forward")
        self.assertEqual(base64.b64decode(healthy.requests()[0]["body_b64"]), body)
        w = relay.webhooks()[0]
        self.assertEqual(w["body_encoding"], "base64")
        self.assertEqual(base64.b64decode(w["body"]), body)
        self.assertEqual(w["body_bytes"], 256)

    def test_restart_keeps_history_and_continues_ids(self):
        relay = self.relay([], token=None)
        self.assertEqual(request("POST", relay.base + "/a", b"1")[0], 202)
        self.assertEqual(relay.stop(), 0)
        self.assertIn("stopped", relay.output())
        self.assertIn("webhooks are stored only", relay.output())
        self.assertIn("warning: no token set", relay.output())

        again = self.relay([], token=None)
        status, _, answer = request("POST", again.base + "/b", b"2")
        self.assertEqual(status, 202)
        self.assertTrue(json.loads(answer)["id"].endswith("_2"))
        status, _, listed = request("GET", again.base + "/webhooks?limit=10")
        self.assertEqual(status, 200)
        listing = json.loads(listed)
        self.assertEqual(listing["total"], 2)
        self.assertEqual([x["webhook"]["path"] for x in listing["webhooks"]], ["/b", "/a"])

    def test_refuses_a_bad_destination(self):
        proc = subprocess.run(
            [BINARY, "--to", "ftp://x.test", "--data-dir", self.data_dir],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("destination must start with http:// or https://", proc.stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BINARY = os.path.abspath(sys.argv.pop(1))
    if not os.access(BINARY, os.X_OK):
        sys.exit(f"relay binary not found at {BINARY}; run: blood build -o build/blood-webhooks")
    unittest.main(verbosity=2)
