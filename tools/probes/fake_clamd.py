"""A stand-in for clamd on 127.0.0.1 for the probes: the app talks to it exactly as to ClamAV (CLAMAV_HOST/PORT).

INSTREAM answers "stream: OK", or FOUND for the EICAR test string. A stream holding PROBE-SLOW-SCAN is answered only
after the given delay (so a probe can kill the files worker in the middle of a scan), and one holding
PROBE-SCANNER-ERROR gets an ERROR answer. Every scan is appended to .runtime/probes/clamd.scans (time, size, verdict),
so a probe can count how many times one file was scanned.

    python tools/probes/fake_clamd.py [port] [slow_seconds]
"""

import hashlib
import socketserver
import struct
import sys
import time
from pathlib import Path

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 13310
SLOW = float(sys.argv[2]) if len(sys.argv) > 2 else 20
LOG = Path(__file__).resolve().parents[2] / ".runtime" / "probes" / "clamd.scans"
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        first = self.rfile.read(1)
        if not first:
            return
        end = b"\0" if first == b"z" else b"\n"
        command = b""
        while True:
            ch = self.rfile.read(1)
            if not ch or ch == end:
                break
            command += ch
        command = command.lstrip(b"n").decode(errors="replace")
        if command == "PING":
            self.wfile.write(b"PONG\n")
            return
        if command == "VERSION":
            self.wfile.write(time.strftime("ClamAV 1.4.0/27000/%a %b %d %H:%M:%S %Y\n").encode())
            return
        if command != "INSTREAM":
            self.wfile.write(b"UNKNOWN COMMAND\n")
            return
        data = bytearray()
        while True:
            head = self.rfile.read(4)
            if len(head) < 4:
                return
            (size,) = struct.unpack("!L", head)
            if size == 0:
                break
            data += self.rfile.read(size)
        raw = bytes(data)
        if b"PROBE-SLOW-SCAN" in raw:
            time.sleep(SLOW)
        if EICAR in raw:
            answer = "stream: Eicar-Test-Signature FOUND"
        elif b"PROBE-SCANNER-ERROR" in raw:
            answer = "stream: probe ERROR"
        else:
            answer = "stream: OK"
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.time():.3f} {len(raw)} {hashlib.sha256(raw).hexdigest()} {answer.split()[-1]}\n")
        self.wfile.write(answer.encode() + b"\n")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with Server(("127.0.0.1", PORT), Handler) as server:
        server.serve_forever()
