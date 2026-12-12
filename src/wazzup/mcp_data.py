from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_BASE_URL = "https://news.ravensberg.org/"
KINDS = ("hourly", "morning", "evening", "manual")
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_RESULT_BYTES = 1024 * 1024
MAX_ARTIFACTS = 128
OPERATION_SECONDS = 60
READ_SECONDS = 10
DATE_PATH = r"\d{4}/\d{2}/\d{2}"
EDITION = r"(?:hourly-\d{2}|morning|evening|manual)"
PATH_PATTERNS = {
    "briefings": rf"briefings/{DATE_PATH}/{EDITION}\.json",
    "articles": rf"articles/{DATE_PATH}\.json",
    "transparencyReports": rf"transparency/{DATE_PATH}/{EDITION}\.json",
}


class DataError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class SnapshotChanged(DataError):
    def __init__(self):
        super().__init__("upstream_consistency", "Published data changed or is incomplete; retry the request.")


def require(condition: bool, message: str, code: str = "invalid_data") -> None:
    if not condition:
        raise DataError(code, message)


def timestamp(value: Any, code: str = "invalid_data") -> datetime:
    require(
        isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value
        ) is not None,
        "Expected an RFC3339 timestamp with a timezone.",
        code,
    )
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (ValueError, OverflowError):
        raise DataError(code, "Invalid timestamp.") from None


def fields(payload: Any, expected: dict[str, type], *, allow_empty: tuple[str, ...] = ("summary", "message")) -> None:
    require(isinstance(payload, dict), "Expected a JSON object.")
    for key, kind in expected.items():
        value = payload.get(key)
        require(type(value) is kind and (kind is not str or bool(value) or key in allow_empty), f"Invalid or missing {key}.")


def strings(value: Any) -> None:
    require(isinstance(value, list) and all(isinstance(item, str) and item for item in value), "Expected a string list.")


def source_url(value: Any) -> None:
    require(isinstance(value, str) and not re.search(r"[\s\\]", value), "Invalid source URL.")
    try:
        parsed = urlsplit(value)
        require(parsed.scheme in ("https", "http") and bool(parsed.hostname) and parsed.username is None, "Invalid source URL.")
        parsed.port
    except ValueError:
        raise DataError("invalid_data", "Invalid source URL.") from None


def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON object key.")
        result[key] = value
    return result


def reject_constant(value: str) -> None:
    raise DataError("invalid_data", "Non-finite JSON numbers are not supported.")


def finite_float(value: str) -> float:
    number = float(value)
    require(math.isfinite(number), "Non-finite JSON numbers are not supported.")
    return number


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class ArtifactProvenance:
    url: str
    generatedAt: str
    ageSeconds: float


@dataclass
class Provenance:
    manifestGeneration: str
    snapshot: str
    retrievedAt: str
    artifacts: list[ArtifactProvenance]


@dataclass
class QueryResult:
    data: dict[str, Any]
    provenance: Provenance
    nextCursor: str | None = None


@dataclass
class Budget:
    deadline: float = field(default_factory=lambda: time.monotonic() + OPERATION_SECONDS)
    paths: set[str] = field(default_factory=set)

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "Operation deadline exceeded.", "limit_exceeded")
        return remaining

    def consume(self, path: str) -> None:
        self.remaining()
        self.paths.add(path)
        require(len(self.paths) <= MAX_ARTIFACTS, "Too many artifacts for one operation.", "limit_exceeded")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        raise DataError("upstream_error", "Artifact redirects are not allowed.")


def windows_path(value: str) -> Path:
    return Path("\\\\" + value[8:] if value.startswith("\\\\?\\UNC\\") else value.removeprefix("\\\\?\\"))


def windows_file_path(fd: int) -> Path:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_path.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = get_path(handle, None, 0, 0)
    require(size > 0, "Cannot determine the opened artifact location.", "upstream_error")
    buffer = ctypes.create_unicode_buffer(size + 1)
    length = get_path(handle, buffer, len(buffer), 0)
    require(0 < length < len(buffer), "Cannot determine the opened artifact location.", "upstream_error")
    return windows_path(buffer.value)


