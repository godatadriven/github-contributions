import sys
import time
import types
from unittest import mock

import pandas as pd
import pytest
import requests

from github_contributions import api
from github_contributions.constants import DEFAULT_PR_COLUMNS, DEFAULT_REPO_COLUMNS


def _make_response(
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    json_data: dict | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    if json_data is not None:
        import json

        response._content = json.dumps(json_data).encode("utf-8")
    else:
        response._content = b"{}"
    return response


def test_wait_for_rate_limit_raises_when_wait_exceeds_deadline():
    reset_ts = int(time.time()) + 3600
    response = _make_response(
        status_code=403,
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(reset_ts),
        },
        json_data={"message": "API rate limit exceeded"},
    )
    deadline = time.monotonic() + 60

    with mock.patch("github_contributions.api.time.sleep") as mock_sleep:
        with pytest.raises(api.RateLimitBudgetExceeded):
            api.wait_for_rate_limit_to_reset(response, deadline=deadline)
        mock_sleep.assert_not_called()


def test_wait_for_rate_limit_raises_when_retry_after_exceeds_max_wait():
    response = _make_response(
        status_code=429,
        headers={"Retry-After": "120"},
        json_data={"message": "You have exceeded a secondary rate limit."},
    )

    with mock.patch("github_contributions.api.time.sleep") as mock_sleep:
        with pytest.raises(api.RateLimitBudgetExceeded):
            api.wait_for_rate_limit_to_reset(response, max_wait_seconds=60)
        mock_sleep.assert_not_called()


def test_wait_for_rate_limit_sleeps_when_within_budget():
    response = _make_response(
        status_code=429,
        headers={"Retry-After": "10"},
        json_data={"message": "You have exceeded a secondary rate limit."},
    )
    deadline = time.monotonic() + 300

    with mock.patch("github_contributions.api.time.sleep") as mock_sleep:
        api.wait_for_rate_limit_to_reset(
            response, deadline=deadline, max_wait_seconds=60
        )
        mock_sleep.assert_called_once_with(15)


def test_wait_for_rate_limit_raises_http_error_for_non_rate_limit():
    response = _make_response(status_code=500, json_data={"message": "Server error"})

    with pytest.raises(requests.HTTPError):
        api.wait_for_rate_limit_to_reset(response, deadline=time.monotonic() + 60)


def test_paginate_stops_immediately_when_deadline_reached():
    with mock.patch("github_contributions.api.requests.get") as mock_get:
        with pytest.raises(api.RateLimitBudgetExceeded):
            list(api.paginate("https://api.github.com/test", deadline=time.monotonic() - 1))
        mock_get.assert_not_called()


def test_sort_authors_prioritizes_unfetched_then_stalest():
    authors = {"charlie", "alice", "bob", "dave"}
    updates = {
        "alice": "2026-11-01T00:00:00Z",
        "dave": "2026-10-01T00:00:00Z",
    }
    assert api.sort_authors(authors, updates) == ["bob", "charlie", "dave", "alice"]


def _import_plugin_class():
    # Stub dbt.adapters.duckdb and duckdb if not installed in the test environment
    if "dbt.adapters.duckdb.plugins" not in sys.modules:
        for mod_name in [
            "dbt",
            "dbt.adapters",
            "dbt.adapters.duckdb",
            "dbt.adapters.duckdb.plugins",
            "dbt.adapters.duckdb.utils",
            "duckdb",
        ]:
            sys.modules.setdefault(mod_name, types.ModuleType(mod_name))

        class BasePlugin:
            pass

        sys.modules["dbt.adapters.duckdb.plugins"].BasePlugin = BasePlugin
        sys.modules["dbt.adapters.duckdb.utils"].SourceConfig = dict
        sys.modules["duckdb"].DuckDBPyConnection = object

    from github_contributions.plugin import Plugin

    return Plugin


