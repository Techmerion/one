"""Do slow requests hold up fast ones? A check of the web server's worker model, standard library only.

It opens a few connections to the server and sends each a request a byte at a time, never finishing it (a visitor on
a very bad line: the simplest thing that keeps a worker busy from outside), asks for /health/ again and again while
they hang, and says how long the answers took.

With gunicorn's sync workers, as the app ran until November 2026 (--workers 2), two such connections stop every
answer until the server gives up on them. With the threaded worker (--worker-class gthread --workers 1 --threads 8)
the answers keep coming, as long as fewer connections hang than there are threads.

Run it next to gunicorn, over plain HTTP: behind the edge (nginx) a slow visitor never reaches the app, so through the
public address it shows nothing. On the server, inside the app's container:

    docker compose -f deploy/compose.production.yml exec app python tools/slow_request_check.py

Locally, against whatever listens on 127.0.0.1:8000:

    python tools/slow_request_check.py [--port 8000] [--slow 4] [--seconds 10]

It changes nothing: the slow requests are never completed, and /health/ only answers. Exit code 0 when every answer
came within --limit seconds, 1 when one did not."""

import argparse
import http.client
import os
import socket
import sys
import threading
import time


def health(host, port, name, limit):
    """Seconds until /health/ answered, and its status; (None, why) when it did not within `limit`."""
    started = time.monotonic()
    connection = http.client.HTTPConnection(host, port, timeout=limit)
    try:
        # The app in production redirects plain HTTP unless its proxy says the visitor came over HTTPS.
        connection.request("GET", "/health/", headers={"Host": name, "X-Forwarded-Proto": "https"})
        status = connection.getresponse().status
        return time.monotonic() - started, status
    except (OSError, http.client.HTTPException) as error:
        return None, type(error).__name__
    finally:
        connection.close()


def hang(host, port, name, until, opened):
    """One request that never ends: its first line, then one more byte of a header every half second."""
    try:
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(f"GET /health/ HTTP/1.1\r\nHost: {name}\r\nX-Slow: ".encode())
            opened.append(1)
            while time.monotonic() < until:
                sock.sendall(b"a")
                time.sleep(0.5)
    except OSError:
        pass  # the server gave up on it, which is its right


def ask(host, port, name, limit, seconds):
    answers = []
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        answers.append(health(host, port, name, limit))
        time.sleep(0.25)
    return answers


def report(label, answers):
    took = [seconds for seconds, _status in answers if seconds is not None]
    lost = [why for seconds, why in answers if seconds is None]
    statuses = sorted({status for seconds, status in answers if seconds is not None})
    slowest = f"slowest {max(took) * 1000:.0f} ms" if took else "none answered"
    print(
        f"{label}: {len(took)} of {len(answers)} answered, {slowest}, status {statuses}"
        + (f", {len(lost)} without an answer ({', '.join(sorted(set(lost)))})" if lost else "")
    )
    return not lost


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--name",
        default=os.getenv("ALLOWED_HOSTS", "localhost").split(",")[0].strip() or "localhost",
        help="the Host header (by default the first of ALLOWED_HOSTS, as inside the container)",
    )
    parser.add_argument(
        "--slow", type=int, default=4, help="how many requests hang (fewer than the server's threads)"
    )
    parser.add_argument("--seconds", type=float, default=10, help="for how long")
    parser.add_argument("--limit", type=float, default=2, help="an answer later than this counts as none")
    args = parser.parse_args()
    target = (args.host, args.port, args.name)

    alone = ask(*target, args.limit, 2)
    if not report("Nothing else running", alone):
        print("The server does not answer /health/ even alone: nothing to compare.")
        return 1
    opened = []
    until = time.monotonic() + args.seconds + 2
    hanging = [
        threading.Thread(target=hang, args=(*target, until, opened), daemon=True) for _ in range(args.slow)
    ]
    for thread in hanging:
        thread.start()
    time.sleep(1)  # each has sent its first line and holds whatever the server gave it
    held = ask(*target, args.limit, args.seconds)
    fine = report(f"Slow requests hanging ({len(opened)})", held)
    print(
        "PASS: slow requests do not hold up the others."
        if fine
        else "FAIL: answers stopped while slow requests were hanging (sync workers, or more hanging than there are threads)."
    )
    return 0 if fine else 1


if __name__ == "__main__":
    sys.exit(main())
