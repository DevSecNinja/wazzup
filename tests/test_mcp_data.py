from __future__ import annotations

import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from wazzup.ai import SummaryResponse, TransparencyReportResponse
from wazzup.mcp_data import ArtifactReader, Budget, DataError, NoRedirects
from wazzup.models import AppConfig, ContentItem, ScoredItem, SourceStatus
from wazzup.publisher import publish_outputs, write_data

NOW = datetime(2026, 12, 10, 9, tzinfo=UTC)
BRIEFING = "briefings/2026/12/10/hourly-09.json"
ARTICLES = "articles/2026/12/10.json"
REPORT = "transparency/2026/12/10/hourly-09.json"


def publish_snapshot(public: Path) -> Path:
    primary = ContentItem(
        1, "article-a", "source-a", "Source A", "A", "rss", "Security release",
        "https://example.com/a", "https://example.com/a", "2026-12-10T08:00:00Z",
        "2026-12-10T08:30:00Z", [], ["security"], "en", "A useful summary.", "hash-a", "ref-a",
    )
    related = replace(primary, id="related-a", source_id="source-b", url="https://example.com/related")
    featured = ScoredItem(replace(primary, related_items=(related,)), 40, ["Interest match"], ["security"], "group-a", "fresh")
    other = ScoredItem(replace(primary, id="article-b", title="Cloud news", summary="Not curated.",
                               published_at="2026-12-10T07:00:00Z"), 25, ["Source weight"], ["cloud"], "group-b", "recent")
    summary = SummaryResponse(
        "Latest news",
        [{"title": "News", "bullets": [{"text": "Release details.", "citations": ["article-a", "related-a"]}]}],
        {"type": "fake"},
    )
    report = TransparencyReportResponse(
        "Selection report", "Why these articles.", [{"title": "Selection", "bullets": ["Selected one story."]}],
        {"type": "fake"},
    )
    for kind, hour in (("morning", 7), ("hourly", 9)):
        end = NOW.replace(hour=hour)
        publish_outputs(
            public, kind, NOW.replace(hour=0), end, end,
            AppConfig("en", 3, "Europe/Amsterdam", "07:00", "20:00", []),
            [featured], summary, report, [SourceStatus("source-a", False, end.isoformat(), 2, "Fixture failure")],
            article_items=[featured, other],
        )
    return public / "data"


class ReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = publish_snapshot(Path(self.temp.name))
        self.reader = ArtifactReader(data_dir=self.root)

    def payload(self, path: str) -> dict:
        return json.loads((self.root / path).read_text(encoding="utf-8"))

    def change(self, path: str, **updates) -> None:
        write_data(self.root / path, {**self.payload(path), **updates})

    def test_published_contract_keeps_candidates_citations_and_score_reasons(self) -> None:
        result = self.reader.query("get_briefing")
        self.assertEqual(["article-a", "related-a"], result.data["sourceItemIds"])
        self.assertEqual("https://example.com/a", result.data["citations"][0]["url"])
        self.assertEqual("Europe/Amsterdam", result.data["timezone"])
        self.assertEqual(2, self.reader.query("search_articles").data["total"])
        detail = self.reader.query("get_article", article_id="article-b")
        self.assertEqual("Not curated.", detail.data["summary"])
        self.assertEqual(["Source weight"], detail.data["scoreReasons"])
        related = self.reader.query("get_article", article_id="related-a").data
        self.assertNotIn("score", related)
        self.assertEqual(40, related["groupRanking"]["score"])
        self.assertEqual("article-a", related["parentArticleId"])
        self.assertTrue(result.provenance.artifacts)
        self.assertTrue(all(item.ageSeconds >= 0 for item in result.provenance.artifacts))

    def test_retained_kind_resolution_ignores_expired_kind_pointer(self) -> None:
        self.change("latest.json", latestMorningBriefingUrl="data/briefings/2020/01/01/morning.json")
        self.assertEqual("morning", self.reader.query("get_briefing", ref="morning").data["kind"])
        retained = [path for path in self.payload("manifest.json")["briefings"] if "morning" not in path]
        self.change("manifest.json", briefings=retained)
        with self.assertRaisesRegex(DataError, "not_retained"):
            self.reader.query("get_briefing", ref="morning")
        with self.assertRaisesRegex(DataError, "not_retained"):
            self.reader.query("get_briefing", ref="unknown")

    def test_transparency_and_recorded_source_failure(self) -> None:
        report = self.reader.query("get_transparency_report").data
        self.assertEqual(1, report["metrics"]["selectedItemCount"])
        self.assertFalse(self.reader.query("get_source_status", source_id="source-a").data["sources"][0]["ok"])
        with self.assertRaisesRegex(DataError, "not_found"):
            self.reader.query("get_source_status", source_id="unknown")
        self.change("manifest.json", transparencyReports=[])
        with self.assertRaisesRegex(DataError, "not_retained"):
            self.reader.query("get_transparency_report")

    def test_literal_search_and_time_boundaries(self) -> None:
        result = self.reader.query(
            "search_articles", query="SECURITY", source_id="source-a", interest="security",
            after="2026-12-10T09:00:00+01:00", before="2026-12-10T09:00:01+01:00",
        )
        self.assertEqual(["article-a"], [item["id"] for item in result.data["items"]])
        self.assertEqual(0, self.reader.query("search_articles", query=".*").data["total"])
        self.assertEqual(0, self.reader.query("search_articles", before="2026-12-10T08:00:00Z", interest="security").data["total"])
        self.assertEqual(1, self.reader.query("list_briefings", after="2026-12-10T09:00:00Z").data["total"])
        for kwargs in ({"after": "2026-12-10"}, {"after": "2026-12-10T08:00:00"}, {"after": NOW.isoformat(), "before": NOW.isoformat()}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(DataError, "invalid_input"):
                self.reader.query("search_articles", **kwargs)

    def test_pagination_is_bound_to_filters_and_snapshot(self) -> None:
        first = self.reader.query("search_articles", limit=1)
        self.assertEqual("article-a", first.data["items"][0]["id"])
        second = self.reader.query("search_articles", limit=1, cursor=first.nextCursor)
        self.assertEqual("article-b", second.data["items"][0]["id"])
        self.assertIsNone(second.nextCursor)
        with self.assertRaisesRegex(DataError, "invalid_cursor"):
            self.reader.query("search_articles", query="changed", cursor=first.nextCursor)
        self.change("manifest.json", retentionDays=4)
        with self.assertRaisesRegex(DataError, "invalid_cursor"):
            self.reader.query("search_articles", cursor=first.nextCursor)
        for kwargs in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"cursor": "not-base64"}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(DataError, "invalid_input"):
                self.reader.query("search_articles", **kwargs)

    def test_duplicate_snapshots_prefer_newer_generation(self) -> None:
        old = self.payload(ARTICLES)
        old["generatedAt"] = (NOW - timedelta(days=1)).isoformat()
        old["items"][0]["title"] = "Outdated title"
        write_data(self.root / "articles/2026/12/09.json", old)
        self.change("manifest.json", articles=["articles/2026/12/09.json", ARTICLES])
        result = self.reader.query("search_articles")
        self.assertEqual(2, result.data["total"])
        self.assertEqual("Security release", result.data["items"][0]["title"])

    def test_empty_published_summary_and_message_are_valid(self) -> None:
        articles = self.payload(ARTICLES)
        articles["items"][0]["summary"] = ""
        write_data(self.root / ARTICLES, articles)
        statuses = self.payload("sources/status.json")
        statuses["sources"][0]["message"] = ""
        write_data(self.root / "sources/status.json", statuses)
        self.assertEqual("", self.reader.query("get_article", article_id="article-a").data["summary"])
        self.assertEqual("", self.reader.query("get_source_status").data["sources"][0]["message"])

    def test_missing_artifact_retries_once_without_partial_success(self) -> None:
        (self.root / ARTICLES).unlink()
        with patch.object(self.reader, "read", wraps=self.reader.read) as read:
            with self.assertRaisesRegex(DataError, "upstream_consistency"):
                self.reader.query("search_articles")
        self.assertEqual(2, sum(call.args[0] == ARTICLES for call in read.call_args_list))

    def test_metadata_change_during_read_retries_clean_snapshot(self) -> None:
        original = self.reader.read
        calls = 0

        def changing_read(path, budget):
            nonlocal calls
            payload = original(path, budget)
            if path == "manifest.json":
                calls += 1
                if calls == 2:
                    self.change("manifest.json", retentionDays=4)
                    return original(path, budget)
            return payload

        with patch.object(self.reader, "read", side_effect=changing_read):
            self.assertEqual(2, self.reader.query("search_articles").data["total"])
        self.assertEqual(4, calls)

    def test_metadata_mismatch_and_invalid_payloads_fail_explicitly(self) -> None:
        self.change("latest.json", generatedAt="2026-12-10T08:00:00Z")
        with self.assertRaisesRegex(DataError, "upstream_consistency"):
            self.reader.query("manifest")
        self.change("latest.json", generatedAt=self.payload("manifest.json")["generatedAt"])
        for raw in ('[]', '{"schemaVersion":2,"generatedAt":"2026-12-10T09:00:00Z"}',
                    '{"schemaVersion":1,"schemaVersion":1}', '{"value":NaN}', '{"value":1e9999}', '{"broken":', 'null'):
            with self.subTest(raw=raw):
                (self.root / ARTICLES).write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(DataError, "invalid_data"):
                    self.reader.query("search_articles")

    def test_unknown_citations_and_unsafe_source_links_are_rejected(self) -> None:
        data = self.payload(BRIEFING)
        data["sections"][0]["bullets"][0]["citations"] = ["unknown"]
        write_data(self.root / BRIEFING, data)
        with self.assertRaisesRegex(DataError, "Unknown briefing citation"):
            self.reader.query("get_briefing")
        articles = self.payload(ARTICLES)
        articles["items"][0]["url"] = "javascript:alert(1)"
        write_data(self.root / ARTICLES, articles)
        with self.assertRaisesRegex(DataError, "Invalid source URL"):
            self.reader.query("get_article", article_id="article-a")

    def test_out_of_range_score_is_an_explicit_data_error(self) -> None:
        articles = self.payload(ARTICLES)
        articles["items"][0]["score"] = 10 ** 400
        write_data(self.root / ARTICLES, articles)
        with self.assertRaisesRegex(DataError, "invalid_data: Invalid article score"):
            self.reader.query("search_articles")

    def test_manifest_paths_and_base_urls_cannot_escape(self) -> None:
        for path in ("../secret.json", "/secret.json", "https://example.com/secret.json",
                     "articles/%2e%2e/secret.json", "articles\\secret.json", ARTICLES + "?key=x"):
            with self.subTest(path=path):
                self.change("manifest.json", articles=[path])
                with self.assertRaisesRegex(DataError, "Invalid manifest"):
                    self.reader.query("manifest")
        for base in ("http://example.com/", "https://user:pass@example.com/", "https://example.com/../",
                     "https://example.com/%2e%2e/", "https://example.com/?key=x", "https://example.com/#fragment"):
            with self.subTest(base=base), self.assertRaisesRegex(DataError, "configuration"):
                ArtifactReader(base_url=base)

    def test_local_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as external:
            target = Path(external) / "outside.json"
            target.write_text("{}", encoding="utf-8")
            link = self.root / ARTICLES
            link.unlink()
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"Symlink creation unavailable: {exc}")
            with self.assertRaisesRegex(DataError, "escapes"):
                self.reader.query("search_articles")

    def test_resolved_path_escape_without_symlink_privileges(self) -> None:
        path_type = type(self.root)
        original = path_type.resolve
        target = (self.root / ARTICLES).resolve()
        escaped = self.root.resolve().parent / "outside.json"

        def resolve(path, *args, **kwargs):
            return escaped if path == target else original(path, *args, **kwargs)

        with patch.object(path_type, "resolve", resolve), self.assertRaisesRegex(DataError, "escapes"):
            self.reader.query("search_articles")

    def test_limits_and_deadline_are_enforced(self) -> None:
        with patch("wazzup.mcp_data.MAX_ARTIFACT_BYTES", 10), self.assertRaisesRegex(DataError, "limit_exceeded"):
            self.reader.query("search_articles")
        with patch("wazzup.mcp_data.MAX_RESULT_BYTES", 10), self.assertRaisesRegex(DataError, "limit_exceeded"):
            self.reader.query("get_briefing")
        with patch("wazzup.mcp_data.MAX_ARTIFACTS", 2), self.assertRaisesRegex(DataError, "limit_exceeded"):
            self.reader.query("search_articles")
        with self.assertRaisesRegex(DataError, "deadline"):
            self.reader.read("latest.json", Budget(deadline=0))

    def test_remote_request_is_bounded_and_failures_are_safe(self) -> None:
        reader = ArtifactReader()
        raw = json.dumps(self.payload("manifest.json")).encode()
        with patch("wazzup.mcp_data.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(raw)
            self.assertEqual(3, reader.read("manifest.json", Budget())["retentionDays"])
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual("https://news.ravensberg.org/data/manifest.json", request.full_url)
            self.assertNotIn("Authorization", request.headers)
            self.assertLessEqual(opener.return_value.open.call_args.kwargs["timeout"], 10)
            for error in (URLError("secret-detail"), TimeoutError("secret-detail"),
                          HTTPError(request.full_url, 500, "secret-detail", {}, None)):
                opener.return_value.open.side_effect = error
                with self.subTest(error=type(error).__name__), self.assertRaises(DataError) as caught:
                    reader.read("manifest.json", Budget())
                self.assertNotIn("secret-detail", str(caught.exception))
        with self.assertRaisesRegex(DataError, "redirects"):
            NoRedirects().redirect_request(None, None, 302, "", {}, "https://example.com/")


if __name__ == "__main__":
    unittest.main()