def test_plugin_keeps_prs_and_repos_consistent_on_early_stop():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({"fetch_timeout_seconds": 300})

    def fake_iter_prs(author, headers, last_update=None, deadline=None, max_wait_seconds=None):
        if author == "alice":
            yield pd.DataFrame(
                [
                    {
                        "id": 1,
                        "html_url": "https://github.com/org/repo-a/pull/1",
                        "user_login": "alice",
                        "updated_at": "2026-11-01T00:00:00Z",
                    }
                ]
            )
            return
        if author == "bob":
            yield pd.DataFrame(
                [
                    {
                        "id": 2,
                        "html_url": "https://github.com/org/repo-b1/pull/2",
                        "user_login": "bob",
                        "updated_at": "2026-11-02T00:00:00Z",
                    },
                    {
                        "id": 3,
                        "html_url": "https://github.com/org/repo-b2/pull/3",
                        "user_login": "bob",
                        "updated_at": "2026-11-03T00:00:00Z",
                    },
                ]
            )
            return
        raise AssertionError(f"Should not fetch {author} after stopping early")

    def fake_fetch_repo(repository, headers, deadline=None, max_wait_seconds=None):
        if repository == "org/repo-b2":
            raise api.RateLimitBudgetExceeded("rate limit exceeded")
        return pd.DataFrame([{"id": hash(repository), "full_name": repository}])

    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", side_effect=fake_iter_prs),
        mock.patch("github_contributions.api.fetch_single_repository", side_effect=fake_fetch_repo),
    ):
        prs_df = plugin._pull_requests_to_df({"alice", "bob", "charlie"})
        repos_df = plugin._repositories_to_df()

    # Alice completed fully and is saved
    assert list(prs_df["user_login"]) == ["alice"]
    assert list(prs_df.columns) == DEFAULT_PR_COLUMNS

    # Bob's PRs were NOT committed because org/repo-b2 hit the rate limit,
    # keeping fct_pull_requests -> fct_repositories referential integrity intact.
    # org/repo-b1 was already fetched before the stop and is preserved for next run.
    assert set(repos_df["full_name"]) == {"org/repo-a", "org/repo-b1"}
    assert list(repos_df.columns) == DEFAULT_REPO_COLUMNS


def test_fetch_author_pull_requests_paginates_across_search_windows():
    requested_urls: list[str] = []

    def fake_get(url, **kwargs):
        requested_urls.append(url)
        if "updated:>=" not in url:
            return _make_response(
                json_data={
                    "total_count": 3,
                    "items": [
                        {"id": 1, "updated_at": "2024-01-01T00:00:00Z"},
                        {"id": 2, "updated_at": "2024-06-01T12:00:00Z"},
                    ],
                }
            )
        return _make_response(
            json_data={
                "total_count": 2,
                "items": [
                    {"id": 2, "updated_at": "2024-06-01T12:00:00Z"},
                    {"id": 3, "updated_at": "2025-01-01T00:00:00Z"},
                ],
            }
        )

    with mock.patch("github_contributions.api.requests.get", side_effect=fake_get):
        df = api.fetch_author_pull_requests(author="alice", headers={})

    assert len(requested_urls) == 2
    assert "sort=updated&order=asc" in requested_urls[0]
    assert "updated:>=2024-06-01T12:00:00Z" in requested_urls[1]
    assert list(df["id"]) == [1, 2, 3]


def test_fetch_author_pull_requests_stops_if_cursor_does_not_advance():
    def fake_get(url, **kwargs):
        return _make_response(
            json_data={
                "total_count": 5,
                "items": [
                    {"id": 1, "updated_at": "2024-06-01T12:00:00Z"},
                ],
            }
        )

    with mock.patch("github_contributions.api.requests.get", side_effect=fake_get) as mock_get:
        df = api.fetch_author_pull_requests(
            author="alice",
            headers={},
            last_update="2024-06-01T12:00:00Z",
        )

    assert mock_get.call_count == 1
    assert list(df["id"]) == [1]


def test_plugin_saves_completed_pages_of_in_progress_author_on_early_stop():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({"fetch_timeout_seconds": 300})

    def fake_iter_prs(author, headers, last_update=None, deadline=None, max_wait_seconds=None):
        yield pd.DataFrame(
            [
                {
                    "id": 10,
                    "html_url": "https://github.com/org/repo-1/pull/10",
                    "user_login": "alice",
                    "updated_at": "2024-01-01T00:00:00Z",
                }
            ]
        )
        raise api.RateLimitBudgetExceeded("rate limit exceeded on page 2")

    def fake_fetch_repo(repository, headers, deadline=None, max_wait_seconds=None):
        return pd.DataFrame([{"id": hash(repository), "full_name": repository}])

    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", side_effect=fake_iter_prs),
        mock.patch("github_contributions.api.fetch_single_repository", side_effect=fake_fetch_repo),
    ):
        prs_df = plugin._pull_requests_to_df({"alice"})
        repos_df = plugin._repositories_to_df()

    assert list(prs_df["id"]) == [10]
    assert set(repos_df["full_name"]) == {"org/repo-1"}


def test_fetch_author_pull_requests_skips_unsearchable_handle_422():
    response = _make_response(
        status_code=422,
        json_data={
            "message": "Validation Failed",
            "errors": [
                {
                    "message": "The listed users cannot be searched either because the users do not exist or you do not have permission to view the users.",
                    "resource": "Search",
                    "field": "q",
                    "code": "invalid",
                }
            ],
        },
    )

    with mock.patch("github_contributions.api.requests.get", return_value=response):
        df = api.fetch_author_pull_requests(author="alexlazarescu", headers={})

    assert df is None


