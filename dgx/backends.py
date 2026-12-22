"""Text model backends for the AI worker, tried in the order of LLM_BACKENDS (e.g. "claude_cli,openrouter").

A later backend is used only when an earlier one FAILS (unavailable, timeout, unreadable output). An answer, even a
negative one, is never re-asked elsewhere: that would let a fallback overrule a refusal. Cloud endpoints are fixed
here; no URL comes from configuration except the loopback DGX endpoint (contracts.local_endpoint).

  claude_cli   Claude Code in print mode on the office's Claude Team seat (Anthropic commercial terms and DPA).
               No tools, no MCP servers, no settings, no session files: an isolated home and an empty working folder.
  openrouter   OpenRouter with zero data retention and no data collection enforced per request; OPENROUTER_REGION=eu
               uses the EU endpoint (Business/Enterprise plans), which fails rather than leave the region.
  local        The DGX (paused): an OpenAI-compatible server on loopback.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path
import httpx
from core.validation import json_object
from .contracts import local_endpoint

CLOUD = {"openrouter": "https://openrouter.ai/api/v1", "openrouter_eu": "https://eu.openrouter.ai/api/v1"}
NAMES = {"claude_cli", "openrouter", "local"}  # Venice removed
MAX_OUTPUT = 100_000


class BackendFailed(Exception):
    """The backend gave no usable answer; the next configured backend may try."""


def configured():
    names = [n.strip() for n in os.getenv("LLM_BACKENDS", "local").split(",") if n.strip()]
    if not names or set(names) - NAMES or len(set(names)) != len(names):
        raise ValueError("LLM_BACKENDS must list distinct backends from: " + ", ".join(sorted(NAMES)))
    return names


def _secret(variable):
    path = os.getenv(variable, "")
    if not path:
        raise BackendFailed(variable + " is not set")
    try:  # an unreadable file is a failed backend, so the next one is tried
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise BackendFailed(variable + " cannot be read") from error
    if not value:
        raise BackendFailed(variable + " is empty")
    return value


def _json_text(text):
    text = (text or "").strip()
    if text.startswith("```"):  # a fenced answer is still one JSON object
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    try:
        return json_object(text.strip(), MAX_OUTPUT)
    except Exception as error:
        raise BackendFailed("unreadable model output") from error


def claude_cli(system, contract, data):
    model = os.getenv("CLAUDE_MODEL", "sonnet")
    with tempfile.TemporaryDirectory(prefix="techmerion-claude-") as home:
        work = Path(home) / "empty"
        work.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "LANG": "C.UTF-8",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        if os.getenv("CLAUDE_TOKEN_FILE"):
            # The Team seat's long-lived token (`claude setup-token`), read from a secret file; nothing else of the
            # host's home, settings, memory or plugins is visible to the run.
            env.update(
                {
                    "HOME": home,
                    "USERPROFILE": home,
                    "CLAUDE_CONFIG_DIR": home,
                    "CLAUDE_CODE_OAUTH_TOKEN": _secret("CLAUDE_TOKEN_FILE"),
                }
            )
        elif os.getenv("CLAUDE_USE_LOGGED_IN") == "true":  # a developer's own login, synthetic data only
            env.update(
                {
                    k: os.environ[k]
                    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT")
                    if k in os.environ
                }
            )
        else:
            raise BackendFailed("CLAUDE_TOKEN_FILE is not set")
        command = [
            os.getenv("CLAUDE_BIN", "claude"),
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--system-prompt",
            system + " JSON contract: " + contract,
            "--tools",
            "",
            "--restricted",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]
        try:
            run = subprocess.run(
                command,
                input=json.dumps(data, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=work,
                env=env,
                timeout=int(os.getenv("CLAUDE_TIMEOUT", "300")),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise BackendFailed("claude cli did not run") from error
    if run.returncode != 0:
        raise BackendFailed(f"claude cli exit {run.returncode}")
    try:
        envelope = json.loads(run.stdout)
    except ValueError as error:
        raise BackendFailed("claude cli output is not JSON") from error
    if envelope.get("is_error") or envelope.get("subtype") != "success":
        raise BackendFailed("claude cli reported an error")
    used = sorted((envelope.get("modelUsage") or {}).keys()) or [model]
    return _json_text(envelope.get("result")), "claude-cli:" + "+".join(used)


def _chat(base, key, model, system, contract, data, extra):
    # Reasoning models spend the cap on thinking first: at 2200, 4 in 6 publication checks ended with no answer.
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8000,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system + " JSON contract: " + contract},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        **extra,
    }
    headers = {"Authorization": "Bearer " + key} if key else {}
    try:
        with httpx.Client(timeout=180, follow_redirects=False, trust_env=False) as client:
            response = client.post(base + "/chat/completions", json=body, headers=headers)
            response.raise_for_status()
            answer = response.json()
            message = answer["choices"][0]["message"]["content"]
            served = answer.get("model") or model
            if answer.get("provider"):  # which processor actually read the text, for the audit trail
                served += "@" + str(answer["provider"])
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
        raise BackendFailed("model endpoint failed") from error
    return _json_text(message), str(served)


def provider_policy(variable="OPENROUTER_PROVIDERS", **more):
    """OpenRouter routing for every call (text, transcription, speech): only endpoints that keep nothing and train on
    nothing. OPENROUTER_PROVIDERS is the approved processor list for text; speech calls may set their own dedicated
    approved zero-retention list via OPENROUTER_STT_PROVIDERS or OPENROUTER_TTS_PROVIDERS (falling back to
    OPENROUTER_PROVIDERS only when the dedicated variable is unset). If a dedicated variable is present in the
    environment, it is enforced strictly and fails closed when empty so an audio call never falls back to an
    unintended provider list."""
    source = variable if variable in os.environ else "OPENROUTER_PROVIDERS"
    approved = [p.strip() for p in os.getenv(source, "").split(",") if p.strip()]
    if not approved:
        raise BackendFailed(f"{source} is not set: no approved processor")
    return {
        "zdr": True,
        "data_collection": "deny",
        "order": approved,
        "only": approved,
        "allow_fallbacks": False,
        **more,
    }


def openrouter_base():
    region = os.getenv("OPENROUTER_REGION", "")
    if region not in {"", "eu", "global"}:
        raise BackendFailed("OPENROUTER_REGION must be eu or global")
    return CLOUD["openrouter_eu" if region == "eu" else "openrouter"]


def openrouter(system, contract, data):
    base = openrouter_base()
    extra = {"provider": provider_policy(require_parameters=True)}
    result, served = _chat(
        base, _secret("OPENROUTER_KEY_FILE"), os.environ["OPENROUTER_MODEL"], system, contract, data, extra
    )
    return result, "openrouter:" + served


def local(system, contract, data):
    result, served = _chat(
        local_endpoint(os.environ["LLM_URL"]) + "/v1", "", os.environ["LLM_MODEL"], system, contract, data, {}
    )
    return result, "local:" + served


BACKENDS = {"claude_cli": claude_cli, "openrouter": openrouter, "local": local}


def complete(system, contract, data, lost=None):
    """Returns (result, label). Every backend failed: raise, so the job fails and nothing is published. A job `lost`
    meanwhile (its heartbeat refused) asks no fallback."""
    failures = []
    last_error = None
    for name in configured():
        if failures and lost is not None and lost.is_set():
            raise RuntimeError("Job lost; no fallback asked (" + "; ".join(failures) + ")")
        try:
            return BACKENDS[name](system, contract, data)
        except (BackendFailed, KeyError) as error:
            last_error = error
            failures.append(f"{name}: {error}")
    raise RuntimeError("No model backend answered (" + "; ".join(failures) + ")") from last_error
