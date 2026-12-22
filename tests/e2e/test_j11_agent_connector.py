"""Journey 11: the agent connector (tools/office_mcp.py) as an MCP host runs it, over standard input and output,
against the live app with a key from «Ρυθμίσεις γραφείου»: one read (list_clients) and one write (send_messages),
which the client then reads in the browser."""

import json
import subprocess
import sys

from .flows import make_key
from .stack import ORIGIN, ROOT


class Connector:
    def __init__(self, key_file, folder):
        env = {
            "TECHMERION_URL": ORIGIN,
            "TECHMERION_KEY_FILE": str(key_file),
            "TECHMERION_DOWNLOAD_FOLDER": str(folder),
            "PYTHONUTF8": "1",
            "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
        }
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "tools" / "office_mcp.py")],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.next_id = 0

    def notify(self, method, params=None):
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n"
        )
        self.process.stdin.flush()

    def call(self, method, params=None):
        self.next_id += 1
        self.process.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}},
                ensure_ascii=False,
            )
            + "\n"
        )
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        assert reply.get("id") == self.next_id, reply
        return reply

    def tool(self, name, arguments):
        reply = self.call("tools/call", {"name": name, "arguments": arguments})
        result = reply["result"]
        text = "\n".join(part.get("text", "") for part in result.get("content", []))
        return result, text

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)


def test_agent_connector_reads_and_writes(office, make_client, stack):
    client = make_client("desktop")
    _key_id, key = make_key(office.admin, "SYNTHETIC βοηθός Claude (MCP)")
    key_file = stack.dir / "office-mcp.key"
    key_file.write_text(key, encoding="utf-8")  # as the office keeps it: a file, never on screen
    connector = Connector(key_file, stack.dir / "downloads")
    try:
        hello = connector.call(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e", "version": "1"},
            },
        )
        assert hello["result"]["protocolVersion"] == "2025-06-18", hello
        connector.notify("notifications/initialized")
        tools = {t["name"] for t in connector.call("tools/list")["result"]["tools"]}
        assert {"list_clients", "send_messages", "read_messages", "send_file"} <= tools, tools

        result, text = connector.tool("list_clients", {})
        assert not result.get("isError"), text
        assert client.afm in text and client.name in text, text[:500]

        body = "Συνθετικό μήνυμα από τον βοηθό του γραφείου μέσω MCP."
        result, text = connector.tool(
            "send_messages", {"items": [{"afm": client.afm, "key": f"e2e-mcp-{client.afm}", "body": body}]}
        )
        assert not result.get("isError"), text
        # Sent again with the same key: not twice.
        result, text = connector.tool(
            "send_messages", {"items": [{"afm": client.afm, "key": f"e2e-mcp-{client.afm}", "body": body}]}
        )
        assert not result.get("isError"), text
        result, text = connector.tool("read_messages", {"afm": "12345678"})
        assert result.get("isError"), "a malformed ΑΦΜ comes back as a tool error the agent can read"
    finally:
        connector.close()
        key_file.unlink(missing_ok=True)
    assert key not in connector.process.stderr.read(), "the connector never prints its key"

    stack.wait_jobs()
    client.owner.goto(f"{client.path}messages/", shot="j11-01-client-reads-agent-message")
    page = client.owner.body()
    assert page.count(body) == 1 and "Το γραφείο · αυτόματο μήνυμα" in page
