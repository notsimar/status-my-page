#!/usr/bin/env python3
"""Combined sinks for the functional system-test pass.

HTTP 8099:
  GET  /health.txt -> 200 "OK HEALTHY"      (healthcheck target)
  POST /hook       -> records body to /tmp/notify_e2e/hook.log
SMTP 2526:
  accepts unauthenticated mail -> /tmp/notify_e2e/mail.log
"""
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

OUT = "/tmp/notify_e2e"
os.makedirs(OUT, exist_ok=True)
BODY = b"OK HEALTHY"


class Sink(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health.txt":
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8", "replace")
        with open(os.path.join(OUT, "hook.log"), "a") as f:
            f.write(json.dumps({"path": self.path,
                                "signature": self.headers.get("X-SMP-Signature", ""),
                                "body": body}) + "\n")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):   # noqa: A002
        pass


def smtp_sink():
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 2526))
    srv.listen(5)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_serve_smtp, args=(conn,), daemon=True).start()


def _serve_smtp(conn):
    with conn:
        f = conn.makefile("rwb")
        f.write(b"220 sys-sink ESMTP\r\n")
        f.flush()
        in_data, buf = False, []
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                if in_data:
                    if line.strip() == b".":
                        in_data = False
                        with open(os.path.join(OUT, "mail.log"), "ab") as fh:
                            fh.write(b"".join(buf) + b"\n---8<---\n")
                        f.write(b"250 queued\r\n")
                    else:
                        buf.append(line)
                    f.flush()
                    continue
                cmd = line.strip().upper()
                if cmd.startswith((b"EHLO", b"HELO")):
                    f.write(b"250-sys\r\n250 OK\r\n")
                elif cmd.startswith(b"DATA"):
                    in_data, buf = True, []
                    f.write(b"354 go ahead\r\n")
                elif cmd.startswith(b"QUIT"):
                    f.write(b"221 bye\r\n")
                    f.flush()
                    break
                else:
                    f.write(b"250 OK\r\n")
                f.flush()
        except OSError:
            pass


if __name__ == "__main__":
    threading.Thread(target=smtp_sink, daemon=True).start()
    print("sinks ready: http 8099, smtp 2526", flush=True)
    HTTPServer(("127.0.0.1", 8099), Sink).serve_forever()
