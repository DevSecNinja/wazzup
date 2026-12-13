from __future__ import annotations

import io
import json
import unittest
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout
from datetime import UTC, datetime

from wazzup.stale_alarm import ISSUE_TITLE, LABEL, ApiResponse, GitHubApiError, GitHubClient, main

RUN_URL = "https://github.com/DevSecNinja/wazzup/actions/runs/1"
SITE_URL = "https://news.example.test"
NOW = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
REPORTED = "2026-12-12T08:00:00Z"


class FakeGitHub:
    """Records API calls and answers them from a tiny in-memory issue store."""

    def __init__(self, open_issues: list[dict] | None = None, label_exists: bool = True) -> None:
        self.issues = list(open_issues or [])
        self.label_exists = label_exists
        self.calls: list[tuple[str, str, dict | None]] = []
        self.failures: dict[tuple[str, str], list[ApiResponse]] = {}
        self.create_then_fail = False

    def fail(self, method: str, path: str, *responses: ApiResponse) -> None:
        self.failures[(method, path)] = list(responses)

    def __call__(self, method: str, url: str, headers: Mapping[str, str], data: bytes | None) -> ApiResponse:
        path = url.removeprefix("https://api.github.com/repos/DevSecNinja/wazzup")
        payload = json.loads(data) if data else None
        self.calls.append((method, path, payload))
        key = (method, path.split("?")[0])
        if self.failures.get(key):
            return self.failures[key].pop(0)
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
            if self.create_then_fail:
                self.create_then_fail = False
                return ApiResponse(502, {}, None)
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

    def open_issues(self) -> list[dict]:
        return [issue for issue in self.issues if issue["state"] == "open"]


class FakeSite:
    def __init__(self, generated_at: str | None = REPORTED, status: int = 200) -> None:
        self.generated_at = generated_at
        self.status = status
        self.urls: list[str] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], data: bytes | None) -> ApiResponse:
        self.urls.append(url)
        if self.status != 200:
            return ApiResponse(self.status, {}, None)
        return ApiResponse(200, {}, {"generatedAt": self.generated_at})


def run(
    fake: FakeGitHub,
    *args: str,
    site: FakeSite | None = None,
    sleeps: list[float] | None = None,
    clock: Callable[[], datetime] = lambda: NOW,
) -> str:
    client = GitHubClient("DevSecNinja/wazzup", "token", transport=fake, sleep=(sleeps if sleeps is not None else []).append)
    with redirect_stdout(io.StringIO()):
        return main(
            ["--run-url", RUN_URL, *args],
            environ={"SITE_URL": SITE_URL, "STALE_AFTER_HOURS": "4"},
            client=client,
            site_transport=site or FakeSite(),
            clock=clock,
        )


STALE = ("--state", "stale", "--generated-at", REPORTED, "--age-hours", "5")
FRESH = ("--state", "fresh")


