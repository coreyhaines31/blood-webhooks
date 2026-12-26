#!/usr/bin/env python3
"""A local webhook destination for tests and manual runs. Standard library only.

As a script it listens on 127.0.0.1, prints the port it bound on its first line
(pass --port 0 for any free port), and prints one JSON line per request it gets.
With --fail-first N, the first N requests get 500 and later ones 200. With
--status S, every request gets S.

    python3 tests/fixtures/sink.py --port 9000

The end-to-end tests import start_sink() to run one in-process.
"""

import argparse
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Sink:
    """A running destination and the requests it has received."""

    def __init__(self, server, thread, requests, lock):
        self.server = server
        self.thread = thread
        self._requests = requests
        self._lock = lock

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/in"

    def requests(self) -> list:
        with self._lock:
            return list(self._requests)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def start_sink(port: int = 0, fail_first: int = 0, status: int = 0, on_request=None) -> Sink:
    lock = threading.Lock()
    requests: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            with lock:
                n = len(requests) + 1
                if status:
                    answer = status
                elif n <= fail_first:
                    answer = 500
                else:
                    answer = 200
                record = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body_b64": base64.b64encode(body).decode("ascii"),
                    "status": answer,
                }
                requests.append(record)
            if on_request:
                on_request(record)
            self.send_response(answer)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return Sink(server, thread, requests, lock)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--fail-first", type=int, default=0)
    parser.add_argument("--status", type=int, default=0)
    args = parser.parse_args()

    def show(record: dict) -> None:
        body = base64.b64decode(record["body_b64"]).decode("utf-8", "replace")
        print(json.dumps({"status": record["status"], "path": record["path"], "body": body}), flush=True)

    sink = start_sink(args.port, args.fail_first, args.status, on_request=show)
    print(sink.port, flush=True)
    try:
        sink.thread.join()
    except KeyboardInterrupt:
        sink.stop()


if __name__ == "__main__":
    main()
