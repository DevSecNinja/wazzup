# Read-only MCP server

Wazzup's MCP server lets command-based clients read published news without
running the news pipeline. It exposes briefings, the full ranked article
candidate set, recorded score reasons, source health, and transparency reports.
It uses the official Python SDK over **stdio**. There is no HTTP listener.

## Install and connect

Use the Python toolchain declared in `.mise.toml`. From the repository:

```text
mise exec -- python -m pip install .
mise exec -- wazzup-mcp --help
```

The SDK version is pinned in `pyproject.toml` and `requirements.txt`; the build
backend is also pinned in `pyproject.toml`. Ordinary dependency installation
includes the SDK, but existing pipeline commands do not start or import the MCP
server. No package-registry publication is required.

Add a server entry to a client that supports stdio:

```json
{
  "command": "wazzup-mcp",
  "args": []
}
```

The equivalent module invocation is `python -m wazzup.mcp_server`. GUI clients
may not inherit your shell's mise environment. Use the absolute path to the
installed `wazzup-mcp` executable, or the absolute path to its Python interpreter
with `["-m", "wazzup.mcp_server"]` as arguments.

For example, a VS Code-style configuration uses:

```json
{
  "servers": {
    "wazzup": {
      "type": "stdio",
      "command": "wazzup-mcp",
      "args": []
    }
  }
}
```

These are documentation examples, not an automatically installed client
configuration. Review and enable the server in your client. Starting the command
in a terminal waits for MCP input; it is not an interactive news CLI. Protocol
messages use stdout and diagnostics use stderr.

The default source is the canonical Pages domain, `https://news.ravensberg.org/`.
The older `https://devsecninja.github.io/wazzup/` URL redirects there; the server
uses the canonical domain directly and rejects redirects. No GitHub token,
AI credential, feed secret, or local source configuration is needed.

Optional startup arguments are mutually exclusive:

| Argument                                 | Behavior                                                                                                                                   |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `--base-url https://example.com/wazzup/` | Read another Wazzup deployment. Supply the site URL, not its `data/` directory. HTTPS only; no credentials, query, fragment, or redirects. |
| `--data-dir <absolute-directory>`        | Read an existing local data snapshot containing `latest.json` and `manifest.json`. No network access or file writes.                       |

Use `--data-dir` with fixture-generated data for offline testing. It does not
generate or repair missing data. Installations behind an egress proxy can use
Python's standard HTTPS proxy environment configuration. Only the configured
artifact host needs data access; article links and feed endpoints are not fetched.

## Tools and resources

| Tool                      | Inputs                                                                          | Returns                                                                               |
| ------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `list_briefings`          | Optional `kind`, `after`, `before`, `limit`, `cursor`                           | Retained IDs, headlines, kinds, windows, timezone, generation time, and artifact URLs |
| `get_briefing`            | `ref`, default `"latest"`                                                       | Complete published briefing sections and original citations                           |
| `search_articles`         | Optional `query`, `source_id`, `interest`, `after`, `before`, `limit`, `cursor` | Matching published articles and their recorded ranking metadata                       |
| `get_article`             | Required `article_id`                                                           | Article or related-source detail with links and ranking provenance                    |
| `get_source_status`       | Optional `source_id`                                                            | Published health and fetch timestamps for all sources or one source                   |
| `get_transparency_report` | `ref`, default `"latest"`                                                       | The selected briefing's published transparency report and metrics                     |

`ref` accepts a briefing ID returned by `list_briefings`, `"latest"`, or an exact
kind: `"hourly"`, `"morning"`, `"evening"`, or `"manual"`. Kind aliases select the
newest retained briefing of that kind. A missing kind never substitutes another.

Search is case-insensitive literal matching over titles and summaries. An empty
query lists articles. Source and interest filters match exact IDs. Results include
candidates not selected for a briefing. There is no regex, semantic search, new
scoring, or inference.

`after` is inclusive and `before` is exclusive. Both require RFC3339 timestamps
with explicit offsets, such as `2026-12-10T07:00:00+01:00`. Briefing filters use
`windowEnd`; article filters use `publishedAt`. Comparison is by UTC instant,
not the date in an artifact pathname. Lists sort newest first with ID tie-breaking.

List/search operations default to 20 results and accept 1-100. Pass `nextCursor`
back as `cursor` with the same filters. Cursors are tied to the manifest snapshot;
restart pagination when the publication changes. `data.total` is the matching
count across the retained snapshot, not an estimate of all historical news.

