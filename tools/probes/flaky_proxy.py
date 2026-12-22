"""A TCP proxy for the probes that can fail the way a network does: pass everything, cut a request after N bytes
(mid-upload), or deliver the whole request and drop the answer (the server did the work, the client never hears).

    proxy = FlakyProxy(listen_port, target_port); proxy.mode = ("cut", 50_000) | ("drop_answer",) | ("pass",)
"""

import socket
import struct
import sys
import threading

LINGER_RST = struct.pack("HH", 1, 0) if sys.platform == "win32" else struct.pack("ii", 1, 0)


class FlakyProxy:
    def __init__(self, listen_port, target_port, host="127.0.0.1"):
        self.target = (host, target_port)
        self.mode = ("pass",)
        self.events = []
        self.server = socket.create_server((host, listen_port))
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.server.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn, self.mode), daemon=True).start()

    def _handle(self, client, mode):
        upstream = socket.create_connection(self.target)
        sent = 0

        def answers():
            try:
                while True:
                    data = upstream.recv(65536)
                    if not data:
                        break
                    if mode[0] == "drop_answer":  # the server answered; the line drops before anyone hears it
                        self.events.append("dropped")
                        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_RST)
                        break
                    client.sendall(data)
            except OSError:
                pass
            finally:
                for s in (client, upstream):
                    try:
                        s.close()
                    except OSError:
                        pass

        back = threading.Thread(target=answers, daemon=True)
        back.start()
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                if mode[0] == "cut" and sent + len(data) > mode[1]:
                    upstream.sendall(data[: max(0, mode[1] - sent)])
                    self.events.append("cut")
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_RST)
                    client.close()
                    upstream.close()
                    return
                upstream.sendall(data)
                sent += len(data)
            upstream.shutdown(socket.SHUT_WR)
        except OSError:
            pass
