# Detailed Design: MCP Server & Tool Design

## 1. Purpose

Expose retrieval and inspection functionality as Model Context Protocol (MCP) tools, enabling AI agents to search and inspect data using the *pointer-then-fetch* workflow. (For categories and detailed developer use cases, see [Product Definition & Use Cases](13_product_definition_and_use_cases.md)).

---

## 2. Tool Reference Index

*   `shiori_search(query, filters?)`: Performs unified hybrid semantic + keyword search (RRF, k=60). Returns a list of matched chunk pointers and content snippets.
*   `shiori_keyword_search(query, filters?)`: Morphologically tokenized exact-match search. Used to locate precise identifier matches.
*   `shiori_list_tree(path?, source_type?, extension?, repo?)`: Lists indexed files. Filterable by `source_type` (`doc` or `code`), file extension (e.g. `.py`, `.md`), and `repo` (Issue #43). Returns mapping `{"entries": [...]}`. On Phase 1 clone refresh failure, includes `stale: true` and `refresh_error` metadata (omitted on success, debounce, or doc-only) (Issue #458).
*   `shiori_read_file(path, start_line?, end_line?, repo?)`: Reads local files from the shallow repository clone (supports line range slicing). On Phase 1 clone refresh failure, continues serving the on-disk clone and marks response with `stale: true` and `refresh_error` (omitted on success/debounce) (Issue #457).
*   `shiori_read_issue(number, numbers?, repo?, exclude_noise_bots?, issue_number?, issue_no?)`: Retrieves full issue or PR thread timelines sequentially. `number` also accepts the aliases `issue_number` / `issue_no` (same meaning; batch `numbers` does not). `numbers` fetches a batch (up to 50). Setting `exclude_noise_bots=true` filters out comments from non-allowlisted bots (Issue #44).
*   `shiori_pr_changes(number, repo?, include_diff?)`: Retrieves a list of modified files in a PR. Returns file path, status, and line counts. Setting `include_diff=true` also returns unified diff and stats. Computed from git clone directly (`git diff --name-status` + `--numstat`) — no longer depends on the `pr_changes` DB table. `blob_url` is omitted (not available from git alone) (Issue #259).
*   `shiori_pr_diff(number, path?, repo?)`: Computes and returns the unified Git diff of a PR without modifying the local active working tree (Issue #96). **Breaking change (v2)**: no longer returns `head_sha` / `base_sha` (removed the `pr_changes` DB dependency). The diff is now computed purely from the clone (Issue #259).
*   `shiori_pr_review_comments(number, repo?)`: Lists review comments with line numbers and file paths (Issue #96).
*   `shiori_issue_links(number, repo?)`: Analyzes issue descriptions and comments to identify cross-references (such as closes, duplicate, refs, or mentions), returning target title and state (Issue #97).
*   `shiori_read_pr_file(number, path, range?, repo?)`: Fetches the file content at the head commit of a PR by pulling a temporary ref (Issue #81).
*   `shiori_grep(pattern, repo?, path?, regex?, ignore_case?, max_results?)`: Performs line-level ripgrep search inside cloned repositories. Designed as a Stage-2 search. Setting `repo="*"` executes cross-repository searches (Issue #146, #151). On Phase 1 clone refresh failure, searches intact stale clone and reports `stale: true`, `refresh_error`, and `stale_repos` (`[{"repo": ..., "error": ...}]`). Missing clones are reported in `skipped_repos` (`[{"repo": ..., "reason": ...}]`) and set `partial: true` (Issue #457, #458).
*   `shiori_status(repo?)`: Queries system health, sync state cursors, and database row allocations per repository (Issue #22, #31). Reports `auto_sync_running` thread health, token provider strategies, and warning logs (Issue #187, #196). In addition to DB metadata, surfaces independent `tool_refresh_consecutive_failures` and `tool_refresh_last_error` from process-local memory, independent of background sync failures (Issue #460). **Omitting `repo` returns an aggregate summary, not every record** (Issue #423): `summary` carries the fleet-wide counts and `repos` carries full per-repo records only for repos that are *not* healthy (most severe first, up to a size budget; the rest are named in `summary`). Passing `repo` returns that one repo's full record unchanged. See [Status Aggregate Default](#31-status-aggregate-default-issue-423).
*   `shiori_report(template, repo?, path?, kind?, public_only?, max_results?, prog_lang?, max_chars?)`: Generates a structured report from the on-disk clone (`_ensure_phase1` refreshes it first; the `api_reference` template additionally reads the search index for cross-linking). Templates: `stats`, `module_tree`, `symbol_index`, `api_reference` (Issue #279). On Phase 1 refresh failure, generates report from on-disk clone and marks response with `stale: true` and `refresh_error` (Issue #457).

> **v2.0 Deprecation**: The `shiori_ingest` MCP tool has been deprecated. Synchronization is managed via CLI (`python -m shiori ingest`) or background polling (`SHIORI_SYNC_INTERVAL_SECONDS`).

Every executed search is recorded in the `search_log` table as explicit version 2 inline snapshots, including exact content/hash and source identity from the ranked row, plus fused and pre-fusion scoring. Legacy rows keep NULL snapshot metadata. Searches issued through MCP also record the protocol version the request runs under and the client's declared name and version, in both the `initialize` handshake era and the 2026-07-28 envelope era. A server-minted UUID `session_key` groups handshake-era calls on one connection; it is NULL in the 2026-07-28 era, which has no server-side session, so grouping there falls back to client plus time. None of these values comes from HTTP headers; legacy rows and searches issued outside MCP keep NULL for all four columns. Search takes a shared transaction advisory lock before candidate reads; forget takes the exclusive lock before index and eligible log deletion, and both require READ COMMITTED with an explicit transaction. Forget removes matching result objects from version 2 logs at every ID; legacy unversioned logs remain untouched. Query and filters remain. Forget holds an exclusive lock, so searches wait while it runs; large repositories can hold it longer. WAL, backups, and exported sheets are outside this purge. Index updates, reindex, and rebuild retain snapshots. Estimated logical growth is 86 KB/day / 31 MB/year at 8 searches/day and 7.15 results/search; differing display snippets add extra bytes. A synthetic 991-byte content snapshot measured 1,489 bytes for the JSONB result and 1,608 bytes for its whole search_log row via pg_column_size on PostgreSQL 16. This single-row measurement does not predict TOAST/WAL/index/backup growth.

The six item-read tools (`shiori_read_file`, `shiori_read_issue`, `shiori_read_pr_file`, `shiori_pr_changes`, `shiori_pr_diff`, `shiori_pr_review_comments`) record a `read_log` row after a successful read: the tool name, the resolved repo, `issue_no` and/or `path`, and the same four client fields as `search_log`. Item content is never stored. Writes honour the same logging switch as `search_log` and never fail the tool call. `forget` removes a repo's read rows; rebuild keeps them, because reads are a log like `search_log`. `prune_search_log` prunes `read_log` with the same `SHIORI_SEARCH_LOG_RETENTION_DAYS`, so reads never outlive the searches they are joined to. Reads are joined to searches by client plus time window plus item, not by session: the read-only query in `docs/queries/read_after_search.sql` lists, per client, the searches followed by the returned items that were opened. In the 2026-07-28 envelope era there is no server-side session, so two concurrent instances of one client name and version cannot be told apart, and their reads can be attributed to each other's searches when both touch the same item within the window.

---

## 3. Status Warning Triggers (Issue #31, #35, #187)

The `warnings` list in `shiori_status` automatically identifies the following system warnings:

| Warning Condition | Meaning |
|---|---|
| `age_seconds` exceeds stale threshold | The index has not synced recently. The threshold is `max(sync_interval_seconds * 30, 300s)` when auto-sync is enabled, and 24 hours otherwise. |
| `consecutive_failures > 0` | Sync attempts are failing. Logs the `last_error` exception. |
| `tool_refresh_consecutive_failures > 0` | Tool-path Phase 1 clone refreshes are failing. Logs `tool_refresh_last_error`. Process-local lifetime, cleared on next successful tool refresh (Issue #460). |
| Token Provider initialization error | Token configurations are broken (reports `token_provider: "error"`, Issue #193). |
| `chunks["issue"] + chunks["pr_review"] < items_in_db // 2` | Matched chunks are abnormally low compared to database items. Indicates indexing drops. |
| Missing categories in sync state | Incremental ingestion is incomplete. |

### 3.1 Status Aggregate Default (Issue #423)

`shiori_status()` **without** `repo` is the tool's dominant call (91% of recorded
calls omit it), and it was the one that did not fit: a full record per repo came to
53,836 characters on the 62-repo deployment. The no-repo call therefore returns an
aggregate instead:

*   `summary` -- total / healthy / unhealthy repo counts, a per-condition breakdown
    (`unhealthy_counts`: `with_warnings`, `index_stale`, `never_indexed`, `failing`,
    `tool_refresh_failing`, `with_pending`),
    the `pending_count` total across all repos, and the single oldest repo by
    `age_seconds` (name, role, age).
*   `repos` -- full records for **unhealthy repos only**, each carrying exactly the
    fields it has always carried. Empty when every repo is healthy.
*   `sync_intervals`, `clone_refresh_debounce_seconds` and `token_provider` are
    unchanged, so existing consumers keep working.

A repo is **unhealthy** when any of these holds; otherwise it is healthy and is
counted in `summary` rather than listed:

| Condition | Meaning | Summary Counter |
|---|---|---|
| `warnings` non-empty | Any trigger from the table above fired. | `unhealthy_counts.with_warnings` |
| `index_stale` | The on-disk clone is ahead of the indexed content. | `unhealthy_counts.index_stale` |
| `never_indexed` | A clone exists but was never indexed. | `unhealthy_counts.never_indexed` |
| `consecutive_failures > 0` | Sync attempts are failing. | `unhealthy_counts.failing` |
| `tool_refresh_consecutive_failures > 0` | Tool-path Phase 1 clone refreshes are failing (Issue #460). Number of repos with failures > 0. | `unhealthy_counts.tool_refresh_failing` |
| `pending_count` truthy | An index run left issue items unprocessed. | `unhealthy_counts.with_pending` |

The no-repo response is **size-bounded even when the fleet degrades** --
the case that matters most.  Unhealthy records are emitted in severity
order (failing syncs first, then failing tool refreshes, then never-indexed,
then stale, then pending, then plain warnings; longest-since-sync first within a class)
until the serialized `repos` payload would exceed the 8,000-char budget
(`_NO_REPO_REPOS_CHAR_BUDGET`); every unhealthy repo cut off by the
budget is named in `summary.omitted_repo_names`, with the count in
`summary.omitted_repos` -- explicit, never silently truncated.  Without
this cap the response re-inflates to ~54k chars exactly when the fleet is
worst-case (e.g. a token-provider outage, Issue #193, or a sync-host
failure aging every repo past its threshold), i.e. when an operator is
most likely to call the no-repo form.  The trade-off is deliberate: on a
badly degraded fleet `repos` is a subset of the unhealthy repos, and the
omitted ones are named so the operator can still act on each of them.

Making `repo` mandatory was rejected: it would force callers into one call per
configured repo. Passing `repo` still returns that repo's full record whether it is
healthy or not, and that response shape is unchanged (no `summary` key).

---

## 4. Design Guidelines

*   **Explicit Tool Descriptions**: Since AI model routing accuracy decreases as tool counts grow, each tool description clearly details its purpose. `shiori_search` is explicitly marked as the primary entry point.
*   **Pointer Principle**: Tool results return pointers to avoid bloat. PR diff contents are read dynamically via `shiori_pr_changes` or `shiori_pr_diff` rather than indexed.
*   **PR File Read Isolation**: `shiori_read_pr_file` pulls PR branches to an isolated temporary git reference (`refs/shiori/tmp-{uuid}`) and deletes the ref on completion. This prevents concurrent read requests from causing race conditions or modifying the cloned workspace.

---

## 5. Decisions

*   `shiori_search` is the unified hybrid search tool, managing Reciprocal Rank Fusion (RRF) internally (Issue #40).
*   `shiori_keyword_search` is kept for exact identifier matching.
*   `shiori_read_pr_file` is created to fetch file contents at PR head without modifying the main branch (Issue #81).
*   `shiori_grep` supports cross-repository searches via `repo="*"` (Issue #151).
*   `shiori_grep` defaults `regex` to `True` to match developer habits. Fixed-string matching is supported by passing `regex=False` (Issue #152).
*   **BREAKING**: Unambiguous omitted `repo` resolution (Issue #459). When `repo` is omitted on targeted tools (`shiori_read_file`, `shiori_read_issue`, `shiori_read_pr_file`, `shiori_grep`, `shiori_list_tree`, `shiori_report`, `shiori_pr_changes`, `shiori_pr_diff`, `shiori_pr_review_comments`, `shiori_issue_links`):
    1. If exactly one repository is configured, use it immediately without cwd inference.
    2. Else if cwd inference returns a configured repository, use it (stdio compatibility).
    3. Otherwise raise an error stating ambiguity, configured repository count, and remedy (`repo="owner/name"` or unique short name; for `shiori_grep`, `repo="*"`). Silent fallback to the first configured repository is removed and callers relying on it now fail. Search filter resolution (`_resolve_repo_filter(None)`) remains unchanged (searches all configured repositories).

---

## 6. Tool-Contract Map (Issue #340)

The server `instructions` text is the Map: the search workflow, the shared `repo` parameter
semantics, and the store summary (search index / clone on disk / GitHub API) are documented
there once; tool docstrings carry no copy. Each tool's docstring is that tool's Contract:
its *precise* data-source contract as a one-line `Data sources:` sentence. mcp 2.x serves the
docstring verbatim as the description; keep the line at top level, never under an `Args:`
section (under SDK v1 everything from `Args:` onward was dropped from the visible
description, per Issue #550 -- the placement rule survives the SDK line either way).
`tests/test_tool_contracts.py` enumerates the live tool registry and fails if any tool is
missing that line. The table below is the category-level summary; it does not replace the
per-tool docstrings.

| Category | Tools | Needs |
|---|---|---|
| ① search | `shiori_search`, `shiori_keyword_search` | search index (chunks) -- embedding required |
| ②a GitHub REST API | `shiori_read_issue`, `shiori_pr_review_comments`, `shiori_issue_links` | GitHub REST API, live on every call; `issue_items` only as optional enrichment |
| ②b PR-head git fetch | `shiori_pr_changes`, `shiori_pr_diff`, `shiori_read_pr_file` | own `git fetch` of the PR head/base ref against the on-disk clone -- neither the Phase 1 refresh nor the REST API |
| ③ clone read | `shiori_read_file`, `shiori_grep`, `shiori_list_tree` | clone on disk (`_ensure_phase1`); exception: `shiori_list_tree(source_type='doc')` reads the `doc_files` index instead of walking the clone |
| ④ state | `shiori_status`, `shiori_report` | DB metadata (`shiori_status` without `repo` returns an aggregate summary plus full records for the most severe unhealthy repos up to a size budget, Issue #423; `shiori_report` also refreshes the clone, and reads the search index for its `api_reference` template) |

Frozen design decisions (ratified in Issue #340/#347; do not re-litigate without a new issue):

*   Category ②a stays API-direct. There is no caching layer for it, and none is planned;
    `issue_items` remains supplementary enrichment only (currently exercised by
    `shiori_issue_links` for target titles and inbound refs), never the primary source.
*   Neither ②a nor ②b calls `_ensure_phase1`. ②b's git fetch is its own contract,
    documented in each tool's own docstring; it starts from the clone but does not
    perform the Phase 1 refresh.
*   Category ③ (plus `shiori_report`) keep `_ensure_phase1`. When Phase 1 clone refresh fails, tools continue serving the intact on-disk clone and surface failure metadata (`stale: true`, `refresh_error`, `stale_repos`, `partial: true`) rather than failing the call (Issues #457, #458, #460).

---

## 7. Web Dashboard (shared app, no second process)

`register_dashboard(mcp)` (`src/shiori/dashboard.py`) mounts a human-facing
browser dashboard on the **same** Starlette app and port as the MCP endpoint
rather than running a second process. It registers several
`@mcp.custom_route` JSON endpoints under `/api/`, and serves the built
single-page app as static files at `/` -- appended to the private
`_custom_starlette_routes` list as a `Mount`, since mcp 2.0.0 still offers no
public API for mounting a Starlette sub-app. When `dashboard_dist` (the
built SPA next to the package) is absent, a fallback 404 page telling the
operator to run `npm install && npm run build` in the `dashboard/` directory
is served at `/` instead.

| Route | Backing function |
|---|---|
| `GET /api/repos` | `settings.repos` (configured repository list) |
| `GET /api/search` | `search.semantic_search` / `search.keyword_search` via `_conn`, `_get_embedder`, `_resolve_repo_filter` |
| `GET /api/read_file` | `mcp_server.read_file` |
| `GET /api/issue` | `mcp_server.read_issue` |
| `GET /api/report` | `mcp_server.report` |

The `/api/` routes reuse the same underlying functions as the MCP tools
instead of duplicating logic: `mcp_server.py` re-exports `_get_embedder` and
`_resolve_repo_filter` with `# noqa: F401 — re-export for dashboard` comments
for exactly this purpose, and the tool functions themselves are imported
directly. Query parameters map onto the tools' keyword arguments; missing
required parameters return HTTP 400 and tool errors surface as HTTP 500.
