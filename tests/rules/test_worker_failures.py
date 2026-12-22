"""Offline worker logging. No Django, provider account, queue or real client records needed."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from dgx import backends, worker


def status_error(status):
    req = httpx.Request("POST", "https://example.invalid/private-fixture?query=synthetic")
    return httpx.HTTPStatusError(
        "sensitive-fixture", request=req, response=httpx.Response(status, request=req, text="private-fixture")
    )


class WorkerFailureTests(unittest.TestCase):
    def test_exact_throttling_and_refusal_categories(self):
        for status, label in [
            (401, "upstream_401"),
            (403, "upstream_403"),
            (429, "rate_limit"),
            (503, "upstream_server"),
        ]:
            with self.subTest(status=status):
                self.assertEqual(worker.failure_category(status_error(status)), label)

    def test_unknown_is_never_inferred_from_untrusted_text(self):
        self.assertEqual(worker.failure_category(ValueError("401 429 auth_expired")), "invalid_data")
        self.assertEqual(
            worker.failure_category(RuntimeError("timeout sensitive-fixture")), "processing_failed"
        )

    def test_timeouts_and_transport(self):
        self.assertEqual(worker.failure_category(httpx.ReadTimeout("synthetic")), "timeout")
        self.assertEqual(worker.failure_category(TimeoutError("synthetic")), "timeout")
        self.assertEqual(worker.failure_category(httpx.ConnectError("synthetic")), "connection_error")

    def test_upstream_category_survives_all_backends_failing(self):
        def fails(*args):
            raise backends.BackendFailed("synthetic") from status_error(429)

        with (
            patch.object(backends, "configured", return_value=["local"]),
            patch.dict(backends.BACKENDS, local=fails),
        ):
            with self.assertRaises(RuntimeError) as failure:
                backends.complete("", "", {})
        self.assertEqual(worker.failure_category(failure.exception), "rate_limit")

    def test_successful_fallback_emits_no_failure(self):
        with (
            patch.object(backends, "configured", return_value=["local", "openrouter"]),
            patch.dict(
                backends.BACKENDS,
                local=Mock(side_effect=backends.BackendFailed("synthetic")),
                openrouter=Mock(return_value=({"ok": True}, "fixture")),
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(backends.complete("", "", {})[0], {"ok": True})
        self.assertEqual(out.getvalue(), "")

    def test_payload_exception_and_response_never_appear_in_job_output(self):
        hub = Mock()
        claim = Mock()
        claim.json.return_value = {"job": {"id": "private-job", "lease": "private-fixture"}}
        hub.post.side_effect = [claim, Mock()]
        with (
            patch.object(worker, "process", side_effect=status_error(429)),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertTrue(worker.work_once(hub, "private-fixture", []))
        self.assertEqual(
            json.loads(out.getvalue()),
            {"event": "worker_failure", "stage": "processing", "category": "rate_limit"},
        )
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(hub.post.call_args.kwargs["json"]["error_code"], "worker_processing_failed")
        self.assertTrue(hub.post.call_args.args[0].endswith("/fail/"))

    def test_hub_refusal_is_not_asserted_to_be_expiry(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            worker.log_failure("hub_listing", status_error(401))
        self.assertEqual(json.loads(out.getvalue())["category"], "hub_401")
        self.assertNotIn("private", out.getvalue())

    def test_listing_retry_policy_and_structured_output(self):
        class StopLoop(BaseException):
            pass

        for failure, seconds, category in (
            (status_error(401), 60, "hub_401"),
            (status_error(403), 60, "hub_403"),
            (status_error(429), 10, "rate_limit"),
            (httpx.ReadTimeout("private-fixture"), 10, "timeout"),
        ):
            with (
                self.subTest(category=category),
                patch.dict(
                    worker.os.environ,
                    {"HUB_ORIGIN": "https://example.invalid", "WORKER_KINDS": "demo"},
                    clear=True,
                ),
                patch.object(worker, "hub_endpoint", return_value="https://example.invalid"),
                patch.object(worker, "worker_token", return_value="synthetic"),
                patch.object(worker.httpx, "Client") as client,
                patch.object(worker.time, "sleep", side_effect=StopLoop) as sleep,
                contextlib.redirect_stdout(io.StringIO()) as out,
                self.assertRaises(StopLoop),
            ):
                client.return_value.__enter__.return_value.get.side_effect = failure
                worker.main()
            sleep.assert_called_once_with(seconds)
            self.assertEqual(
                json.loads(out.getvalue()),
                {"event": "worker_failure", "stage": "hub_listing", "category": category},
            )

    def test_unknown_stage_and_chained_exception_remain_bounded(self):
        error = RuntimeError("private-fixture")
        error.__cause__ = error
        with contextlib.redirect_stdout(io.StringIO()) as out:
            worker.log_failure("private-fixture", error)
        self.assertEqual(
            json.loads(out.getvalue()),
            {"event": "worker_failure", "stage": "other", "category": "processing_failed"},
        )


SENTINEL = "SENTINEL-must-never-be-logged"


class Answer:
    """What the worker reads of an httpx response, with the status it is to carry."""

    def __init__(self, status=200, body=None, content=b""):
        request = httpx.Request("POST", "https://example.invalid/" + SENTINEL + "?key=" + SENTINEL)
        self.response = httpx.Response(status, request=request, json=body, content=None if body else content)
        self.content, self.headers = self.response.content, self.response.headers

    def json(self):
        return self.response.json()

    def raise_for_status(self):
        self.response.raise_for_status()


def job(kind, **data):
    return {
        "id": "job-" + SENTINEL,
        "kind": kind,
        "lease": "lease-" + SENTINEL,
        "input": {"title": SENTINEL, "body": SENTINEL, **data},
        "source_snapshot": {"document-1": "0" * 64},
    }


def lines(out):
    return [json.loads(line) for line in out.getvalue().splitlines()]


class WorkerLoopTests(unittest.TestCase):
    """The same rules in the real loop (work_once, main, process, backends.complete), with the hub and the provider
    mocked at the HTTP call: who refused, what is retried and when, and that nothing of a job reaches the log."""

    def run_job(self, hub, **patches):
        with (
            contextlib.ExitStack() as stack,
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            for target, value in patches.items():
                stack.enter_context(patch.object(worker, target, value))
            found = worker.work_once(hub, "business-" + SENTINEL, ["match_update"])
        self.assertNotIn(SENTINEL, out.getvalue() + err.getvalue())
        self.assertNotIn("expir", (out.getvalue() + err.getvalue()).lower())
        self.assertEqual(err.getvalue(), "")
        return found, lines(out)

    def failed_once(self, hub):
        """The job was reported failed to the hub once, with the same public code as before the change."""
        reports = [call for call in hub.post.call_args_list if call.args[0].endswith("/fail/")]
        self.assertEqual(len(reports), 1)
        self.assertEqual(
            reports[0].kwargs["json"],
            {"lease": "lease-" + SENTINEL, "error_code": "worker_processing_failed"},
        )

    def provider(self, answer):
        """The model provider answering `answer` (an Answer, or an exception to raise), through the real backend."""
        key = self.enterContext(tempfile.NamedTemporaryFile("w", suffix=".key", delete=False))
        key.write(SENTINEL)
        key.close()
        self.addCleanup(os.unlink, key.name)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LLM_BACKENDS": "openrouter",
                    "OPENROUTER_KEY_FILE": key.name,
                    "OPENROUTER_MODEL": "synthetic-model",
                    "OPENROUTER_PROVIDERS": "synthetic-provider",
                    "OPENROUTER_REGION": "",
                },
            )
        )
        client = self.enterContext(patch.object(backends.httpx, "Client"))
        post = client.return_value.__enter__.return_value.post
        post.side_effect = [answer] if isinstance(answer, Answer) else answer
        return post

    def test_a_refusal_by_the_provider_fails_the_job_once_and_is_named_the_providers(self):
        for answer, category in (
            (Answer(401, {"error": SENTINEL}), "upstream_401"),
            (Answer(403, {"error": SENTINEL}), "upstream_403"),
            (Answer(429, {"error": SENTINEL}), "rate_limit"),
            (Answer(503, {"error": SENTINEL}), "upstream_server"),
            (httpx.ReadTimeout(SENTINEL), "timeout"),
            (httpx.ConnectError(SENTINEL), "connection_error"),
            (Answer(200, {"choices": [{"message": {"content": SENTINEL + " is no JSON"}}]}), "invalid_data"),
            (Answer(200, {"unexpected": SENTINEL}), "invalid_data"),
        ):
            with self.subTest(category=category):
                asked = self.provider(answer)
                hub = Mock()
                hub.post.side_effect = [Answer(200, {"job": job("match_update")}), Answer(200, {"ok": True})]
                found, logged = self.run_job(hub)
                self.assertTrue(found)  # the pass counts as work: the next look comes at once
                self.assertEqual(
                    logged, [{"event": "worker_failure", "stage": "processing", "category": category}]
                )
                self.failed_once(hub)
                asked.assert_called_once()  # one request to the provider: the hub's attempts decide a retry
                self.doCleanups()

    def test_an_answer_from_the_provider_is_sent_to_the_hub_and_logs_nothing(self):
        self.provider(
            Answer(200, {"model": "synthetic", "choices": [{"message": {"content": '{"approved": true}'}}]})
        )
        hub = Mock()
        hub.post.side_effect = [Answer(200, {"job": job("match_update")}), Answer(200, {"ok": True})]
        found, logged = self.run_job(hub)
        self.assertTrue(found)
        self.assertEqual(logged, [])
        sent = hub.post.call_args
        self.assertTrue(sent.args[0].endswith("/result/"))
        self.assertEqual(sent.kwargs["json"]["result"], {"approved": True})

    def test_a_refusal_by_the_hub_while_a_job_reads_its_file_is_the_hubs(self):
        for status, category in ((401, "hub_401"), (403, "hub_403"), (503, "hub_server")):
            with self.subTest(status=status):
                hub = Mock()
                hub.post.side_effect = [
                    Answer(200, {"job": job("publication_check", document_id="document-1")}),
                    Answer(200, {"ok": True}),
                ]
                hub.get.return_value = Answer(status, {"error": SENTINEL})
                found, logged = self.run_job(hub)
                self.assertTrue(found)
                self.assertEqual(
                    logged, [{"event": "worker_failure", "stage": "hub_source", "category": category}]
                )
                self.failed_once(hub)

    def test_a_result_or_a_failure_report_the_hub_refuses_is_the_hubs(self):
        self.provider(
            Answer(200, {"model": "synthetic", "choices": [{"message": {"content": '{"approved": true}'}}]})
        )
        hub = Mock()
        hub.post.side_effect = [Answer(200, {"job": job("match_update")}), Answer(403), Answer(401)]
        found, logged = self.run_job(hub)
        self.assertTrue(found)
        self.assertEqual(
            logged,
            [
                {"event": "worker_failure", "stage": "hub_report", "category": "hub_401"},
                {"event": "worker_failure", "stage": "hub_result", "category": "hub_403"},
            ],
        )
        self.assertEqual(
            [call.args[0].rsplit("/", 2)[1] for call in hub.post.call_args_list], ["claim", "result", "fail"]
        )

    def test_a_timeout_of_the_command_line_backend_is_a_timeout(self):
        error = backends.BackendFailed("claude cli did not run")
        error.__cause__ = subprocess.TimeoutExpired(SENTINEL, 300)
        self.assertEqual(worker.failure_category(error), "timeout")

    def loop(self, hub, sleeps):
        """main() against the mocked hub, until `sleeps` raises to end it; the log lines and the sleeps asked for."""

        class StopLoop(BaseException):
            pass

        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if len(slept) >= sleeps:
                raise StopLoop

        with (
            patch.dict(
                worker.os.environ,
                {"HUB_ORIGIN": "https://example.invalid", "WORKER_KINDS": "match_update"},
                clear=True,
            ),
            patch.object(worker, "hub_endpoint", return_value="https://example.invalid"),
            patch.object(worker, "worker_token", return_value=SENTINEL),
            patch.object(worker.httpx, "Client") as client,
            patch.object(worker.time, "sleep", side_effect=sleep),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
            self.assertRaises(StopLoop),
        ):
            client.return_value.__enter__.return_value = hub
            worker.main()
        self.assertNotIn(SENTINEL, out.getvalue() + err.getvalue())
        return lines(out), slept

    def test_a_claim_the_hub_refuses_is_asked_again_later_and_ever_less_often(self):
        first, second = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        hub = Mock()
        hub.get.return_value = Answer(200, {"businesses": [first, second]})
        hub.post.return_value = Answer(403, {"error": SENTINEL})
        logged, slept = self.loop(hub, sleeps=4)
        # Every pass asks both clients, the second also after the first was refused, and then waits: never a tight
        # loop.
        self.assertEqual(
            [call.args[0] for call in hub.post.call_args_list],
            [f"/b/{business}/internal/jobs/claim/" for business in (first, second)] * 4,
        )
        self.assertEqual(slept, [20, 40, 60, 60])
        self.assertEqual(
            logged, [{"event": "worker_failure", "stage": "hub_claim", "category": "hub_403"}] * 8
        )

    def test_after_a_failed_job_the_next_one_is_taken_at_once(self):
        business = "00000000-0000-4000-8000-000000000001"
        hub = Mock()
        hub.get.return_value = Answer(200, {"businesses": [business]})
        hub.post.side_effect = [
            Answer(200, {"job": job("match_update")}),  # taken, and it fails in processing
            Answer(200, {"ok": True}),  # its failure, reported
            Answer(200, {"job": job("match_update")}),  # the next pass, with no wait between
            Answer(200, {"ok": True}),
            Answer(200, {"job": None}),  # nothing left: now it waits
        ]
        with patch.object(worker, "process", side_effect=status_error(429)):
            logged, slept = self.loop(hub, sleeps=1)
        self.assertEqual(
            logged, [{"event": "worker_failure", "stage": "processing", "category": "rate_limit"}] * 2
        )
        self.assertEqual(
            [call.args[0].rsplit("/", 2)[1] for call in hub.post.call_args_list],
            ["claim", "fail"] * 2 + ["claim"],
        )
        self.assertEqual(slept, [20])


if __name__ == "__main__":
    unittest.main()