class ArtifactReader:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, data_dir: Path | None = None):
        self.data_dir = data_dir.resolve() if data_dir is not None else None
        if self.data_dir is not None:
            require(self.data_dir.is_dir(), "The data directory must exist.", "configuration")
        try:
            parsed = urlsplit(base_url)
            valid = (
                parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
                and "?" not in base_url and "#" not in base_url
                and re.fullmatch(r"/[A-Za-z0-9._/-]*", parsed.path or "/") is not None
                and not any(part in (".", "..") for part in parsed.path.split("/"))
                and not re.search(r"[\s\\]", base_url)
            )
            parsed.port
        except ValueError:
            valid = False
        require(bool(valid), "The base URL must be an HTTPS site URL without credentials, traversal, query, or fragment.", "configuration")
        self.base_url = base_url.rstrip("/") + "/data/"

    def location(self, path: str) -> str:
        require(re.fullmatch(r"[A-Za-z0-9_/-]+\.json", path) is not None, "Invalid artifact path.")
        if self.data_dir is None:
            return self.base_url + path
        resolved = (self.data_dir / path).resolve()
        require(resolved.is_relative_to(self.data_dir), "Artifact path escapes the data directory.")
        return resolved.as_uri()

    @contextmanager
    def local_stream(self, path: str) -> Iterator[BinaryIO]:
        assert self.data_dir is not None
        with ExitStack() as cleanup:
            target = self.data_dir / path
            if os.name == "nt":
                require(stat.S_ISREG(target.stat().st_mode), "Artifact must be a regular file.")
                fd = os.open(target, os.O_RDONLY | os.O_BINARY)
            else:
                flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                parts = target.parts
                directory = os.open(parts[0], flags | os.O_DIRECTORY)
                cleanup.callback(os.close, directory)
                for part in parts[1:-1]:
                    directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                    cleanup.callback(os.close, directory)
                fd = os.open(parts[-1], flags, dir_fd=directory)
            cleanup.callback(os.close, fd)
            require(stat.S_ISREG(os.fstat(fd).st_mode), "Artifact must be a regular file.")
            if os.name == "nt":
                require(windows_file_path(fd).is_relative_to(windows_path(str(self.data_dir))),
                        "Artifact path escapes the data directory.")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                yield stream

    def _read_bytes(self, path: str, budget: Budget) -> bytes:
        location = self.location(path)
        budget.consume(path)
        try:
            if self.data_dir is not None:
                context = self.local_stream(path)
            else:
                request = Request(location, headers={"Accept": "application/json", "User-Agent": "wazzup-mcp"})
                context = build_opener(NoRedirects()).open(request, timeout=min(READ_SECONDS, budget.remaining()))
            with context as stream:
                chunks: list[bytes] = []
                length = 0
                while True:
                    budget.remaining()
                    chunk = stream.read1(min(65536, MAX_ARTIFACT_BYTES + 1 - length))
                    budget.remaining()
                    if not chunk:
                        require(getattr(stream, "length", None) in (None, 0), "Incomplete artifact response.", "upstream_error")
                        return b"".join(chunks)
                    length += len(chunk)
                    require(length <= MAX_ARTIFACT_BYTES, "Artifact exceeds the size limit.", "limit_exceeded")
                    chunks.append(chunk)
        except HTTPError as exc:
            code = "not_found" if exc.code == 404 else "upstream_error"
            exc.close()
            raise DataError(code, f"Artifact request failed (HTTP {exc.code}).") from None
        except FileNotFoundError:
            raise DataError("not_found", "Published artifact is missing.") from None
        except (URLError, OSError, HTTPException):
            raise DataError("upstream_error", "Cannot read published data; check availability and proxy configuration.") from None

    def read(self, path: str, budget: Budget) -> dict[str, Any]:
        try:
            payload = json.loads(
                self._read_bytes(path, budget), object_pairs_hook=strict_object,
                parse_constant=reject_constant, parse_float=finite_float,
            )
        except DataError:
            raise
        except (ValueError, RecursionError):
            raise DataError("invalid_data", "Artifact is not a supported JSON document.") from None
        fields(payload, {"schemaVersion": int, "generatedAt": str})
        require(payload["schemaVersion"] == 1, "Unsupported artifact schema version.")
        timestamp(payload["generatedAt"])
        return payload

    def query(self, operation: str, **arguments: Any) -> QueryResult:
        budget = Budget()
        for attempt in range(2):
            try:
                snapshot = Snapshot(self, budget)
                data, cursor = snapshot.query(operation, **arguments)
                snapshot.verify()
                now = datetime.now(UTC)
                result = QueryResult(data, Provenance(
                    snapshot.manifest["generatedAt"], snapshot.identity, now.isoformat(),
                    [ArtifactProvenance(self.location(path), payload["generatedAt"],
                                        (now - timestamp(payload["generatedAt"])).total_seconds())
                     for path, payload in sorted(snapshot.cache.items())],
                ), cursor)
                payload = asdict(result)
                text = json.dumps(payload, indent=2)
                wire = {"content": [{"type": "text", "text": text}], "structuredContent": payload}
                require(len(json.dumps(wire).encode()) + 1024 <= MAX_RESULT_BYTES,
                        "Result exceeds the size limit; narrow the query or page size.", "limit_exceeded")
                budget.remaining()
                return result
            except SnapshotChanged:
                if attempt:
                    raise
        raise AssertionError("Unreachable")