def test_fetch_author_pull_requests_attributes_copilot_bot_prs_to_author():
    response = _make_response(
        json_data={
            "total_count": 3,
            "items": [
                {
                    "id": 100,
                    "updated_at": "2026-02-25T09:34:14Z",
                    "user": {"login": "Copilot", "type": "Bot"},
                },
                {
                    "id": 101,
                    "updated_at": "2026-02-25T09:45:00Z",
                    "user": {"login": "rajbos", "type": "User"},
                },
                {
                    "id": 102,
                    "updated_at": "2026-02-25T09:50:00Z",
                    "user": {"login": "dependabot[bot]", "type": "Bot"},
                },
            ],
        }
    )

    with mock.patch("github_contributions.api.requests.get", return_value=response):
        df = api.fetch_author_pull_requests(author="rajbos", headers={})

    assert list(df["user.login"]) == ["rajbos", "rajbos", "dependabot[bot]"]
    assert df.loc[df["id"] == 100, "pr_author_login"].iloc[0] == "Copilot"
    assert df.loc[df["id"] == 100, "agent_tools"].iloc[0] == "Copilot"
    assert df.loc[df["id"] == 100, "agent_signals"].iloc[0] == "copilot_author"


def test_detect_agent_attribution_signals():
    pr_node = {
        "id": "PR_1",
        "headRefName": "copilot/fix-bug",
        "body": "Generated with [Claude Code](https://claude.ai/code)",
        "author": {"login": "alice"},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "message": "Fix bug\n\nCo-authored-by: Claude <noreply@anthropic.com>\nCo-authored-by: Bob <bob@example.com>",
                        "authors": {
                            "nodes": [
                                {"name": "Alice", "email": "alice@example.com", "user": {"login": "alice"}},
                                {"name": "Copilot", "email": "198982749+Copilot@users.noreply.github.com", "user": {"login": "Copilot"}},
                            ]
                        },
                    }
                }
            ]
        },
    }
    tools, signals = api.detect_agent_attribution(pr_node)
    assert tools == ["Claude Code", "Copilot"]
    assert signals == ["branch_name", "co_authored_by", "pr_body"]


def test_detect_agent_attribution_copilot_variants_and_coderabbit():
    pr_node = {
        "id": "PR_3",
        "headRefName": "main",
        "body": "",
        "author": {"login": "alice"},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "message": (
                            "feat: stuff\n\n"
                            "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>\n"
                            "Co-authored-by: Copilot CLI <223556219+Copilot@users.noreply.github.com>\n"
                            "Co-authored-by: coderabbitai[bot] <136622811+coderabbitai[bot]@users.noreply.github.com>"
                        ),
                        "authors": {"nodes": []},
                    }
                }
            ]
        },
    }
    tools, signals = api.detect_agent_attribution(pr_node)
    assert tools == ["CodeRabbit", "Copilot"]
    assert signals == ["co_authored_by"]


def test_detect_agent_attribution_ignores_human_coauthors():
    pr_node = {
        "id": "PR_2",
        "headRefName": "feature/human-work",
        "body": "Normal PR description",
        "author": {"login": "alice"},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "message": (
                            "Pair programming\n\n"
                            "Co-authored-by: Bob <bob@example.com>\n"
                            "Co-authored-by: Claude Martin <claude@example.com>\n"
                            "Co-authored-by: Devin Smith <devin@example.com>"
                        ),
                        "authors": {
                            "nodes": [
                                {"name": "Alice", "email": "alice@example.com", "user": {"login": "alice"}},
                                {"name": "Bob", "email": "bob@example.com", "user": {"login": "bob"}},
                            ]
                        },
                    }
                }
            ]
        },
    }
    tools, signals = api.detect_agent_attribution(pr_node)
    assert tools == []
    assert signals == []


def test_graphql_request_raises_when_rate_limited_exceeds_budget():
    future_reset = "2099-01-01T00:00:00Z"
    rate_limited_resp = _make_response(
        status_code=200,
        json_data={
            "data": {"rateLimit": {"remaining": 0, "cost": 1, "resetAt": future_reset}},
            "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
        },
    )

    with mock.patch("github_contributions.api.requests.post", return_value=rate_limited_resp):
        with pytest.raises(api.RateLimitBudgetExceeded):
            api.graphql_request(
                query="query {}",
                variables={},
                headers={},
                max_wait_seconds=60,
            )


