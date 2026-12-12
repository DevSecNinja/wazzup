"""Open or close the news-stale alarm issue (#373).

The trigger Worker in ``worker/`` dispatches ``news-stale.yml`` with
``state=stale`` when the live site stops updating, and the Pages workflow
dispatches it with ``state=fresh`` after a successful deploy. The relay runs this
module with the workflow ``GITHUB_TOKEN`` so the issue is authored by
github-actions[bot] and reaches the owner's notifications.

Reports can arrive late or out of order, so both states are checked against the
live ``data/latest.json`` before the issue changes: a stale report that a newer
generation has superseded is dropped, and the alarm only closes once the live
data is actually fresh.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

LABEL = "news-stale"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "The live news site has not regenerated for hours (opened and closed by the trigger Worker)"
ISSUE_TITLE = "News site is stale"
API_VERSION = "2022-11-28"
USER_AGENT = "wazzup-stale-alarm"
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 60
DEFAULT_STALE_AFTER_HOURS = 4


@dataclass
class ApiResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: Any = None


Transport = Callable[[str, str, Mapping[str, str], bytes | None], ApiResponse]


class GitHubApiError(RuntimeError):
    def __init__(self, method: str, path: str, response: ApiResponse) -> None:
        message = response.body.get("message") if isinstance(response.body, dict) else None
        super().__init__(f"{method} {path} failed with HTTP {response.status}{f': {message}' if message else ''}")
        self.status = response.status
        self.response = response


def urllib_transport(method: str, url: str, headers: Mapping[str, str], data: bytes | None) -> ApiResponse:
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            status, response_headers = response.status, response.headers
    except urllib.error.HTTPError as error:
        with error:
            raw, status, response_headers = error.read(), error.code, error.headers
    lowered = {key.lower(): value for key, value in (response_headers or {}).items()}
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = None
    return ApiResponse(status, lowered, body)


def is_rate_limited(response: ApiResponse) -> bool:
    retry_after = response.headers.get("retry-after")
    remaining = response.headers.get("x-ratelimit-remaining")
    return response.status == 429 or (response.status == 403 and bool(retry_after or remaining == "0"))


def server_delay(response: ApiResponse) -> float | None:
    """Wait the server asked for through Retry-After or the rate-limit reset, if any."""
    retry_after = response.headers.get("retry-after", "")
    reset = response.headers.get("x-ratelimit-reset", "")
    if retry_after.isdigit():
        return float(retry_after)
    if is_rate_limited(response) and response.headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
        return float(reset) - time.time()
    return None


def backoff(response: ApiResponse, attempt: int) -> float | None:
    """Seconds to wait before another attempt, or None when waiting is not allowed.

    A server-directed wait is never shortened: when it exceeds the cap the
    request fails, and the next Worker tick or Pages deploy reports again.
    """
    requested = server_delay(response)
    if requested is None:
        return min(float(2**attempt), MAX_RETRY_DELAY_SECONDS)
    if requested > MAX_RETRY_DELAY_SECONDS:
        return None
    return max(requested, 1.0)


def retry_delay(response: ApiResponse, attempt: int, idempotent: bool) -> float | None:
    """Seconds to wait before retrying, or None when the failure is final.

    A rate-limited request was rejected before GitHub processed it, so it is
    always safe to repeat. A 5xx may arrive after a write already happened, so
    only idempotent requests are repeated blindly.
    """
    if not is_rate_limited(response) and not (idempotent and response.status >= 500):
        return None
    return backoff(response, attempt)

class GitHubClient:
    def __init__(
        self,
        repository: str,
        token: str,
        api_url: str = "https://api.github.com",
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.transport = transport
        self.sleep = sleep

    def request(self, method: str, path: str, payload: Mapping[str, Any] | None = None, allow: Sequence[int] = ()) -> ApiResponse:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        url = f"{self.api_url}/repos/{self.repository}{path}"
        idempotent = method in {"GET", "PATCH"}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = self.transport(method, url, headers, data)
            if 200 <= response.status < 300 or response.status in allow:
                return response
            delay = retry_delay(response, attempt, idempotent)
            if delay is None or attempt == MAX_ATTEMPTS:
                raise GitHubApiError(method, path, response)
            print(f"::warning::{method} {path} returned HTTP {response.status}; retrying in {delay:.0f}s")
            self.sleep(delay)
        raise AssertionError("unreachable")


def parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def read_live_generated_at(transport: Transport, site_url: str, now: datetime) -> datetime | None:
    url = f"{site_url.rstrip('/')}/data/latest.json?t={int(now.timestamp())}"
    try:
        response = transport("GET", url, {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}, None)
    except OSError as error:
        print(f"::warning::Could not read {url}: {error}")
        return None
    generated_at = response.body.get("generatedAt") if response.status == 200 and isinstance(response.body, dict) else None
    parsed = parse_timestamp(generated_at) if isinstance(generated_at, str) else None
    if parsed is None:
        print(f"::warning::Could not read generatedAt from {url} (HTTP {response.status})")
    return parsed


def find_open_alarms(client: GitHubClient) -> list[int]:
    response = client.request("GET", f"/issues?labels={LABEL}&state=open&per_page=100")
    return sorted(issue["number"] for issue in response.body or [] if "pull_request" not in issue)


def ensure_label(client: GitHubClient) -> None:
    # label-sync normally creates it from .github/labels.yaml; this covers a
    # first alarm before that sync ran.
    try:
        if client.request("GET", f"/labels/{LABEL}", allow=(404,)).status == 404:
            client.request("POST", "/labels", {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION}, allow=(422,))
    except GitHubApiError as error:
        print(f"::warning::Could not ensure the {LABEL} label: {error}")


def alarm_body(generated_at: str, age_hours: int, server_url: str, repository: str, run_url: str) -> str:
    repo_url = f"{server_url}/{repository}"
    return "\n".join(
        [
            f"The live news site has not regenerated for about {age_hours} hours. Its `data/latest.json` reports `generatedAt: {generated_at}`.",
            "",
            f"The trigger Worker ([worker/README.md]({repo_url}/blob/main/worker/README.md#when-the-news-stale-issue-opens)) raised this alarm through [this relay run]({run_url}).",
            f"Check the [News workflow runs]({repo_url}/actions/workflows/news.yml) and their gate decisions, then follow the runbook.",
            "",
            "This issue closes automatically once a Pages deploy serves fresh data. Refs #373.",
        ]
    )


def create_alarm(client: GitHubClient, body: str) -> int:
    payload = {"title": ISSUE_TITLE, "body": body, "labels": [LABEL]}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return client.request("POST", "/issues", payload).body["number"]
        except GitHubApiError as error:
            delay = backoff(error.response, attempt) if error.status >= 500 else None
            if delay is None or attempt == MAX_ATTEMPTS:
                raise
            # The issue may exist despite the 5xx, so reconcile before resubmitting.
            client.sleep(delay)
            existing = find_open_alarms(client)
            if existing:
                return existing[0]
    raise AssertionError("unreachable")


def close_if_fresh(client: GitHubClient, open_issues: list[int], live: datetime | None, now: datetime, stale_after_hours: int, run_url: str) -> str:
    if live is None:
        return f"kept #{open_issues[0]} open: the live data could not be read"
    age_hours = (now - live).total_seconds() / 3600
    if age_hours >= stale_after_hours:
        return f"kept #{open_issues[0]} open: the live data is still {int(age_hours)} hours old"
    for number in open_issues:
        try:
            client.request(
                "POST",
                f"/issues/{number}/comments",
                {"body": f"The live site serves fresh data again (`generatedAt: {live.isoformat()}`, [relay run]({run_url})). Closing the alarm."},
            )
        except GitHubApiError as error:
            print(f"::warning::Could not comment on #{number}: {error}")
        client.request("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})
    return f"closed {', '.join(f'#{number}' for number in open_issues)}"


def raise_alarm(
    client: GitHubClient,
    generated_at: str,
    age_hours: int,
    server_url: str,
    run_url: str,
    live: datetime | None,
    clock: Callable[[], datetime],
    stale_after_hours: int,
) -> str:
    reported = parse_timestamp(generated_at)
    open_issues = find_open_alarms(client)
    if live is not None and reported is not None and live > reported:
        # A newer generation superseded this report. This run may also have
        # replaced a pending fresh report from Pages, so reconcile instead of
        # just dropping it.
        if not open_issues:
            return f"skipped: the live data from {live.isoformat()} is newer than this report"
        return f"superseded report; {close_if_fresh(client, open_issues, live, clock(), stale_after_hours, run_url)}"
    if open_issues:
        return f"kept #{open_issues[0]} open"
    ensure_label(client)
    number = create_alarm(client, alarm_body(generated_at, age_hours, server_url, client.repository, run_url))
    return f"opened #{number}"


def clear_alarms(
    client: GitHubClient,
    run_url: str,
    live_reader: Callable[[], datetime | None],
    clock: Callable[[], datetime],
    stale_after_hours: int,
) -> str:
    open_issues = find_open_alarms(client)
    if not open_issues:
        return "no open alarm"
    live = live_reader()
    # Read the clock after the live request so retry waits count toward the age.
    return close_if_fresh(client, open_issues, live, clock(), stale_after_hours, run_url)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open or close the Wazzup news-stale alarm issue")
    parser.add_argument("--state", choices=("stale", "fresh"), required=True)
    parser.add_argument("--generated-at", default="")
    parser.add_argument("--age-hours", default="")
    parser.add_argument("--run-url", default="")
    return parser.parse_args(argv)


def validate_stale_inputs(generated_at: str, age_hours: str) -> int:
    if parse_timestamp(generated_at) is None:
        raise SystemExit(f"--generated-at must be an ISO 8601 timestamp with a time zone, got {generated_at!r}")
    if not age_hours.isdigit():
        raise SystemExit(f"--age-hours must be a non-negative integer, got {age_hours!r}")
    return int(age_hours)


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    client: GitHubClient | None = None,
    site_transport: Transport = urllib_transport,
    clock: Callable[[], datetime] | None = None,
) -> str:
    args = parse_args(argv)
    env = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(UTC))
    server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
    site_url = env.get("SITE_URL", "")
    stale_after = env.get("STALE_AFTER_HOURS", str(DEFAULT_STALE_AFTER_HOURS))
    if not site_url or not stale_after.isdigit():
        raise SystemExit("SITE_URL and a whole-hour STALE_AFTER_HOURS are required")
    if client is None:
        token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
        repository = env.get("GITHUB_REPOSITORY")
        if not token or not repository:
            raise SystemExit("GITHUB_TOKEN and GITHUB_REPOSITORY are required")
        client = GitHubClient(repository, token, env.get("GITHUB_API_URL", "https://api.github.com"))

    def live_reader() -> datetime | None:
        return read_live_generated_at(site_transport, site_url, clock())

    if args.state == "stale":
        age_hours = validate_stale_inputs(args.generated_at, args.age_hours)
        outcome = raise_alarm(client, args.generated_at, age_hours, server_url, args.run_url, live_reader(), clock, int(stale_after))
    else:
        outcome = clear_alarms(client, args.run_url, live_reader, clock, int(stale_after))
    print(f"news-stale alarm ({args.state}): {outcome}")
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(f"## News stale alarm\n\n- Reported state: {args.state}\n- Outcome: {outcome}\n")
    return outcome


if __name__ == "__main__":
    try:
        main()
    except GitHubApiError as error:
        print(f"::error::{error}", file=sys.stderr)
        raise SystemExit(1) from error
