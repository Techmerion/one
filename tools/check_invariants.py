"""Executable architecture, security, and contract invariant checks for Techmerion One.

Fast, zero-DB CI checks for rules stated in docs/SECURITY_INVARIANTS.md, docs/integrations/OFFICE_API.md
and docs/integrations/AI_BACKENDS.md. The documents stay the record; these checks stop the code drifting from them.

    python tools/check_invariants.py
"""

from __future__ import annotations

import ast
import csv
import importlib.util
import io
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GREEK_LETTER = re.compile(r"[Α-Ωα-ωάέήίόύώϊϋΐΰ]")
NORTON_URL_EXEC = re.compile(
    r"https?://.*(?:\b(?:bash|sh|powershell|python|iex|irm|iwr|curl|wget)\b|Invoke-(?:WebRequest|RestMethod))"
    r"|(?:\b(?:bash|sh|powershell|python|iex|irm|iwr|curl|wget)\b|Invoke-(?:WebRequest|RestMethod)).*https?://",
    re.IGNORECASE,
)


def _iter_py(dirs: tuple[str, ...], *, skip_migrations: bool = True):
    for rel in dirs:
        base = ROOT / rel
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            if skip_migrations and "migrations" in path.parts:
                continue
            yield path


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_scoped_tables_parity() -> list[str]:
    """TENANT-01: every tenant-scoped Django model must be registered in docs/SCOPED_TABLES.json."""
    errors: list[str] = []
    scoped_path = ROOT / "docs" / "SCOPED_TABLES.json"
    if not scoped_path.is_file():
        return ["missing docs/SCOPED_TABLES.json"]
    registered = set(json.loads(scoped_path.read_text(encoding="utf-8")))
    detected: set[str] = {"businesses_business"}
    for path in sorted((ROOT / "apps").glob("*/models.py")):
        app_label = path.parent.name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(base) for base in node.bases]
            src = ast.unparse(node)
            is_tenant = any("Tenant" in base for base in bases) or bool(
                re.search(r"\bbusiness\s*=\s*models\.(?:ForeignKey|OneToOneField)", src)
            )
            if is_tenant:
                detected.add(f"{app_label}_{node.name.lower()}")
    missing = sorted(detected - registered)
    extra = sorted(registered - detected)
    if missing:
        errors.append(f"TENANT-01: tenant models missing from docs/SCOPED_TABLES.json: {missing}")
    if extra:
        errors.append(f"TENANT-01: unknown tables listed in docs/SCOPED_TABLES.json: {extra}")
    return errors


