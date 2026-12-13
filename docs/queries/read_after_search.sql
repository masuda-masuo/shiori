-- read_after_search.sql -- which search results a client opened next (issue #475)
--
-- Read-only. Run against the shiori database (psql or any client).
--
-- A read_log row r is attributed to a search_log row s when all of these hold:
--   * r.client_name = s.client_name;
--   * s.created_at <= r.created_at <= s.created_at + the read window below;
--   * r.repo equals the repo of a result element in s.results, and that
--     element is the item that was read: compare issue_no when the read has
--     one, otherwise compare path. A PR-file read (shiori_read_pr_file, or
--     shiori_pr_diff with a path) records both and is matched at PR level by
--     issue_no, on purpose: search results carry the PR, not the PR head file;
--   * the session_key values agree when both are non-NULL (this only narrows
--     the match; it is never required, because the envelope era has none).
--
-- LIMITATION (2026-07-28 envelope era): there is no server-side session, so
-- session_key is NULL and two concurrent instances of the same client name and
-- version cannot be told apart. Their reads can be attributed to each other's
-- searches when both touch the same item within the window. Handshake-era
-- clients carry a per-connection session_key, which narrows the match.
--
-- The single tunable value is the read window in the params CTE below.

WITH params AS (
    -- >>> READ WINDOW: change this one value. Default 30 minutes. <<<
    SELECT INTERVAL '30 minutes' AS read_window
)
SELECT
    s.id                AS search_id,
    s.created_at        AS search_time,
    s.client_name       AS client_name,
    s.query             AS query,
    r.created_at        AS read_time,
    r.tool              AS tool,
    r.repo              AS repo,
    r.issue_no          AS issue_no,
    r.path              AS path,
    matched.result_rank AS result_rank
FROM search_log AS s
JOIN read_log AS r
  ON r.client_name = s.client_name
 AND r.created_at >= s.created_at
 AND r.created_at <= s.created_at + (SELECT read_window FROM params)
 AND (r.session_key IS NULL OR s.session_key IS NULL OR r.session_key = s.session_key)
CROSS JOIN LATERAL (
    SELECT e.ord AS result_rank
      FROM jsonb_array_elements(s.results) WITH ORDINALITY AS e(item, ord)
     WHERE e.item->>'repo' = r.repo
       AND CASE
             WHEN r.issue_no IS NOT NULL
               THEN (e.item->>'issue_no')::integer = r.issue_no
             ELSE e.item->>'path' = r.path
           END
     ORDER BY e.ord
     LIMIT 1
) AS matched
ORDER BY s.client_name, s.created_at, r.created_at, matched.result_rank;
