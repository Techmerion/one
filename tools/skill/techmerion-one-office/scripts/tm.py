"""Techmerion One from the command line, for the office's agent or a person: the agent connector's tools without an MCP
host.

Every tool of tools/office_mcp.py by the same name and with the same arguments, so an agent that knows the connector
knows this, and a CSV from Excel for the tools that send to many clients. A tool that sends or changes something at a
client only shows what it would send unless --send is given.

    python tm.py check                       the address, the key's office and scopes (the key is never shown)
    python tm.py tools                       every tool, and whether it sends
    python tm.py list_clients '{"needs_attention": true}'
    python tm.py client_status 123456789     a tool that takes only `afm` takes it bare
    python tm.py send_deadlines @items.json  arguments from a file
    python tm.py send_deadlines --csv vat.csv --key-prefix vat-2026-10           preview
    python tm.py send_deadlines --csv vat.csv --key-prefix vat-2026-10 --send    sent
    python tm.py send_deadlines --csv vat.csv --key-prefix vat-2026-10 --send --confirm <code>
                                             sent only if it is the send the preview showed under that code
    python tm.py mcp-config                  the entry an MCP host needs, with this computer's paths
    python tm.py mcp-config --split          two entries: one that only reads, one that only sends

Settings: the connector's environment variables (TECHMERION_URL, TECHMERION_KEY_FILE, TECHMERION_SEND_FOLDER,
TECHMERION_DOWNLOAD_FOLDER, TECHMERION_TOOLS, and the myDATA report runner's MYDATA_REPORTS_ROOT and
MYDATA_CLIENTS_FILE), or the same names in a JSON file at TECHMERION_CONFIG, by default ~/.techmerion/office.json; the
environment wins. Standard library only (Python 3.9 or later)."""

import csv
import importlib.util
import io
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS = (
    "TECHMERION_URL",
    "TECHMERION_KEY_FILE",
    "TECHMERION_SEND_FOLDER",
    "TECHMERION_DOWNLOAD_FOLDER",
    "TECHMERION_TOOLS",
    "MYDATA_REPORTS_ROOT",
    "MYDATA_CLIENTS_FILE",
)
# Tools that send to clients or change what they see; download_file only writes on this computer.
SENDS = {
    "send_numbers",
    "set_figures_period",
    "send_deadlines",
    "send_messages",
    "send_file",
    "send_mydata_reports",
    "ask_for_documents",
    "close_document_requests",
}
CSV_TOOLS = (
    "send_numbers",
    "set_figures_period",
    "send_deadlines",
    "send_messages",
    "ask_for_documents",
    "close_document_requests",
)