def test_enrich_pull_requests_retroactive_incremental_and_rate_limit_stop():
    prs_df = pd.DataFrame(
        [
            {
                "id": 1,
                "node_id": "PR_old_already_done",
                "updated_at": "2023-06-01T00:00:00Z",
                "agent_tools": "",
                "agent_signals": "",
                "agent_enriched_updated_at": "2023-06-01T00:00:00Z",
            },
            {
                "id": 2,
                "node_id": "PR_existing_older",
                "updated_at": "2024-02-01T00:00:00Z",
                "agent_tools": "",
                "agent_signals": "",
                "agent_enriched_updated_at": "",
            },
            {
                "id": 3,
                "node_id": "PR_existing_newer",
                "updated_at": "2026-03-01T00:00:00Z",
                "agent_tools": "Copilot",
                "agent_signals": "copilot_author",
                "agent_enriched_updated_at": "",
            },
        ]
    )

    seen_batches: list[list[str]] = []

    def fake_post(url, json=None, headers=None):
        ids = json["variables"]["ids"]
        seen_batches.append(ids)
        # First batch succeeds with remaining=1 and far-future resetAt -> stops before batch 2
        return _make_response(
            status_code=200,
            json_data={
                "data": {
                    "rateLimit": {
                        "limit": 5000,
                        "cost": 1,
                        "remaining": 1,
                        "resetAt": "2099-01-01T00:00:00Z",
                    },
                    "nodes": [
                        {
                            "id": "PR_existing_newer",
                            "headRefName": "copilot/update-deps",
                            "body": "",
                            "author": {"login": "Copilot"},
                            "commits": {
                                "nodes": [
                                    {
                                        "commit": {
                                            "message": (
                                                "Update\n\n"
                                                "Co-authored-by: Claude <noreply@anthropic.com>\n"
                                                "Co-authored-by: Bob <bob@example.com>"
                                            ),
                                            "authors": {
                                                "nodes": [
                                                    {
                                                        "name": "Copilot",
                                                        "email": "198982749+Copilot@users.noreply.github.com",
                                                        "user": {"login": "Copilot"},
                                                    }
                                                ]
                                            },
                                        }
                                    }
                                ]
                            },
                        }
                    ],
                }
            },
        )

    with mock.patch("github_contributions.api.requests.post", side_effect=fake_post):
        enriched = api.enrich_pull_requests_agent_signals(
            prs_df=prs_df,
            headers={},
            batch_size=1,
            max_wait_seconds=60,
        )

    # Newest un-enriched PR was processed first; already-enriched PR was skipped;
    # older PR was deferred because GraphQL remaining hit 1 with long resetAt.
    assert seen_batches == [["PR_existing_newer"]]

    newer_row = enriched.loc[enriched["id"] == 3].iloc[0]
    assert newer_row["pr_author_login"] == "Copilot"
    assert newer_row["head_ref_name"] == "copilot/update-deps"
    assert (
        newer_row["commit_authors"]
        == "Copilot <198982749+Copilot@users.noreply.github.com>"
    )
    assert newer_row["co_authored_by"] == (
        "Bob <bob@example.com>\nClaude <noreply@anthropic.com>"
    )
    assert newer_row["agent_tools"] == "Claude Code,Copilot"
    assert newer_row["agent_signals"] == "branch_name,co_authored_by,copilot_author"
    assert newer_row["agent_enriched_updated_at"] == "2026-03-01T00:00:00Z"

    older_row = enriched.loc[enriched["id"] == 2].iloc[0]
    assert older_row["agent_enriched_updated_at"] == ""


def test_plugin_backfills_missing_agent_columns_on_existing_duckdb():
    old_prs_df = pd.DataFrame(
        [
            {
                "id": 1,
                "node_id": "PR_legacy",
                "user_login": "alice",
                "updated_at": "2024-01-01T00:00:00Z",
                "html_url": "https://github.com/org/repo/pull/1",
            }
        ]
    )
    old_repos_df = pd.DataFrame([{"full_name": "org/repo"}])

    class FakeCursor:
        def __init__(self):
            self._last_query = ""

        def execute(self, query):
            self._last_query = query
            return self

        def fetchall(self):
            return [("src_pull_requests",), ("src_repositories",)]

        def df(self):
            if "src_pull_requests" in self._last_query:
                return old_prs_df.copy()
            return old_repos_df.copy()

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({"GITHUB_TOKEN": "test-token"})
    plugin.configure_connection(FakeConn())

    assert "pr_author_login" in plugin._duckdb_src_pull_requests_df.columns
    assert "head_ref_name" in plugin._duckdb_src_pull_requests_df.columns
    assert "commit_authors" in plugin._duckdb_src_pull_requests_df.columns
    assert "co_authored_by" in plugin._duckdb_src_pull_requests_df.columns
    assert "agent_tools" in plugin._duckdb_src_pull_requests_df.columns
    assert "agent_signals" in plugin._duckdb_src_pull_requests_df.columns
    assert "agent_enriched_updated_at" in plugin._duckdb_src_pull_requests_df.columns
    assert plugin._duckdb_src_pull_requests_df["agent_enriched_updated_at"].iloc[0] == ""