def check_no_is_staff_in_app() -> list[str]:
    """TENANT-03: office access must use core.policy.office_capability, never Person.is_staff."""
    errors: list[str] = []
    for path in _iter_py(("apps", "core")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "is_staff":
                rel = path.relative_to(ROOT).as_posix()
                errors.append(f"TENANT-03: forbidden .is_staff access at {rel}:{node.lineno}")
    return errors


def check_csrf_exempt_boundary() -> list[str]:
    """CSRF exemptions are allowed only in core/http.py and core/office_api.py."""
    allowed = {"core/http.py", "core/office_api.py"}
    errors: list[str] = []
    for path in _iter_py(("apps", "core", "config")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "csrf_exempt":
                errors.append(f"CSRF: unexpected csrf_exempt in {rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and any(a.name == "csrf_exempt" for a in node.names):
                errors.append(f"CSRF: unexpected csrf_exempt import in {rel}:{node.lineno}")
    return errors


def check_no_webauthn_imports() -> list[str]:
    """DEVICE-01: passkeys/webauthn are retired; forbid webauthn imports in app code."""
    errors: list[str] = []
    for path in _iter_py(("apps", "core", "config")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                a.name == "webauthn" or a.name.startswith("webauthn.") for a in node.names
            ):
                errors.append(f"DEVICE-01: forbidden webauthn import at {rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and (
                node.module == "webauthn" or (node.module or "").startswith("webauthn.")
            ):
                errors.append(f"DEVICE-01: forbidden webauthn import at {rel}:{node.lineno}")
    return errors


def _extract_dict_keys(path: Path, target_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == target_name
                    and isinstance(node.value, ast.Dict)
                ):
                    return {
                        k.value
                        for k in node.value.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
    return set()


def check_office_api_contract() -> list[str]:
    """OFFICE-API: @key_endpoint views, assistant SCOPES, and config/urls.py api/office/ routes stay in sync."""
    errors: list[str] = []
    scopes = _extract_dict_keys(ROOT / "apps" / "businesses" / "assistant.py", "SCOPES")
    if not scopes:
        return ["OFFICE-API: could not parse SCOPES from apps/businesses/assistant.py"]

    api_path = ROOT / "core" / "office_api.py"
    api_tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
    key_views: dict[str, str] = {}
    for node in api_tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Name)
                and dec.func.id == "key_endpoint"
                and len(dec.args) >= 2
            ):
                ep_name = dec.args[0].value if isinstance(dec.args[0], ast.Constant) else None
                if not isinstance(ep_name, str):
                    errors.append(f"OFFICE-API: non-literal endpoint name on {node.name}")
                    continue
                key_views[node.name] = ep_name
                scope_arg = dec.args[1]
                declared: list[str] = []
                if isinstance(scope_arg, ast.Constant) and scope_arg.value is None:
                    pass
                elif isinstance(scope_arg, ast.Constant) and isinstance(scope_arg.value, str):
                    declared.append(scope_arg.value)
                elif isinstance(scope_arg, ast.Dict):
                    for val in scope_arg.values:
                        if isinstance(val, ast.Constant) and isinstance(val.value, str):
                            declared.append(val.value)
                        else:
                            errors.append(f"OFFICE-API: non-literal scope in dict on {node.name}")
                else:
                    errors.append(f"OFFICE-API: unsupported scope expression on {node.name}")
                for sc in declared:
                    if sc not in scopes:
                        errors.append(f"OFFICE-API: unknown scope {sc!r} on {node.name}")

    urls_path = ROOT / "config" / "urls.py"
    urls_tree = ast.parse(urls_path.read_text(encoding="utf-8"), filename=str(urls_path))
    url_views: set[str] = set()
    for node in ast.walk(urls_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "path"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith("api/office/")
        ):
            view_arg = node.args[1]
            if (
                isinstance(view_arg, ast.Attribute)
                and isinstance(view_arg.value, ast.Name)
                and view_arg.value.id == "office_api"
            ):
                url_views.add(view_arg.attr)
                if view_arg.attr not in key_views:
                    errors.append(
                        f"OFFICE-API: route {node.args[0].value!r} targets {view_arg.attr}, "
                        "which lacks @key_endpoint"
                    )
            else:
                errors.append(f"OFFICE-API: route {node.args[0].value!r} does not target office_api.*")

    unwired = sorted(set(key_views) - url_views)
    if unwired:
        errors.append(f"OFFICE-API: @key_endpoint views missing from config/urls.py: {unwired}")
    return errors


def check_mcp_and_cli_contract() -> list[str]:
    """MCP/CLI/Templates/Skill packaging parity + KEY-05 no raw urlopen in connector."""
    errors: list[str] = []
    mcp_path = ROOT / "tools" / "office_mcp.py"
    tm_path = ROOT / "tools" / "skill" / "techmerion-one-office" / "scripts" / "tm.py"
    builder_path = ROOT / "tools" / "build_office_skill.py"

    mcp_tree = ast.parse(mcp_path.read_text(encoding="utf-8"), filename=str(mcp_path))
    for node in ast.walk(mcp_tree):
        if isinstance(node, ast.Attribute) and node.attr == "urlopen":
            errors.append(f"KEY-05: direct urlopen call in tools/office_mcp.py:{node.lineno}")

    mcp = _load_module("tm_check_office_mcp", mcp_path)
    tm = _load_module("tm_check_tm_cli", tm_path)
    builder = _load_module("tm_check_skill_builder", builder_path)

    tool_names = [t[0] for t in mcp.TOOLS]
    if len(tool_names) != len(set(tool_names)):
        errors.append("MCP: duplicate tool names in TOOLS")
    if set(tool_names) != set(mcp.HANDLERS):
        errors.append(
            f"MCP: TOOLS vs HANDLERS mismatch: missing={sorted(set(tool_names) - set(mcp.HANDLERS))} "
            f"extra={sorted(set(mcp.HANDLERS) - set(tool_names))}"
        )
    for name, title, desc, schema, hints in mcp.TOOLS:
        if not title or not desc:
            errors.append(f"MCP: tool {name!r} missing title or description")
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            errors.append(
                f"MCP: tool {name!r} inputSchema must be strict object (additionalProperties=False)"
            )
        if not isinstance(hints, dict) or "readOnlyHint" not in hints:
            errors.append(f"MCP: tool {name!r} missing readOnlyHint annotation")

    write_tools = {t[0] for t in mcp.TOOLS if not t[4].get("readOnlyHint", False)} - {"download_file"}
    if write_tools != set(tm.SENDS):
        errors.append(
            f"CLI: tm.SENDS drift vs MCP write tools: missing={sorted(write_tools - set(tm.SENDS))} "
            f"extra={sorted(set(tm.SENDS) - write_tools)}"
        )
    if not set(tm.CSV_TOOLS) <= set(tm.SENDS):
        errors.append(
            f"CLI: tm.CSV_TOOLS not a subset of tm.SENDS: {sorted(set(tm.CSV_TOOLS) - set(tm.SENDS))}"
        )

    for arcname, src_path in builder.contents().items():
        if not Path(src_path).is_file():
            errors.append(f"SKILL-ZIP: missing source file for {arcname}: {src_path}")

    tdir = ROOT / "tools" / "skill" / "techmerion-one-office" / "templates"
    for csv_path in sorted(tdir.glob("*.csv")):
        raw = csv_path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            errors.append(f"TEMPLATE: {csv_path.name} is not valid UTF-8")
            continue
        rows = list(csv.reader(io.StringIO(text), delimiter=";"))
        if len(rows) < 2:
            errors.append(f"TEMPLATE: {csv_path.name} must have header and synthetic example row")
            continue
        headers = [h.strip().lower() for h in rows[0]]
        if any(not h for h in headers) or len(headers) != len(set(headers)):
            errors.append(f"TEMPLATE: {csv_path.name} has empty or duplicate headers: {headers}")
        if "afm" in headers and rows[1][headers.index("afm")] != "000000000":
            errors.append(f"TEMPLATE: {csv_path.name} example row must use synthetic AFM 000000000")

    return errors


def check_ai_backends_contract() -> list[str]:
    """EGRESS-05: Venice stays removed; compose deploy configs never enable disallowed backends."""
    errors: list[str] = []
    backends_src = (ROOT / "dgx" / "backends.py").read_text(encoding="utf-8")
    tree = ast.parse(backends_src, filename="dgx/backends.py")
    names_set: set[str] | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "NAMES" and isinstance(node.value, ast.Set):
                    names_set = {
                        e.value
                        for e in node.value.elts
                        if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    }
    if not names_set or "venice" in names_set:
        errors.append(f"EGRESS-05: unexpected dgx/backends.py NAMES={names_set}")
    for rel in ("deploy/compose.production.yml",):
        p = ROOT / rel
        if p.is_file():
            for ln, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if "LLM_BACKENDS" in line and ("venice" in line.lower() or "claude_cli" in line.lower()):
                    errors.append(f"EGRESS-05: disallowed backend enabled in {rel}:{ln}")
    return errors


def check_greek_domain_error_messages() -> list[str]:
    """Refusal messages given explicitly to DomainError in office API / obligations must be Greek words."""
    errors: list[str] = []
    targets = [
        ROOT / "core" / "office_api.py",
        ROOT / "core" / "state.py",
        *sorted((ROOT / "apps" / "obligations").glob("*.py")),
    ]
    for path in targets:
        if not path.is_file() or "migrations" in path.parts:
            continue
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "DomainError"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                msg = node.args[1].value
                code = (
                    node.args[0].value
                    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                    else ""
                )
                if msg == code or not GREEK_LETTER.search(msg):
                    errors.append(f"WORDS: non-Greek DomainError message at {rel}:{node.lineno}: {msg!r}")
    return errors


def check_markdown_hygiene() -> list[str]:
    """Active root/skill markdown files must be UTF-8 without BOM, without a download-and-run line, and within size limits."""
    errors: list[str] = []
    candidates = [
        ROOT / "AGENTS.md",
        ROOT / "README.md",
        ROOT / "tools" / "skill" / "techmerion-one-office" / "SKILL.md",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        raw = path.read_bytes()
        rel = path.relative_to(ROOT).as_posix()
        if raw.startswith(b"\xef\xbb\xbf"):
            errors.append(f"MD: UTF-8 BOM found in {rel}")
        text = raw.decode("utf-8")
        for ln, line in enumerate(text.splitlines(), 1):
            if NORTON_URL_EXEC.search(line):
                errors.append(f"MD: download-and-run pattern in {rel}:{ln}")
        if path.name == "SKILL.md" and len(raw) > 16_000:
            errors.append(f"MD: {rel} exceeds 16,000-byte budget ({len(raw)} B)")
    return errors


def check_each_error_fallback() -> list[str]:
    """Batch office API helper _each() must map bare codes via USER_MESSAGES with a NOT_DONE fallback."""
    api_path = ROOT / "core" / "office_api.py"
    tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_each":
            src = ast.unparse(node)
            if "USER_MESSAGES" not in src or "NOT_DONE" not in src or "e.message == e.code" not in src:
                return [
                    "WORDS: core/office_api.py:_each must normalize bare DomainError codes "
                    "(USER_MESSAGES.get(e.code, NOT_DONE) if e.message == e.code else e.message)"
                ]
            return []
    return ["WORDS: core/office_api.py missing _each() helper"]


def check_csrf_allowlist_sync() -> list[str]:
    """Every @key_endpoint name in core/office_api.py must match test_device.py CSRF-exempt allowlist."""
    api_path = ROOT / "core" / "office_api.py"
    api_tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
    declared: set[str] = set()
    for node in api_tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Name)
                and dec.func.id == "key_endpoint"
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                declared.add(dec.args[0].value)

    dev_path = ROOT / "tests" / "rules" / "test_device.py"
    dev_tree = ast.parse(dev_path.read_text(encoding="utf-8"), filename=str(dev_path))
    listed: set[str] = set()
    for node in dev_tree.body:
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "test_only_bearer_service_routes_are_exempt_from_csrf"
        ):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Set):
                    for elt in sub.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            if elt.value.startswith("office_api_"):
                                listed.add(elt.value)
    errors: list[str] = []
    missing = sorted(declared - listed)
    extra = sorted(listed - declared)
    if missing:
        errors.append(
            f"CSRF-ALLOWLIST: @key_endpoint names missing from test_device.py CSRF allowlist: {missing}"
        )
    if extra:
        errors.append(f"CSRF-ALLOWLIST: unknown office_api_* names in test_device.py CSRF allowlist: {extra}")
    return errors


ALL_CHECKS = (
    check_scoped_tables_parity,
    check_no_is_staff_in_app,
    check_csrf_exempt_boundary,
    check_no_webauthn_imports,
    check_office_api_contract,
    check_mcp_and_cli_contract,
    check_ai_backends_contract,
    check_greek_domain_error_messages,
    check_each_error_fallback,
    check_csrf_allowlist_sync,
    check_markdown_hygiene,
)


def main() -> int:
    failures: list[str] = []
    for fn in ALL_CHECKS:
        errs = fn()
        status = "PASS" if not errs else "FAIL"
        print(f"{status} {fn.__name__}")
        for err in errs:
            print(f"  - {err}")
        failures.extend(errs)
    print(
        f"\n{len(ALL_CHECKS) - len({f.split(':')[0] for f in failures})}/{len(ALL_CHECKS)} checks passed"
        if failures
        else f"\n{len(ALL_CHECKS)}/{len(ALL_CHECKS)} checks passed"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