def connector():
    """tools/office_mcp.py: beside this script in the skill's zip, else in the repository this skill lives in."""
    for path in (
        os.environ.get("TECHMERION_CONNECTOR"),
        HERE / "office_mcp.py",
        HERE.parents[2] / "office_mcp.py",
    ):
        if path and Path(path).is_file():
            spec = importlib.util.spec_from_file_location("office_mcp", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise SystemExit("office_mcp.py not found: set TECHMERION_CONNECTOR to its path")


def load_settings():
    """The settings file's values under the environment's own: the key file is a path, never the key itself."""
    path = Path(
        os.environ.get("TECHMERION_CONFIG") or Path.home() / ".techmerion" / "office.json"
    ).expanduser()
    if path.is_file():
        saved = json.loads(path.read_text(encoding="utf-8-sig"))
        for name in SETTINGS:
            if saved.get(name) and not os.environ.get(name):
                os.environ[name] = str(saved[name])


# CSV: one row per item; ask_for_documents and send_numbers join the rows of one request or one client --------------


def read_csv(path):
    try:
        data = Path(path).read_bytes()
    except OSError as error:  # a mistyped path, or the file still open in Excel: in words, no traceback
        raise SystemExit(
            f"{path}: cannot be read ({error.strerror or error.__class__.__name__}); nothing was sent"
        )
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel's plain «CSV (Comma delimited)» on a Greek Windows writes cp1253, which is not UTF-8 once a cell
        # holds a Greek letter.
        try:
            text = data.decode("cp1253")
        except UnicodeDecodeError:
            raise SystemExit(
                f"{path}: neither UTF-8 nor Greek Windows text. In Excel, save it as «CSV UTF-8»; nothing was sent"
            )
    # Greek Excel saves with «;», other setups with «,»: the header says which.
    delimiter = ";" if text.split("\n", 1)[0].count(";") > text.split("\n", 1)[0].count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = next(reader, None)
    if not header or not any((cell or "").strip() for cell in header):
        raise SystemExit(f"{path}: no header row")
    # Validate normalized headings before constructing row dicts: duplicate columns (including case variants
    # such as `income` and `INCOME`) would silently keep only the last value.
    names = [(cell or "").strip().lower() for cell in header]
    counts = {}
    for name in names:
        if name:
            counts[name] = counts.get(name, 0) + 1
    for name, count in counts.items():
        if count > 1:
            raise SystemExit(f"{path}: duplicate column `{name}` ({count} times); nothing was sent")
    rows = []
    for number, cells in enumerate(reader, start=2):
        if not any((cell or "").strip() for cell in cells):
            continue
        if len(cells) > len(names) and any((cell or "").strip() for cell in cells[len(names) :]):
            raise SystemExit(f"{path}: row {number}: extra column without a header; nothing was sent")
        row = {}
        for index, name in enumerate(names):
            value = (cells[index] if index < len(cells) else "").strip()
            if not name:
                if value:
                    raise SystemExit(
                        f"{path}: row {number}: value under an empty column header; nothing was sent"
                    )
                continue
            row[name] = value
        if any(row.values()):
            rows.append((number, row))
    if not rows:
        raise SystemExit(f"{path}: no rows under the header")
    return rows


def afm_of(number, row):
    afm = re.sub(r"\D", "", row.get("afm", ""))
    afm = afm.zfill(9) if 0 < len(afm) < 9 else afm  # Excel drops a ΑΦΜ's leading zeros
    if len(afm) != 9:
        raise SystemExit(f"row {number}: `afm` must be a client's ΑΦΜ, 9 digits")
    return afm


def key_of(number, row, afm, prefix):
    key = row.get("key") or (f"{prefix}-{afm}" if prefix else "")
    if not key:
        raise SystemExit(f"row {number}: no `key`: add the column or give --key-prefix")
    return key


def amount(value, number=None, field="amount"):
    """Emit plain euro strings with at most two decimal places for core.validation.euro_amount."""
    raw = re.sub(r"[\s€]", "", value)
    # Never change a comma to a dot until the cents are verified. The server reads
    # 12.340 as Greek thousands, whereas it rejects the decimal input 12,340.
    if re.fullmatch(r"-?\d{1,3}(?:\.\d{3}){1,3}(?:,\d{1,2})?", raw):
        raw = raw.replace(".", "")
    elif re.fullmatch(r"-?\d{1,3}(?:,\d{3}){1,3}\.\d{1,2}", raw):
        raw = raw.replace(",", "")
    if not re.fullmatch(r"-?\d{1,12}(?:[.,]\d{1,2})?", raw) or (raw.startswith("-") and field != "vat"):
        where = f"row {number}, " if number is not None else ""
        raise SystemExit(
            f"{where}column `{field}` has an invalid euro amount. "
            "Use up to 12 whole digits and at most two decimals. Only VAT can be negative. "
            "The sheet was rejected and nothing was sent."
        )
    return raw.replace(",", ".")


def days(number, value):
    try:
        return [int(part) for part in re.split(r"[\s,;/]+", value) if part] if value else None
    except ValueError:
        raise SystemExit(
            f"row {number}: `reminders` must be whole numbers of days, e.g. 7,2 (found: {value}); nothing was sent"
        )


def own_key(number, afm, key, seen):
    """One deadline, payment or message per key at a client: a second row with the first one's key (--key-prefix
    gives every row of a client the same one) would be answered with the first, and one of the two never saved."""
    first = seen.setdefault((afm, key), number)
    if first != number:
        raise SystemExit(
            f"rows {first} and {number}: the same key ({key}) for the same client ({afm}). "
            "Add a `key` column with a different key in each row; nothing was sent"
        )
    return key


def items_from_csv(tool, rows, prefix):
    items, joined, seen = [], {}, {}
    for number, row in rows:
        afm = afm_of(number, row)
        if tool == "send_numbers":
            # A quarter instead of a month for a client set to quarters; an empty income is income not confirmed yet.
            month = {"quarter": row["quarter"]} if row.get("quarter") else {"month": row.get("month", "")}
            period = month.get("quarter") or month.get("month")
            first = seen.setdefault((afm, period), number)
            if first != number:
                # Both rows were sent in their order, and the later one's figures replaced the first's without a word.
                raise SystemExit(
                    f"rows {first} and {number}: the same period ({period}) twice for the same client ({afm}). "
                    "Keep one row for each month or quarter; nothing was sent"
                )
            month["expenses"] = amount(row.get("expenses", ""), number, "expenses")
            for name in ("income", "vat"):
                if row.get(name):
                    month[name] = amount(row[name], number, name)
            if row.get("as_of"):
                month["as_of"] = row["as_of"]
            if afm not in joined:
                joined[afm] = {"afm": afm, "months": []}
                items.append(joined[afm])
            joined[afm]["months"].append(month)
        elif tool == "set_figures_period":
            items.append({"afm": afm, "figures_period": row.get("figures_period", "")})
        elif tool == "close_document_requests":
            try:
                revision = int(row.get("revision") or 0)
            except ValueError:
                raise SystemExit(
                    f"row {number}: `revision` must be a whole number, as client_status shows it; nothing was sent"
                )
            item = {"afm": afm, "line": row.get("line", ""), "revision": revision}
            action = (row.get("action") or "").strip().lower()
            if action not in ("", "close", "drop"):
                raise SystemExit(
                    f"row {number}: `action` must be close (the office has the client's answer) or drop (the "
                    f"office needs the document no longer); found: {action}; nothing was sent"
                )
            if action:
                item["action"] = action
            items.append(item)
        elif tool == "send_messages":
            key = own_key(number, afm, key_of(number, row, afm, prefix), seen)
            items.append({"afm": afm, "key": key, "body": row.get("body", "")})
        elif tool == "send_deadlines":
            if (row.get("amount") or row.get("code")) and not row.get("category"):
                # Sent like this, the server kept a plain deadline and dropped the amount and the code.
                raise SystemExit(
                    f"row {number}: `amount` or `code` without `category` (vat, fmy, efka, income_tax, enfia, "
                    "other); nothing was sent"
                )
            item = {"afm": afm, "key": own_key(number, afm, key_of(number, row, afm, prefix), seen)}
            for name in ("title", "action_text", "due_date", "due_at", "category", "code"):
                if row.get(name):
                    item[name] = row[name]
            if row.get("amount"):
                item["amount"] = amount(row["amount"], number)
            if row.get("reminders"):
                item["reminders"] = days(number, row["reminders"])
            items.append(item)
        elif tool == "ask_for_documents":
            key = key_of(number, row, afm, prefix)
            line = {name: row[name] for name in ("title", "period", "note") if row.get(name)}
            # One request has one date and one set of reminders: its rows say the same, or only the first says it.
            terms = {name: row[name] for name in ("due_date", "due_at") if row.get(name)}
            if row.get("reminders"):
                terms["reminders"] = days(number, row["reminders"])
            if (afm, key) not in joined:
                joined[afm, key] = {"afm": afm, "key": key, "lines": [], **terms}
                seen[afm, key] = number
                items.append(joined[afm, key])
            else:
                for name, value in terms.items():
                    if joined[afm, key].get(name) != value:
                        # The first row's date and reminders were sent and this row's were dropped without a word.
                        raise SystemExit(
                            f"rows {seen[afm, key]} and {number}: one request ({key}) for the same client ({afm}) "
                            f"with two different `{name}`. Give the rows of one request the same `{name}`, or a "
                            "`key` column with a key for each request; nothing was sent"
                        )
            joined[afm, key]["lines"].append(line)
    return {"items": items}


# The command line ---------------------------------------------------------------------------------------------------


def arguments_from(text, tool, schema):
    if text is None:
        return {}
    if text.startswith("@"):
        try:
            text = Path(text[1:]).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            raise SystemExit(
                f"{text[1:]}: cannot be read ({getattr(error, 'strerror', None) or error.__class__.__name__}); "
                "nothing was sent"
            )
    if re.fullmatch(r"\d{9}", text) and "afm" in schema.get("properties", {}):
        return {"afm": text}
    try:
        value = json.loads(text)
    except ValueError:
        raise SystemExit(
            f'{tool}: the arguments are not JSON (an object like {{"afm": "123456789"}}, or @file.json)'
        )
    if not isinstance(value, dict):
        raise SystemExit(f"{tool}: the arguments are a JSON object")
    return value


def preview(tool, arguments):
    """What --send would send, by client, and nothing sent."""
    items = arguments.get("items") if isinstance(arguments.get("items"), list) else [arguments]
    clients = sorted({item.get("afm") for item in items if isinstance(item, dict)} - {None})
    return {
        "preview": True,
        "tool": tool,
        "items": len(items),
        "clients": len(clients),
        "first": items[:3],
        "to_send": "run the same command again with --send",
    }


def summary(result):
    """One line for a person: how many were done, separate totals when present, and each failed item's reason."""
    if not isinstance(result, dict) or "of" not in result:
        return None
    if result.get("refused"):
        return f"refused ({result.get('error')}): {result.get('message', '')}".rstrip()
    head = f"done {result.get('done', 0)} of {result['of']}"
    totals = result.get("totals")
    if isinstance(totals, dict):
        head += (
            f" (files={totals.get('files_accepted', 0)}, "
            f"figures={totals.get('figures_accepted', 0)}, "
            f"visible={totals.get('visible_now', 0)}, "
            f"checks={totals.get('after_checks', 0)}, "
            f"review={totals.get('awaiting_office_review', 0)})"
        )
    refused = []
    for item in result.get("results", []):
        if item.get("ok"):
            continue
        who = item.get("client") or item.get("afm") or "?"
        if item.get("error"):
            detail = f"{item.get('error')} {item.get('message', '')}".rstrip()
        else:
            parts = []
            if isinstance(item.get("file"), dict):
                parts.append(f"file={item['file'].get('status')}")
            if isinstance(item.get("figures"), dict):
                f_info = item["figures"]
                f_err = f_info.get("error") or f_info.get("reason")
                parts.append(f"figures={f_info.get('status')}" + (f"({f_err})" if f_err else ""))
            detail = ", ".join(parts) or "failed"
        refused.append(f"  {who}: {detail}")
    return "\n".join([head] + refused)


def mcp_config(mcp, split=False):
    """The host's entry for the connector. Split: one entry that only reads, under a key with reading
    permissions, which the host may allow without asking; and one that only sends, under its own key, where the
    host asks a person before every call and each send carries the code of its own preview."""
    entry = {
        "command": sys.executable,
        "args": [str(Path(mcp.__file__).resolve())],
        "env": {name: os.environ[name] for name in SETTINGS if os.environ.get(name)},
    }
    entry["env"].setdefault("TECHMERION_URL", "<the app's address>")
    entry["env"].setdefault("TECHMERION_KEY_FILE", "<a file only the office's account reads>")
    if not split:
        return {"mcpServers": {"techmerion-office": entry}}
    reads = {**entry, "env": {**entry["env"], "TECHMERION_TOOLS": "read"}}
    sends = {**entry, "env": {**entry["env"], "TECHMERION_TOOLS": "send"}}
    reads["env"]["TECHMERION_KEY_FILE"] = "<a file with the reading key>"
    sends["env"]["TECHMERION_KEY_FILE"] = "<a file with the sending key>"
    reads["env"].pop("TECHMERION_SEND_FOLDER", None)  # the reading entry sends no file
    return {"mcpServers": {"techmerion-office": reads, "techmerion-office-send": sends}}


def main(argv):
    load_settings()
    mcp = connector()
    tools = {name: (title, schema) for name, title, _description, schema, _hints in mcp.TOOLS}
    words = [word for word in argv if not word.startswith("--")]
    send = "--send" in argv

    def option(name):
        return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None

    if not words or words[0] in ("help", "-h"):
        print(__doc__)
        return 0
    command = words[0]
    if command == "tools":
        for name, (title, _schema) in tools.items():
            print(f"{name:26} {'sends ' if name in SENDS else 'reads '} {title}")
        return 0
    if command == "mcp-config":
        print(json.dumps(mcp_config(mcp, "--split" in argv), ensure_ascii=False, indent=1))
        return 0
    api = mcp.configured()
    if command == "check":
        try:
            key = mcp.whoami(api, {})
        except (
            mcp.Refused,
            OSError,
        ) as error:  # a refused key or no answer: the reason in words, no traceback
            print(f"{api.base}: {str(error) or error.__class__.__name__}", file=sys.stderr)
            return 1
        print(json.dumps({"url": api.base, "key": key}, ensure_ascii=False, indent=1))
        return 0
    if command not in tools:
        raise SystemExit(f"Unknown command {command}: python tm.py tools lists them")
    if option("--csv"):
        if command not in CSV_TOOLS:
            raise SystemExit(f"--csv is for {', '.join(CSV_TOOLS)}")
        arguments = items_from_csv(command, read_csv(option("--csv")), option("--key-prefix"))
    else:
        rest = [
            word
            for word in words[1:]
            if word not in (option("--csv"), option("--key-prefix"), option("--confirm"))
        ]
        arguments = arguments_from(rest[0] if rest else None, command, tools[command][1])
    if command == "send_mydata_reports":
        if not send:
            arguments = {
                **arguments,
                "preview": True,
            }  # the connector's own preview: what each client would get
        elif "preview" not in arguments:
            arguments = {**arguments, "preview": False}
    elif command in SENDS and not send:
        shown = preview(command, arguments)
        if command in getattr(mcp, "BOUND", ()):
            # The connector's own preview: it refuses what the send would refuse, sends nothing, and gives the code
            # of exactly this send.
            checked = mcp.call_tool(api, {"name": command, "arguments": {**arguments, "preview": True}})
            if checked.get("isError"):
                print(checked["content"][0]["text"], file=sys.stderr)
                return 1
            shown["confirm"] = json.loads(checked["content"][0]["text"])["confirm"]
            if getattr(api, "tools", "all") == "send":
                shown["to_send"] = "run the same command again with --send --confirm " + shown["confirm"]
        print(json.dumps(shown, ensure_ascii=False, indent=1))
        return 0
    elif option("--confirm") and command in getattr(mcp, "BOUND", ()):
        arguments = {**arguments, "confirm": option("--confirm")}
    answer = mcp.call_tool(api, {"name": command, "arguments": arguments})
    text = answer["content"][0]["text"]
    print(text)
    try:
        line = summary(json.loads(text))
    except ValueError:
        line = None
    if line:
        print(line, file=sys.stderr)
    return 1 if answer.get("isError") else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
