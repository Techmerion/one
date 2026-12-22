"""ClamAV's own protocol, spoken directly (clamd's INSTREAM, PING, VERSION): the `clamd` package it replaces was last
released in 2014 and wrote with send(), which may send part of a chunk."""

import socket
import struct

CHUNK = 64 * 1024  # well under clamd's StreamMaxLength


class Scanner:
    def __init__(self, host, port, timeout=60):
        self.host, self.port, self.timeout = host, int(port), timeout

    def _ask(self, command, body=None):
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.sendall(b"z" + command + b"\0")
            if body is not None:
                while chunk := body.read(CHUNK):
                    sock.sendall(struct.pack("!L", len(chunk)) + chunk)
                sock.sendall(struct.pack("!L", 0))
            answer = b""
            while not answer.endswith((b"\0", b"\n")):
                part = sock.recv(4096)
                if not part:
                    break
                answer += part
        return answer.rstrip(b"\0\n").decode("utf-8", "replace").strip()

    def ping(self):
        return self._ask(b"PING")

    def version(self):
        return self._ask(b"VERSION")

    def instream(self, stream):
        """{"stream": (status, signature)}: ("OK", None), ("FOUND", name) or ("ERROR", message), as `clamd` gave."""
        answer = self._ask(b"INSTREAM", stream)
        verdict = answer.split(": ", 1)[1] if answer.startswith("stream: ") else answer
        for status in ("FOUND", "ERROR"):
            if verdict.endswith(" " + status):
                return {"stream": (status, verdict[: -len(status) - 1])}
        return {"stream": ("OK", None) if verdict == "OK" else ("ERROR", verdict)}
