from __future__ import annotations

import io
import json
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout

from wazzup.stale_alarm import ISSUE_TITLE, LABEL, ApiResponse, GitHubApiError, GitHubClient, main

RUN_URL = "https://github.com/DevSecNinja/wazzup/actions/runs/1"


class FakeGitHub:
    """Records API calls and answers them from a tiny in-memory issue store."""

    def __init__(self, open_issues: list[dict] | None = None, label_exists: bool = True) -> None:
        self.issues = list(open_issues or [])
        self.label_exists = label_exists
        self.calls: list[tuple[str, str, dict | None]] = []
        self.failures: list[ApiResponse] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], data: bytes | None) -> ApiResponse:
        path = url.removeprefix("https://api.github.com/repos/DevSecNinja/wazzup")
        payload = json.loads(data) if data else None
        self.calls.append((method, path, payload))
        if self.failures:
            return self.failures.pop(0)
        if method == "GET" and path.startswith("/issues?"):
            return ApiResponse(200, {}, [issue for issue in self.issues if issue["state"] == "open"])
        if method == "GET" and path == f"/labels/{LABEL}":
            return ApiResponse(200 if self.label_exists else 404, {}, {})
        if method == "POST" and path == "/labels":
            self.label_exists = True
            return ApiResponse(201, {}, payload)
        if method == "POST" and path == "/issues":
            issue = {"number": 100 + len(self.issues), "state": "open", **payload}
            self.issues.append(issue)
            return ApiResponse(201, {}, issue)
        if method == "PATCH" and path.startswith("/issues/"):
            number = int(path.rsplit("/", 1)[1])
            next(issue for issue in self.issues if issue["number"] == number).update(payload)
            return ApiResponse(200, {}, {})
        if method == "POST" and path.endswith("/comments"):
            return ApiResponse(201, {}, {})
        raise AssertionError(f"unexpected call {method} {path}")

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls if method != "GET"]


def client_for(fake: FakeGitHub, sleeps: list[float] | None = None) -> GitHubClient:
    return GitHubClient("DevSecNinja/wazzup", "token", transport=fake, sleep=(sleeps if sleeps is not None else []).append)


def run(fake: FakeGitHub, *args: str, sleeps: list[float] | None = None) -> str:
    with redirect_stdout(io.StringIO()):
        return main(["--run-url", RUN_URL, *args], environ={}, client=client_for(fake, sleeps))


STALE = ("--state", "stale", "--generated-at", "2026-12-10T08:17:00Z", "--age-hours", "5")


class StaleAlarmLifecycleTests(unittest.TestCase):
    def test_stale_opens_one_labeled_issue_then_keeps_it(self) -> None:
        fake = FakeGitHub()
        self.assertEqual("opened #100", run(fake, *STALE))
        self.assertEqual("kept #100 open", run(fake, *STALE))
        opened = [issue for issue in fake.issues if issue["state"] == "open"]
        self.assertEqual(1, len(opened))
        self.assertEqual(ISSUE_TITLE, opened[0]["title"])
        self.assertEqual([LABEL], opened[0]["labels"])
        self.assertIn("about 5 hours", opened[0]["body"])
        self.assertIn("2026-12-10T08:17:00Z", opened[0]["body"])
        self.assertEqual([("POST", "/issues")], fake.writes())

    def test_stale_creates_the_label_when_label_sync_has_not_run(self) -> None:
        fake = FakeGitHub(label_exists=False)
        run(fake, *STALE)
        self.assertEqual([("POST", "/labels"), ("POST", "/issues")], fake.writes())

    def test_fresh_comments_and_closes_every_open_alarm(self) -> None:
        fake = FakeGitHub(
            [
                {"number": 7, "state": "open"},
                {"number": 9, "state": "open"},
                {"number": 8, "state": "open", "pull_request": {}},
            ]
        )
        self.assertEqual("closed #7, #9", run(fake, "--state", "fresh", "--generated-at", "2026-12-12T10:00:00Z"))
        self.assertEqual(
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/issues/9/comments"), ("PATCH", "/issues/9")],
            fake.writes(),
        )
        patch = next(payload for method, path, payload in fake.calls if (method, path) == ("PATCH", "/issues/7"))
        self.assertEqual({"state": "closed", "state_reason": "completed"}, patch)
        comment = next(payload for method, path, payload in fake.calls if path == "/issues/7/comments")
        self.assertIn("2026-12-12T10:00:00Z", comment["body"])

    def test_fresh_without_open_alarm_writes_nothing(self) -> None:
        fake = FakeGitHub()
        self.assertEqual("no open alarm", run(fake, "--state", "fresh"))
        self.assertEqual([], fake.writes())

    def test_stale_then_fresh_then_stale_reopens_a_new_alarm(self) -> None:
        fake = FakeGitHub()
        run(fake, *STALE)
        run(fake, "--state", "fresh")
        self.assertEqual("opened #101", run(fake, *STALE))

    def test_rejects_invalid_stale_inputs(self) -> None:
        for args in (
            ("--state", "stale", "--generated-at", "yesterday", "--age-hours", "5"),
            ("--state", "stale", "--generated-at", "2026-12-10T08:17:00Z", "--age-hours", "5; rm -rf /"),
        ):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                run(FakeGitHub(), *args)


class StaleAlarmApiErrorTests(unittest.TestCase):
    def test_retries_rate_limits_using_retry_after(self) -> None:
        fake = FakeGitHub()
        fake.failures = [ApiResponse(429, {"retry-after": "7"}, {"message": "slow down"})]
        sleeps: list[float] = []
        self.assertEqual("opened #100", run(fake, *STALE, sleeps=sleeps))
        self.assertEqual([7.0], sleeps)

    def test_retries_server_errors_then_gives_up(self) -> None:
        fake = FakeGitHub()
        fake.failures = [ApiResponse(502, {}, None)] * 3
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "HTTP 502"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([2.0, 4.0], sleeps)
        self.assertEqual([], fake.writes())

    def test_does_not_retry_permission_errors(self) -> None:
        fake = FakeGitHub()
        fake.failures = [ApiResponse(403, {"x-ratelimit-remaining": "4999"}, {"message": "Resource not accessible by integration"})]
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "Resource not accessible"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([], sleeps)


if __name__ == "__main__":
    unittest.main()