class StaleReportTests(unittest.TestCase):
    def test_opens_one_labeled_issue_then_keeps_it(self) -> None:
        fake = FakeGitHub()
        self.assertEqual("opened #100", run(fake, *STALE))
        self.assertEqual("kept #100 open", run(fake, *STALE))
        [issue] = fake.open_issues()
        self.assertEqual(ISSUE_TITLE, issue["title"])
        self.assertEqual([LABEL], issue["labels"])
        self.assertIn("about 5 hours", issue["body"])
        self.assertIn(REPORTED, issue["body"])
        self.assertEqual([("POST", "/issues")], fake.writes())

    def test_drops_a_report_that_a_newer_generation_superseded(self) -> None:
        fake = FakeGitHub()
        outcome = run(fake, *STALE, site=FakeSite("2026-12-12T12:30:00Z"))
        self.assertTrue(outcome.startswith("skipped: the live data"), outcome)
        self.assertEqual([], fake.writes())

    def test_a_superseded_report_still_closes_an_open_alarm_on_fresh_data(self) -> None:
        # This run may have replaced the pending fresh report from Pages.
        fake = FakeGitHub([{"number": 7, "state": "open"}])
        outcome = run(fake, *STALE, site=FakeSite("2026-12-12T12:30:00Z"))
        self.assertEqual("superseded report; closed #7", outcome)
        self.assertEqual([], fake.open_issues())

    def test_opens_the_alarm_when_the_live_site_cannot_be_read(self) -> None:
        site = FakeSite(status=503)
        self.assertEqual("opened #100", run(FakeGitHub(), *STALE, site=site))
        self.assertTrue(site.urls[0].startswith(f"{SITE_URL}/data/latest.json?t="))

    def test_creates_the_label_when_label_sync_has_not_run(self) -> None:
        fake = FakeGitHub(label_exists=False)
        run(fake, *STALE)
        self.assertEqual([("POST", "/labels"), ("POST", "/issues")], fake.writes())

    def test_rejects_invalid_inputs(self) -> None:
        for args in (
            ("--state", "stale", "--generated-at", "yesterday", "--age-hours", "5"),
            ("--state", "stale", "--generated-at", "2026-12-12T08:00:00", "--age-hours", "5"),
            ("--state", "stale", "--generated-at", REPORTED, "--age-hours", "5; rm -rf /"),
        ):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                run(FakeGitHub(), *args)


class FreshReportTests(unittest.TestCase):
    def test_closes_every_open_alarm_once_the_live_data_is_fresh(self) -> None:
        fake = FakeGitHub(
            [
                {"number": 7, "state": "open"},
                {"number": 9, "state": "open"},
                {"number": 8, "state": "open", "pull_request": {}},
            ]
        )
        self.assertEqual("closed #7, #9", run(fake, *FRESH, site=FakeSite("2026-12-12T12:10:00Z")))
        self.assertEqual(
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/issues/9/comments"), ("PATCH", "/issues/9")],
            fake.writes(),
        )
        patch = next(payload for method, path, payload in fake.calls if (method, path) == ("PATCH", "/issues/7"))
        self.assertEqual({"state": "closed", "state_reason": "completed"}, patch)

    def test_keeps_the_alarm_while_the_live_data_is_still_old(self) -> None:
        # A push to main redeploys Pages with the same stale data.
        fake = FakeGitHub([{"number": 7, "state": "open"}])
        self.assertEqual("kept #7 open: the live data is still 5 hours old", run(fake, *FRESH))
        self.assertEqual([], fake.writes())

    def test_measures_the_age_after_the_live_read(self) -> None:
        # Retry waits pushed the live read past four hours; the age must use the later clock.
        ticks = iter([datetime(2026, 12, 12, 12, 0, tzinfo=UTC), datetime(2026, 12, 12, 12, 2, tzinfo=UTC)])
        fake = FakeGitHub([{"number": 7, "state": "open"}])
        outcome = run(fake, *FRESH, site=FakeSite("2026-12-12T08:01:00Z"), clock=lambda: next(ticks))
        self.assertEqual("kept #7 open: the live data is still 4 hours old", outcome)
        fresh_again = FakeGitHub([{"number": 7, "state": "open"}])
        at_noon = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        self.assertEqual("closed #7", run(fresh_again, *FRESH, site=FakeSite("2026-12-12T08:01:00Z"), clock=lambda: at_noon))

    def test_keeps_the_alarm_when_the_live_site_cannot_be_read(self) -> None:
        fake = FakeGitHub([{"number": 7, "state": "open"}])
        self.assertEqual("kept #7 open: the live data could not be read", run(fake, *FRESH, site=FakeSite(status=404)))
        self.assertEqual([], fake.writes())

    def test_without_open_alarm_writes_nothing_and_skips_the_site(self) -> None:
        fake, site = FakeGitHub(), FakeSite()
        self.assertEqual("no open alarm", run(fake, *FRESH, site=site))
        self.assertEqual([], fake.writes())
        self.assertEqual([], site.urls)

    def test_a_failed_comment_still_closes_the_alarm(self) -> None:
        fake = FakeGitHub([{"number": 7, "state": "open"}])
        fake.fail("POST", "/issues/7/comments", ApiResponse(502, {}, None))
        self.assertEqual("closed #7", run(fake, *FRESH, site=FakeSite("2026-12-12T12:10:00Z")))
        self.assertEqual([], fake.open_issues())

    def test_stale_fresh_stale_reopens_a_new_alarm(self) -> None:
        fake = FakeGitHub()
        run(fake, *STALE)
        run(fake, *FRESH, site=FakeSite("2026-12-12T12:10:00Z"))
        self.assertEqual("opened #101", run(fake, *STALE))