class Snapshot:
    def __init__(self, reader: ArtifactReader, budget: Budget):
        self.reader, self.budget = reader, budget
        self.cache: dict[str, dict[str, Any]] = {}
        self.manifest = self.load("manifest.json")
        fields(self.manifest, {"canonicalFormat": str, "retentionDays": int, **{key: list for key in PATH_PATTERNS}})
        require(self.manifest["canonicalFormat"] == "json" and self.manifest["retentionDays"] > 0, "Invalid manifest.")
        self.paths: set[str] = set()
        for key, pattern in PATH_PATTERNS.items():
            strings(self.manifest[key])
            require(len(set(self.manifest[key])) == len(self.manifest[key]), "Duplicate manifest entry.")
            for path in self.manifest[key]:
                require(re.fullmatch(pattern, path) is not None, "Invalid manifest artifact path.")
                self.paths.add(path)
        self.identity = fingerprint(self.manifest)
        self.latest = self.load("latest.json")
        fields(self.latest, {"canonicalFormat": str, "latestBriefingUrl": str, "latestArticlesUrl": str, "health": dict})
        require(self.latest["canonicalFormat"] == "json", "Invalid latest metadata.")
        fields(self.latest["health"], {"ok": bool, "sourceCount": int, "failedSourceCount": int})
        require(0 <= self.latest["health"]["failedSourceCount"] <= self.latest["health"]["sourceCount"], "Invalid source counts.")
        if self.latest["generatedAt"] != self.manifest["generatedAt"]:
            raise SnapshotChanged()
        self.pointer("latestBriefingUrl", "briefings")
        self.pointer("latestArticlesUrl", "articles")

    def load(self, path: str) -> dict[str, Any]:
        self.budget.remaining()
        if path not in self.cache:
            try:
                payload = self.reader.read(path, self.budget)
            except DataError as exc:
                if exc.code == "not_found" and path not in ("manifest.json", "latest.json"):
                    raise SnapshotChanged() from None
                raise
            if hasattr(self, "manifest") and timestamp(payload["generatedAt"]) > timestamp(self.manifest["generatedAt"]):
                raise SnapshotChanged()
            self.cache[path] = payload
        return self.cache[path]

    def pointer(self, key: str, collection: str) -> str:
        value = self.latest.get(key)
        require(isinstance(value, str) and value.startswith("data/"), "Invalid latest artifact pointer.")
        path = value.removeprefix("data/")
        require(re.fullmatch(PATH_PATTERNS[collection], path) is not None, "Invalid latest artifact pointer.")
        if path not in self.manifest[collection]:
            raise SnapshotChanged()
        return path

    def verify(self) -> None:
        current = self.reader.read("manifest.json", self.budget)
        latest = self.reader.read("latest.json", self.budget)
        if fingerprint(current) != self.identity or fingerprint(latest) != fingerprint(self.latest):
            raise SnapshotChanged()

    def briefing(self, path: str) -> dict[str, Any]:
        item = self.load(path)
        if path == self.pointer("latestBriefingUrl", "briefings") and item["generatedAt"] != self.latest["generatedAt"]:
            raise SnapshotChanged()
        fields(item, {"id": str, "kind": str, "headline": str, "windowStart": str, "windowEnd": str,
                      "timezone": str, "language": str, "sections": list, "sourceItemIds": list, "citations": list})
        require(item["kind"] in KINDS and item["language"] == "en", "Invalid briefing kind or language.")
        require(timestamp(item["windowStart"]) <= timestamp(item["windowEnd"]), "Invalid briefing window.")
        strings(item["sourceItemIds"])
        ids = set(item["sourceItemIds"])
        citation_ids: set[str] = set()
        for citation in item["citations"]:
            fields(citation, {"itemId": str, "title": str, "url": str, "sourceId": str, "sourceName": str, "publishedAt": str})
            source_url(citation["url"])
            timestamp(citation["publishedAt"])
            citation_ids.add(citation["itemId"])
        require(citation_ids == ids, "Briefing citations do not match source item IDs.")
        require(bool(item["sections"]), "Briefing has no sections.")
        for section in item["sections"]:
            fields(section, {"title": str, "bullets": list}, allow_empty=("title",))
            for bullet in section["bullets"]:
                fields(bullet, {"text": str, "citations": list})
                strings(bullet["citations"])
                require(set(bullet["citations"]).issubset(ids), "Unknown briefing citation.")
        return item

    def select_briefing(self, ref: str) -> tuple[str, dict[str, Any]]:
        require(isinstance(ref, str) and 0 < len(ref) <= 256, "Invalid briefing reference.", "invalid_input")
        if ref == "latest":
            path = self.pointer("latestBriefingUrl", "briefings")
            return path, self.briefing(path)
        candidates = [(path, self.briefing(path)) for path in self.manifest["briefings"]]
        candidates.sort(key=lambda pair: (timestamp(pair[1]["generatedAt"]), pair[1]["id"]), reverse=True)
        for path, item in candidates:
            if (ref in KINDS and item["kind"] == ref) or item["id"] == ref:
                return path, item
        raise DataError("not_retained", "No retained briefing matches the requested ID or kind.")

    def article_snapshots(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for path in sorted(self.manifest["articles"]):
            payload = self.load(path)
            if path == self.pointer("latestArticlesUrl", "articles") and payload["generatedAt"] != self.latest["generatedAt"]:
                raise SnapshotChanged()
            fields(payload, {"items": list})
            for item in payload["items"]:
                self.validate_article(item, ranked=True)
                records.append({**item, "generatedAt": payload["generatedAt"], "artifactUrl": self.reader.location(path)})
        records.sort(key=lambda item: (timestamp(item["generatedAt"]), item["artifactUrl"], item["id"]), reverse=True)
        return records

    def articles(self) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        for item in self.article_snapshots():
            records.setdefault(item["id"], item)
        return list(records.values())

    def validate_article(self, item: Any, ranked: bool = False) -> None:
        fields(item, {"schemaVersion": int, "id": str, "title": str, "url": str, "canonicalUrl": str, "sourceId": str,
                      "sourceName": str, "publishedAt": str, "summary": str})
        require(item["schemaVersion"] == 1, "Unsupported article schema version.")
        source_url(item["url"])
        source_url(item["canonicalUrl"])
        timestamp(item["publishedAt"])
        if ranked:
            fields(item, {"scoreReasons": list, "matchedInterests": list, "freshnessBucket": str})
            score = item.get("score")
            try:
                finite = type(score) in (int, float) and math.isfinite(score)
            except OverflowError:
                finite = False
            require(finite, "Invalid article score.")
            strings(item["scoreReasons"])
            strings(item["matchedInterests"])
            related = item.get("relatedItems", [])
            require(isinstance(related, list), "Invalid related articles.")
            for child in related:
                self.validate_article(child)

    def validate_source(self, source: Any) -> None:
        fields(source, {"sourceId": str, "ok": bool, "fetchedAt": str, "itemCount": int, "message": str})
        timestamp(source["fetchedAt"])
        require(source["itemCount"] >= 0, "Invalid source item count.")
        if source.get("lastArticleAt") is not None:
            timestamp(source["lastArticleAt"])

    def page(self, rows: list[dict[str, Any]], limit: int, cursor: str | None, scope: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        require(type(limit) is int and 1 <= limit <= 100, "Page size must be between 1 and 100.", "invalid_input")
        token = fingerprint({"snapshot": self.identity, "filters": scope})
        offset = 0
        if cursor is not None:
            require(isinstance(cursor, str) and len(cursor) <= 1024, "Invalid cursor.", "invalid_input")
            try:
                decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            except (ValueError, binascii.Error, RecursionError):
                raise DataError("invalid_input", "Invalid cursor.") from None
            require(isinstance(decoded, dict) and set(decoded) == {"scope", "offset"}, "Invalid cursor.", "invalid_input")
            require(decoded["scope"] == token, "Snapshot or filters changed; restart pagination.", "invalid_cursor")
            offset = decoded["offset"]
            require(type(offset) is int and 0 <= offset <= len(rows), "Invalid cursor offset.", "invalid_input")
        end = offset + limit
        next_cursor = None
        if end < len(rows):
            next_cursor = base64.urlsafe_b64encode(json.dumps({"scope": token, "offset": end}).encode()).decode()
        return {"items": rows[offset:end], "total": len(rows)}, next_cursor

    def query(
        self, operation: str, *, ref: str = "latest", article_id: str = "",
        source_id: str | None = None, interest: str | None = None, kind: str | None = None,
        query: str = "", after: str | None = None, before: str | None = None,
        limit: int = 20, cursor: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        start = timestamp(after, "invalid_input") if after is not None else None
        end = timestamp(before, "invalid_input") if before is not None else None
        require(start is None or end is None or start < end, "after must precede before.", "invalid_input")
        require(kind is None or kind in KINDS, "Invalid briefing kind.", "invalid_input")
        for value in (query, source_id, interest, article_id):
            require(value is None or (isinstance(value, str) and len(value) <= 1024), "Invalid query argument.", "invalid_input")

        def in_window(value: str) -> bool:
            instant = timestamp(value)
            return (start is None or instant >= start) and (end is None or instant < end)

        if operation == "manifest":
            return self.manifest, None
        if operation in ("get_briefing", "get_transparency_report"):
            path, briefing = self.select_briefing(ref)
            if operation == "get_briefing":
                return briefing, None
            report_path = path.replace("briefings/", "transparency/", 1)
            require(report_path in self.manifest["transparencyReports"], "No retained transparency report for this briefing.", "not_retained")
            report = self.load(report_path)
            fields(report, {"id": str, "kind": str, "windowStart": str, "windowEnd": str, "timezone": str,
                            "language": str, "title": str, "summary": str, "sections": list, "metrics": dict, "failedSources": list})
            for key in ("kind", "windowStart", "windowEnd", "generatedAt"):
                if report[key] != briefing[key]:
                    raise SnapshotChanged()
            for section in report["sections"]:
                fields(section, {"title": str, "bullets": list}, allow_empty=("title",))
                strings(section["bullets"])
            fields(report["metrics"], {key: int for key in ("sourceCount", "failedSourceCount", "rawItemCount", "selectedItemCount")})
            require(all(report["metrics"][key] >= 0 for key in ("sourceCount", "failedSourceCount", "rawItemCount", "selectedItemCount")),
                    "Invalid transparency metrics.")
            strings(report["metrics"].get("selectedSourceItemIds"))
            for source in report["failedSources"]:
                self.validate_source(source)
            return report, None
        if operation == "list_briefings":
            rows = []
            for path in self.manifest["briefings"]:
                item = self.briefing(path)
                if (kind is None or item["kind"] == kind) and in_window(item["windowEnd"]):
                    rows.append({**{key: item[key] for key in (
                        "id", "kind", "headline", "windowStart", "windowEnd", "generatedAt", "timezone"
                    )}, "artifactUrl": self.reader.location(path)})
            rows.sort(key=lambda row: (-timestamp(row["windowEnd"]).timestamp(), row["id"]))
            return self.page(rows, limit, cursor, {"operation": operation, "kind": kind, "after": str(start), "before": str(end)})
        if operation in ("search_articles", "get_article"):
            articles = self.article_snapshots() if operation == "get_article" else self.articles()
            if operation == "get_article":
                for item in articles:
                    if item["id"] == article_id:
                        return item, None
                for item in articles:
                    for child in item.get("relatedItems", []):
                        if child["id"] == article_id:
                            return {**child, "parentArticleId": item["id"], "groupRanking": {
                                key: item[key] for key in ("score", "scoreReasons", "matchedInterests", "freshnessBucket")
                            }, "generatedAt": item["generatedAt"], "artifactUrl": item["artifactUrl"]}, None
                raise DataError("not_retained", "No retained article matches the requested ID.")
            needle = query.casefold()
            rows = [item for item in articles if
                    (needle in item["title"].casefold() or needle in item["summary"].casefold())
                    and (source_id is None or item["sourceId"] == source_id)
                    and (interest is None or interest in item["matchedInterests"])
                    and in_window(item["publishedAt"])]
            rows.sort(key=lambda row: (-timestamp(row["publishedAt"]).timestamp(), row["id"]))
            return self.page(rows, limit, cursor, {"operation": operation, "query": needle, "source": source_id,
                                                  "interest": interest, "after": str(start), "before": str(end)})
        if operation == "get_source_status":
            payload = self.load("sources/status.json")
            fields(payload, {"sources": list})
            if payload["generatedAt"] != self.latest["generatedAt"]:
                raise SnapshotChanged()
            for source in payload["sources"]:
                self.validate_source(source)
            if source_id is None:
                return payload, None
            selected = [source for source in payload["sources"] if source["sourceId"] == source_id]
            require(bool(selected), "Unknown source ID in the published status.", "not_found")
            return {**payload, "sources": selected}, None
        raise DataError("invalid_input", "Unknown operation.")
