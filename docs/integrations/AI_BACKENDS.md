# AI, if the office wants it

An installation has no AI until its office switches it on: `AI_KINDS` empty or `none` queues nothing and sends nothing
anywhere, and a person of the office reviews every report before it is published. Nothing else in the app needs it.

With AI on, a separate worker (`dgx/worker.py`, code in `dgx/backends.py`) does the text jobs: the publication check
(tax number, period, the words shown beside a file), draft replies and update matching. It pulls jobs from the app over
the private listener and holds no database or storage keys.

## Switching it on

1. Agree with the provider: a processor agreement, no training on the data, and where it is processed. Name it in
   `OFFICE_AI_PROVIDERS`, which the privacy page shows. Production does not start with AI on and that line empty.
2. Name the pieces in the app's `AI_KINDS` and in the worker's `WORKER_KINDS`. Any piece brings the check before
   publication with it.
3. Give the worker its backend and key (`dgx/.env.example`) and a credential of its own
   (`python manage.py issue_service_key`), and start it with `--profile ai`.

## Text backends

| Backend | What it is | What the code asks of it |
|---|---|---|
| `openrouter` | OpenRouter | Every request requires zero data retention and no data collection. `OPENROUTER_REGION=eu` asks for its EU endpoint, which needs a plan that has it. |
| `claude_cli` | Claude Code in print mode, on the office's own account | No tools, no MCP servers, no saved session; a fresh empty home for each job; the text travels on standard input. |
| `local` | A model server on this machine | Loopback addresses only; nothing leaves it. |

`LLM_BACKENDS` lists the order, for example `local,openrouter`. A fallback is used only when a backend fails (not
running, over its limit, timeout, unreadable output). An answer is never asked again elsewhere, so a fallback can never
overrule a refusal or a mismatch. Every result records which backend answered (`AIJob.model`).

## Speech

`dgx/speech.py` transcribes voice notes (`STT_BACKENDS`) and speaks released replies and narrations (`TTS_BACKENDS`),
with the same fallback rule. The worker claims voice, narration and video jobs only when a speech backend is
configured; without one, voice notes reach the office without a transcript, and narration and video stay off.