class ApiErrorTests(unittest.TestCase):
    def test_reconciles_instead_of_reposting_when_create_fails_after_writing(self) -> None:
        fake = FakeGitHub()
        fake.create_then_fail = True
        sleeps: list[float] = []
        self.assertEqual("opened #100", run(fake, *STALE, sleeps=sleeps))
        self.assertEqual(1, len(fake.issues))
        self.assertEqual([("POST", "/issues")], fake.writes())
        self.assertEqual([2.0], sleeps)

    def test_resubmits_create_when_the_failed_post_wrote_nothing(self) -> None:
        fake = FakeGitHub()
        fake.fail("POST", "/issues", ApiResponse(503, {}, None))
        self.assertEqual("opened #100", run(fake, *STALE))
        self.assertEqual([("POST", "/issues"), ("POST", "/issues")], fake.writes())
        self.assertEqual(1, len(fake.issues))

    def test_create_honors_retry_after_on_a_server_error(self) -> None:
        fake = FakeGitHub()
        fake.fail("POST", "/issues", ApiResponse(503, {"retry-after": "30"}, None))
        sleeps: list[float] = []
        self.assertEqual("opened #100", run(fake, *STALE, sleeps=sleeps))
        self.assertEqual([30.0], sleeps)

    def test_create_stops_when_retry_after_exceeds_the_cap(self) -> None:
        fake = FakeGitHub()
        fake.fail("POST", "/issues", ApiResponse(503, {"retry-after": "120"}, None))
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "HTTP 503"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([], sleeps)
        self.assertEqual([("POST", "/issues")], fake.writes())

    def test_retries_rate_limited_writes_using_retry_after(self) -> None:
        fake = FakeGitHub()
        fake.fail("POST", "/issues", ApiResponse(429, {"retry-after": "7"}, {"message": "slow down"}))
        sleeps: list[float] = []
        self.assertEqual("opened #100", run(fake, *STALE, sleeps=sleeps))
        self.assertEqual([7.0], sleeps)

    def test_does_not_shorten_a_long_server_retry_after(self) -> None:
        fake = FakeGitHub()
        fake.fail("GET", "/issues", ApiResponse(429, {"retry-after": "180"}, {"message": "slow down"}))
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "HTTP 429"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([], sleeps)

    def test_retries_idempotent_reads_on_server_errors_then_gives_up(self) -> None:
        fake = FakeGitHub()
        fake.fail("GET", "/issues", *[ApiResponse(502, {}, None)] * 3)
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "HTTP 502"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([2.0, 4.0], sleeps)
        self.assertEqual([], fake.writes())

    def test_does_not_retry_permission_errors(self) -> None:
        fake = FakeGitHub()
        fake.fail("GET", "/issues", ApiResponse(403, {"x-ratelimit-remaining": "4999"}, {"message": "Resource not accessible by integration"}))
        sleeps: list[float] = []
        with self.assertRaisesRegex(GitHubApiError, "Resource not accessible"):
            run(fake, *STALE, sleeps=sleeps)
        self.assertEqual([], sleeps)


if __name__ == "__main__":
    unittest.main()
