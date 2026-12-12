"""Open or close the news-stale alarm issue (#373).

The trigger Worker in ``worker/`` dispatches ``news-stale.yml`` with
``state=stale`` when the live site stops updating, and ``news.yml`` dispatches it
with ``state=fresh`` after a successful generation. The relay runs this module
with the workflow ``GITHUB_TOKEN`` so the issue is authored by
github-actions[bot] and reaches the owner's notifications.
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
from datetime import datetime
from typing import Any

LABEL = "news-stale"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "The live news site has not regenerated for hours (opened and closed by the trigger Worker)"
ISSUE_TITLE = "News site is stale"
API_VERSION = "2022-11-28"
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 60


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


def urllib_transport(method: str, url: str, headers: Mapping[str, str], data: bytes | None) -> ApiResponse:
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            status, response_headers = response.status, response.headers
    except urllib.error.HTTPError as error:
        raw, status, response_headers = error.read(), error.code, error.headers
    lowered = {key.lower(): value for key, value in (response_headers or {}).items()}
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = None
    return ApiResponse(status, lowered, body)


def retry_delay(response: ApiResponse, attempt: int) -> float | None:
    """Seconds to wait before retrying, or None when the failure is final."""
    remaining = response.headers.get("x-ratelimit-remaining")
    retry_after = response.headers.get("retry-after")
    rate_limited = response.status == 429 or (response.status == 403 and (retry_after or remaining == "0"))
    if not rate_limited and response.status < 500:
        return None
    if retry_after and retry_after.isdigit():
        delay = float(retry_after)
    elif rate_limited and remaining == "0" and response.headers.get("x-ratelimit-reset", "").isdigit():
        delay = float(response.headers["x-ratelimit-reset"]) - time.time()
    else:
        delay = float(2**attempt)
    return min(max(delay, 1.0), MAX_RETRY_DELAY_SECONDS)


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
            "User-Agent": "wazzup-stale-alarm",
            "X-GitHub-Api-Version": API_VERSION,
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        url = f"{self.api_url}/repos/{self.repository}{path}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = self.transport(method, url, headers, data)
            if 200 <= response.status < 300 or response.status in allow:
                return response
            delay = retry_delay(response, attempt)
            if delay is None or attempt == MAX_ATTEMPTS:
                raise GitHubApiError(method, path, response)
            print(f"::warning::{method} {path} returned HTTP {response.status}; retrying in {delay:.0f}s")
            self.sleep(delay)
        raise AssertionError("unreachable")


def find_open_alarms(client: GitHubClient) -> list[int]:
    response = client.request("GET", f"/issues?labels={LABEL}&state=open&per_page=100")
    return sorted(issue["number"] for issue in response.body or [] if "pull_request" not in issue)


def ensure_label(client: GitHubClient) -> None:
    # label-sync normally creates it from .github/labels.yaml; this covers a
    # first alarm before that sync ran.
    if client.request("GET", f"/labels/{LABEL}", allow=(404,)).status == 404:
        client.request(
            "POST",
            "/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
            allow=(422,),
        )


def alarm_body(generated_at: str, age_hours: int, server_url: str, repository: str, run_url: str) -> str:
    repo_url = f"{server_url}/{repository}"
    return "\n".join(
        [
            f"The live news site has not regenerated for about {age_hours} hours. Its `data/latest.json` reports `generatedAt: {generated_at}`.",
            "",
            f"The trigger Worker ([worker/README.md]({repo_url}/blob/main/worker/README.md#when-the-news-stale-issue-opens)) raised this alarm through [this relay run]({run_url}).",
            f"Check the [News workflow runs]({repo_url}/actions/workflows/news.yml) and their gate decisions, then follow the runbook.",
            "",
            "This issue closes automatically after the next successful generation. Refs #373.",
        ]
    )


def raise_alarm(client: GitHubClient, generated_at: str, age_hours: int, server_url: str, run_url: str) -> str:
    open_issues = find_open_alarms(client)
    if open_issues:
        return f"kept #{open_issues[0]} open"
    ensure_label(client)
    response = client.request(
        "POST",
        "/issues",
        {
            "title": ISSUE_TITLE,
            "body": alarm_body(generated_at, age_hours, server_url, client.repository, run_url),
            "labels": [LABEL],
        },
    )
    return f"opened #{response.body['number']}"


def clear_alarms(client: GitHubClient, run_url: str, generated_at: str = "") -> str:
    open_issues = find_open_alarms(client)
    data_note = f" The latest data is from `{generated_at}`." if generated_at else ""
    for number in open_issues:
        client.request(
            "POST",
            f"/issues/{number}/comments",
            {"body": f"News regenerated successfully ([relay run]({run_url})).{data_note} Closing the alarm."},
        )
        client.request("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})
    return f"closed {', '.join(f'#{number}' for number in open_issues)}" if open_issues else "no open alarm"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open or close the Wazzup news-stale alarm issue")
    parser.add_argument("--state", choices=("stale", "fresh"), required=True)
    parser.add_argument("--generated-at", default="")
    parser.add_argument("--age-hours", default="")
    parser.add_argument("--run-url", default="")
    return parser.parse_args(argv)


def validate_stale_inputs(generated_at: str, age_hours: str) -> int:
    try:
        datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"--generated-at must be an ISO 8601 timestamp, got {generated_at!r}") from exc
    if not age_hours.isdigit():
        raise SystemExit(f"--age-hours must be a non-negative integer, got {age_hours!r}")
    return int(age_hours)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None, client: GitHubClient | None = None) -> str:
    args = parse_args(argv)
    env = os.environ if environ is None else environ
    server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
    if client is None:
        token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
        repository = env.get("GITHUB_REPOSITORY")
        if not token or not repository:
            raise SystemExit("GITHUB_TOKEN and GITHUB_REPOSITORY are required")
        client = GitHubClient(repository, token, env.get("GITHUB_API_URL", "https://api.github.com"))
    if args.state == "stale":
        age_hours = validate_stale_inputs(args.generated_at, args.age_hours)
        outcome = raise_alarm(client, args.generated_at, age_hours, server_url, args.run_url)
    else:
        outcome = clear_alarms(client, args.run_url, args.generated_at)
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