Repeated primary article IDs use the newest published record. Related coverage
stays grouped in searches. Related-ID lookups also examine older retained snapshots,
so a newer primary record does not hide coverage still available in the archive.
Looking up a related citation ID returns
`parentArticleId` and `groupRanking`; the group score is not represented as an
independently computed score for that source. Score reasons are copied from the
published artifacts, not recalculated against current interests.

These fixed resources expose the same read layer with JSON MIME types:

- `wazzup://briefings/latest`
- `wazzup://manifest`
- `wazzup://sources/status`
- `wazzup://transparency/latest`

Tools are sufficient for clients without resource browsing. Resource
subscriptions, prompts, sampling, and elicitation are not implemented.

## Results, freshness, and failures

Successful tool results provide matching structured content and JSON text:

```text
data: the requested record, or {items: [...], total: ...} for a page
provenance:
  manifestGeneration: publication timestamp
  snapshot: manifest fingerprint used for pagination
  retrievedAt: time this result was assembled
  artifacts: [{url, generatedAt, ageSeconds}, ...]
nextCursor: continuation token, or null
```

Resources use the same envelope. The SDK publishes an output schema and
read-only/idempotent tool annotations. Actual read-only behavior does not depend
on clients honoring those annotations.

Retention follows `manifest.json`; its current configuration is three days.
The date-based cutoff can include the cutoff day, so the server does not assume
exactly three files. Kind-specific latest pointers can outlive retained files.
The server checks manifest membership rather than following those pointers.

Publication time is not retrieval time. Old published data remains old even
when fetched successfully. There is no freshness SLA or background updater.
Source health is a published snapshot, not a live check: `data.sources[].ok`
can be false in an otherwise successful MCP result.

Each operation is bounded:

| Bound                   | Maximum                                                         |
| ----------------------- | --------------------------------------------------------------- |
| Upstream JSON artifact  | 4 MiB                                                           |
| Tool/resource result    | 1 MiB, accounting conservatively for structured and text copies |
| Distinct artifacts read | 128                                                             |
| Network read timeout    | 10 seconds                                                      |
| Overall MCP operation   | 60 seconds                                                      |

The server memoizes within one operation only. It never uses an expired cache,
downloads release state as a fallback, triggers news generation, or silently
truncates citations. A mismatched publication or disappearing listed artifact
gets one metadata refresh and retry. A repeated mismatch is an explicit failure,
not a partial search presented as complete.

| Error prefix           | Meaning and response                                                                                       |
| ---------------------- | ---------------------------------------------------------------------------------------------------------- |
| `invalid_input`        | Correct the filters, timestamp, page size, or cursor encoding.                                             |
| `invalid_cursor`       | Snapshot or filters changed; restart without a cursor.                                                     |
| `not_retained`         | The requested briefing, article, or report is unavailable in retained data.                                |
| `not_found`            | Required metadata is missing, or a requested source ID is unknown.                                         |
| `invalid_data`         | Published JSON, schema, links, or citations violate the supported contract.                                |
| `upstream_error`       | Data cannot be read, a request failed, or a redirect was rejected. Check connectivity/proxy configuration. |
| `upstream_consistency` | Publication artifacts remain inconsistent after one retry. Retry later or inspect publishing.              |
| `limit_exceeded`       | Narrow the query/page size, or inspect an oversized artifact or slow upstream.                             |
| `configuration`        | Fix startup arguments. Invalid configuration exits before serving.                                         |

Tool execution errors set the MCP error flag instead of returning
success-shaped fallback data. Resource failures use protocol errors. A genuinely
empty search succeeds with an empty list.

## Exposure and future hosting

The server treats news text as untrusted content, preserves source attribution,
and does not fetch full articles. It accepts no tool-supplied URLs or local paths.
Remote artifact references are constrained to the configured site/data prefix;
local paths cannot escape the configured directory, including via symlinks.
Local artifacts must be regular files. POSIX reads reject symlink components;
Windows reads check the opened file's location before reading its contents.

Stdio runs on the MCP client's execution host and opens no inbound port. Clients
that only accept a URL need a separately implemented deployment. The existing
GitHub Pages site hosts JSON but cannot run an MCP process.

A future private Streamable HTTP service could share this query layer, but
requires explicit hosting, TLS, request controls, origin/host checks, and
authentication decisions. Browser-oriented reverse-proxy login redirects are
not automatically compatible with headless MCP clients. For interoperable
authenticated HTTP, follow MCP's OAuth protected-resource metadata and discovery
requirements. Do not expose an unauthenticated listener just to bypass that work.

No OpenClaw-specific deployment or compatibility claim is included. Writes,
bookmarks/read-state, configuration changes, workflow triggers, email delivery,
new AI models, longer retention, and remote hosting are outside this server.
