import sys
import time
import types
from pathlib import Path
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


def _mock_verified(df, *args, **kwargs):
    return df.assign(pr_metadata_verified="true")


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


def test_paginate_retries_disconnected_next_page():
    first = _make_response(headers={"Link": '<https://api.github.com/page2>; rel="next"'})
    second = _make_response()
    with (
        mock.patch("github_contributions.api.requests.get", side_effect=[
            first, requests.ConnectionError("Remote end closed connection"), second,
        ]) as get,
        mock.patch("github_contributions.api.time.sleep") as sleep,
    ):
        assert list(api.paginate("https://api.github.com/page1")) == [first, second]
    assert [call.args[0] for call in get.call_args_list] == [
        "https://api.github.com/page1", "https://api.github.com/page2",
        "https://api.github.com/page2",
    ]
    sleep.assert_called_once_with(1)


def test_graphql_retries_timeout():
    response = _make_response(json_data={"data": {"nodes": []}})
    with (
        mock.patch("github_contributions.api.requests.post", side_effect=[
            requests.Timeout("timeout"), response,
        ]) as post,
        mock.patch("github_contributions.api.time.sleep"),
    ):
        assert api.graphql_request("query", {"ids": []}, {}) == {"data": {"nodes": []}}
    assert post.call_count == 2
    assert post.call_args_list[0] == post.call_args_list[1]


def test_connection_retries_are_bounded_and_propagate_failure():
    with (
        mock.patch("github_contributions.api.requests.get", side_effect=requests.ConnectionError("offline")) as get,
        mock.patch("github_contributions.api.time.sleep") as sleep,
        pytest.raises(requests.ConnectionError, match="offline"),
    ):
        list(api.paginate("https://api.github.com/test"))
    assert get.call_count == 4
    assert sleep.call_args_list == [mock.call(1), mock.call(2), mock.call(4)]


def test_connection_retry_respects_deadline():
    with (
        mock.patch("github_contributions.api.requests.get", side_effect=requests.ConnectionError("offline")) as get,
        mock.patch("github_contributions.api.time.sleep") as sleep,
        pytest.raises(api.RateLimitBudgetExceeded, match="GitHub API retry"),
    ):
        list(api.paginate("https://api.github.com/test", deadline=time.monotonic() + 0.5))
    get.assert_called_once()
    sleep.assert_not_called()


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
        try:
            __import__("duckdb")
        except ModuleNotFoundError:
            pass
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
        if not hasattr(sys.modules["duckdb"], "DuckDBPyConnection"):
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
        mock.patch("github_contributions.api.verify_pull_request_metadata", side_effect=_mock_verified),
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


@pytest.mark.parametrize("cached_name", ["old/repo", "new/renamed"])
def test_plugin_resolves_cached_and_redirected_repository_names(cached_name):
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_repositories_df = pd.DataFrame([
        {"id": 42, "full_name": cached_name},
        {"id": 43, "full_name": "old/repo-extra"},
    ])

    def pr(number, repo):
        api_url = f"https://api.github.com/repos/{repo}"
        return {
            **dict.fromkeys(DEFAULT_PR_COLUMNS, ""),
            "id": number, "user_login": "alice", "pr_metadata_verified": "true",
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "repository_url": api_url, "url": f"{api_url}/issues/{number}",
            "pull_request_url": f"{api_url}/pulls/{number}",
            "body": "See https://github.com/old/repo/pull/1",
        }

    plugin._duckdb_src_pull_requests_df = pd.DataFrame([
        pr(1, "old/repo"), pr(2, "old/repo-extra"),
    ])
    page = pd.DataFrame([pr(3, "new/renamed")])
    with (
        mock.patch.object(api, "iter_author_pull_requests", return_value=iter([page])),
        mock.patch.object(api, "fetch_single_repository", return_value=pd.DataFrame([
            {"id": 42, "full_name": "new/renamed"},
        ])) as fetch,
        mock.patch.object(api, "enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        prs = plugin._pull_requests_to_df({"alice"})
        repos = plugin._repositories_to_df()

    fetch.assert_called_once()
    assert fetch.call_args.kwargs["repository"] == ("new/renamed" if cached_name == "old/repo" else "old/repo")
    assert sorted(repos["full_name"]) == ["new/renamed", "old/repo-extra"]
    assert prs.to_dict("records") == [
        pr(1, "new/renamed"), pr(2, "old/repo-extra"), pr(3, "new/renamed"),
    ]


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
        mock.patch("github_contributions.api.verify_pull_request_metadata", side_effect=_mock_verified),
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


def test_group_authors_into_batches_respects_unfetched_span_size_and_query_length():
    updates = {
        "old1": "2024-01-01T00:00:00Z",
        "old2": "2024-01-05T00:00:00Z",
        "old3": "2024-01-20T00:00:00Z",
        "recent1": "2026-09-15T07:23:16Z",
        "recent2": "2026-09-15T20:59:31Z",
        "recent3": "2026-09-17T13:56:43Z",
        "recent4": "2026-09-20T07:31:51Z",
    }
    ordered = api.sort_authors({"new_user", *updates.keys()}, updates)

    batches = api.group_authors_into_batches(
        ordered,
        updates,
        max_batch_size=3,
        max_watermark_span_days=7,
        max_query_length=240,
    )

    assert batches == [
        (["new_user"], None),
        (["old1", "old2"], "2024-01-01T00:00:00Z"),
        (["old3"], "2024-01-20T00:00:00Z"),
        (["recent1", "recent2", "recent3"], "2026-09-15T07:23:16Z"),
        (["recent4"], "2026-09-20T07:31:51Z"),
    ]

    # Query length cap splits batches even when size and span allow more
    # 2 authors -> 76 chars (<= 80); 3 authors -> 91 chars (> 80)
    short_batches = api.group_authors_into_batches(
        ["recent1", "recent2", "recent3"],
        updates,
        max_batch_size=10,
        max_watermark_span_days=7,
        max_query_length=80,
    )
    assert len(short_batches) == 2
    assert short_batches[0] == (["recent1", "recent2"], "2026-09-15T07:23:16Z")
    assert short_batches[1] == (["recent3"], "2026-09-17T13:56:43Z")


def test_iter_authors_pull_requests_skips_unchanged_known_prs_and_keeps_updated():
    requested_urls: list[str] = []

    def fake_get(url, **kwargs):
        requested_urls.append(url)
        return _make_response(
            json_data={
                "total_count": 3,
                "items": [
                    {
                        "id": 1,
                        "updated_at": "2026-09-15T07:23:16Z",
                        "user": {"login": "alice"},
                    },
                    {
                        "id": 2,
                        "updated_at": "2026-09-16T10:00:00Z",
                        "user": {"login": "bob"},
                    },
                    {
                        "id": 3,
                        "updated_at": "2026-09-17T12:00:00Z",
                        "user": {"login": "alice"},
                    },
                ],
            }
        )

    known_pr_updates = {
        1: "2026-09-15T07:23:16Z",  # unchanged -> skipped
        2: "2026-09-15T20:59:31Z",  # updated -> kept
    }

    with mock.patch("github_contributions.api.requests.get", side_effect=fake_get):
        pages = list(
            api.iter_authors_pull_requests(
                authors=["alice", "bob"],
                headers={},
                last_update="2026-09-15T07:23:16Z",
                known_pr_updates=known_pr_updates,
            )
        )

    assert len(requested_urls) == 1
    assert "q=is:public+is:pr+author:alice+author:bob+updated:>=2026-09-15T07:23:16Z" in requested_urls[0]
    assert len(pages) == 1
    assert list(pages[0]["id"]) == [2, 3]


def test_iter_authors_pull_requests_attributes_copilot_prs_in_batch():
    requested_urls: list[str] = []

    def fake_get(url, **kwargs):
        requested_urls.append(url)
        if "author:alice+author:bob" in url:
            return _make_response(
                json_data={
                    "total_count": 2,
                    "items": [
                        {
                            "id": 200,
                            "updated_at": "2026-09-16T01:00:00Z",
                            "user": {"login": "Copilot", "type": "Bot"},
                            "assignees": [{"login": "alice"}],
                        },
                        {
                            "id": 201,
                            "updated_at": "2026-09-16T02:00:00Z",
                            "user": {"login": "Copilot", "type": "Bot"},
                            "assignees": [],
                        },
                    ],
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with mock.patch("github_contributions.api.requests.get", side_effect=fake_get):
        pages = list(
            api.iter_authors_pull_requests(
                authors=["alice", "bob"],
                headers={},
                last_update="2026-09-15T00:00:00Z",
            )
        )

    df = pd.concat(pages, ignore_index=True)
    assert df.loc[df["id"] == 200, "user.login"].iloc[0] == "alice"
    assert df.loc[df["id"] == 201, "user.login"].iloc[0] == "Copilot"
    assert len(requested_urls) == 1
    assert list(df["agent_tools"]) == ["Copilot", "Copilot"]
    assert list(df["agent_signals"]) == ["copilot_author", "copilot_author"]


def test_iter_authors_pull_requests_falls_back_to_single_author_on_batch_422():
    def fake_get(url, **kwargs):
        if "author:bad1+author:good1" in url:
            return _make_response(status_code=422, json_data={"message": "Validation Failed"})
        if "author:bad1" in url:
            return _make_response(status_code=422, json_data={"message": "Validation Failed"})
        if "author:good1" in url:
            return _make_response(
                json_data={
                    "total_count": 1,
                    "items": [
                        {
                            "id": 300,
                            "updated_at": "2026-09-16T00:00:00Z",
                            "user": {"login": "good1"},
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with mock.patch("github_contributions.api.requests.get", side_effect=fake_get):
        pages = list(
            api.iter_authors_pull_requests(
                authors=["bad1", "good1"],
                headers={},
                last_update="2026-09-15T00:00:00Z",
            )
        )

    assert len(pages) == 1
    assert list(pages[0]["id"]) == [300]


def test_plugin_batches_nearby_watermark_authors_and_skips_known_prs():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({"fetch_timeout_seconds": 300})
    plugin._duckdb_src_pull_requests_df = pd.DataFrame(
        [
            {
                **{col: "" for col in DEFAULT_PR_COLUMNS},
                "id": 1,
                "html_url": "https://github.com/org/repo-a/pull/1",
                "user_login": "alice",
                "updated_at": "2026-09-15T07:23:16Z",
            },
            {
                **{col: "" for col in DEFAULT_PR_COLUMNS},
                "id": 2,
                "html_url": "https://github.com/org/repo-b/pull/2",
                "user_login": "bob",
                "updated_at": "2026-09-15T20:59:31Z",
            },
        ]
    )
    plugin._duckdb_src_repositories_df = pd.DataFrame(
        [
            {**{col: "" for col in DEFAULT_REPO_COLUMNS}, "full_name": "org/repo-a"},
            {**{col: "" for col in DEFAULT_REPO_COLUMNS}, "full_name": "org/repo-b"},
        ]
    )
    plugin._duckdb_known_author_updates = {
        "alice": "2026-09-15T07:23:16Z",
        "bob": "2026-09-15T20:59:31Z",
    }

    requested_urls: list[str] = []

    def fake_get(url, **kwargs):
        requested_urls.append(url)
        return _make_response(
            json_data={
                "total_count": 3,
                "items": [
                    {
                        "id": 1,
                        "html_url": "https://github.com/org/repo-a/pull/1",
                        "user": {"login": "alice"},
                        "updated_at": "2026-09-15T07:23:16Z",
                    },
                    {
                        "id": 2,
                        "html_url": "https://github.com/org/repo-b/pull/2",
                        "user": {"login": "bob"},
                        "updated_at": "2026-09-15T20:59:31Z",
                    },
                    {
                        "id": 3,
                        "html_url": "https://github.com/org/repo-c/pull/3",
                        "user": {"login": "bob"},
                        "updated_at": "2026-09-18T10:00:00Z",
                    },
                ],
            }
        )

    def fake_fetch_repo(repository, headers, deadline=None, max_wait_seconds=None):
        return pd.DataFrame([{"id": 999, "full_name": repository}])

    with (
        mock.patch("github_contributions.api.requests.get", side_effect=fake_get),
        mock.patch("github_contributions.api.fetch_single_repository", side_effect=fake_fetch_repo) as mock_repo,
        mock.patch("github_contributions.api.verify_pull_request_metadata", side_effect=_mock_verified),
    ):
        prs_df = plugin._pull_requests_to_df({"alice", "bob"})

    # Single batched search call for both authors
    assert len(requested_urls) == 1
    assert "author:alice+author:bob+updated:>=2026-09-15T07:23:16Z" in requested_urls[0]
    # Only the genuinely new repo was fetched
    mock_repo.assert_called_once_with(
        repository="org/repo-c",
        headers=plugin.headers,
        deadline=plugin._deadline,
        max_wait_seconds=plugin._max_wait_seconds,
    )
    assert list(prs_df["id"]) == [1, 2, 3]


def test_plugin_verifies_search_results_and_restored_rows(caplog):
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({"fetch_timeout_seconds": 300})
    plugin._duckdb_src_pull_requests_df = pd.DataFrame(
        [
            {
                **{col: "" for col in DEFAULT_PR_COLUMNS},
                "id": 1,
                "html_url": "https://github.com/org/old/pull/1",
                "user_login": "ALICE",
                "node_id": "PR_1",
                "updated_at": "2026-01-01T00:00:00Z",
            },
            {
                **{col: "" for col in DEFAULT_PR_COLUMNS},
                "id": 2,
                "html_url": "https://github.com/org/old/pull/2",
                "user_login": "untracked",
                "node_id": "PR_2",
                "updated_at": "2026-01-01T00:00:00Z",
            },
        ]
    )
    plugin._duckdb_src_repositories_df = pd.DataFrame(
        [{**{col: "" for col in DEFAULT_REPO_COLUMNS}, "full_name": "org/old"}]
    )
    page = pd.DataFrame(
        [
            {"id": 3, "node_id": "PR_3", "html_url": "https://github.com/org/new/pull/3", "user.login": "Alice"},
            {
                "id": 4,
                "node_id": "PR_4",
                "html_url": "https://github.com/org/new/pull/4",
                "user.login": "untracked",
            },
            {
                "id": 5,
                "node_id": "PR_5",
                "html_url": "https://github.com/org/other/pull/5",
                "user.login": "alice",
            },
        ]
    )
    def fake_graphql(query, variables, headers, **kwargs):
        nodes = []
        for node_id in variables["ids"]:
            login = "outsider" if node_id == "PR_5" else "alice"
            nodes.append({
                "id": node_id,
                "createdAt": "2024-01-01T00:00:00Z",
                "author": {"login": login, "id": "U_alice", "databaseId": 123},
            })
        return {"data": {"nodes": nodes}}

    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", side_effect=fake_graphql),
        mock.patch(
            "github_contributions.api.fetch_single_repository",
            return_value=pd.DataFrame([{"id": 999, "full_name": "org/new"}]),
        ) as fetch_repo,
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        prs = plugin._pull_requests_to_df({"alice"})

    assert list(prs["id"]) == [1, 2, 3, 4]
    assert list(prs["user_login"]) == ["alice", "alice", "alice", "alice"]
    assert set(prs["created_at"]) == {"2024-01-01T00:00:00Z"}
    assert set(prs["pr_metadata_verified"]) == {"true"}
    fetch_repo.assert_called_once()
    assert fetch_repo.call_args.kwargs["repository"] == "org/new"
    assert "Excluding 1 PR(s)" in caplog.text


def test_plugin_keeps_tracked_author_returned_by_another_author_search():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    page = pd.DataFrame([{
        "id": 1,
        "node_id": "PR_1",
        "html_url": "https://github.com/org/repo/pull/1",
        "user.login": "BOB",
    }])

    def fake_iter(author, **kwargs):
        if author == "alice":
            yield page

    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", side_effect=fake_iter),
        mock.patch("github_contributions.api.verify_pull_request_metadata", side_effect=_mock_verified),
        mock.patch(
            "github_contributions.api.fetch_single_repository",
            return_value=pd.DataFrame([{"id": 1, "full_name": "org/repo"}]),
        ),
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        prs = plugin._pull_requests_to_df({"alice", "bob"})

    assert list(prs["user_login"]) == ["BOB"]


@pytest.mark.parametrize("bot_login", ["Copilot", "copilot-swe-agent", "copilot-swe-agent[bot]"])
def test_verify_metadata_preserves_attributed_copilot_and_skips_verified(bot_login):
    df = pd.DataFrame([
        {
            "node_id": "PR_bot",
            "user_login": "alice",
            "created_at": "old",
            "pr_author_login": "Copilot",
            "agent_signals": "copilot_author",
            "pr_metadata_verified": "",
        },
        {
            "node_id": "PR_verified",
            "user_login": "alice",
            "created_at": "2024-01-01T00:00:00Z",
            "pr_author_login": "alice",
            "agent_signals": "",
            "pr_metadata_verified": "true",
        },
    ])
    payload = {"data": {"nodes": [{
        "id": "PR_bot",
        "createdAt": "2025-01-01T00:00:00Z",
        "author": {"login": bot_login},
    }]}}
    with mock.patch("github_contributions.api.graphql_request", return_value=payload) as query:
        result = api.verify_pull_request_metadata(df, {"alice"}, {})
    assert query.call_args.kwargs["variables"]["ids"] == ["PR_bot"]
    assert list(result["user_login"]) == ["alice", "alice"]
    assert result.iloc[0]["created_at"] == "2025-01-01T00:00:00Z"
    assert result.iloc[0]["pr_author_login"] == bot_login


@pytest.mark.parametrize(("authors", "assignees"), [
    (["alice"], []),
    (["alice", "bob"], [{"login": "alice"}, {"login": "Copilot"}]),
])
def test_copilot_search_attribution_survives_graphql_verification(authors, assignees):
    response = _make_response(json_data={
        "total_count": 1,
        "items": [{
            "id": 100, "node_id": "PR_bot", "updated_at": "2026-02-25T09:34:14Z",
            "user": {"login": "Copilot", "type": "Bot"},
            "assignees": assignees,
        }],
    })
    payload = {"data": {"nodes": [{
        "id": "PR_bot", "createdAt": "2026-02-25T09:00:00Z",
        "author": {"login": "copilot-swe-agent"},
    }]}}
    with mock.patch("github_contributions.api.requests.get", return_value=response) as get:
        page = next(api.iter_authors_pull_requests(authors, {}))
    get.assert_called_once()
    page = api._prep_and_concat_dfs(pd.DataFrame(columns=DEFAULT_PR_COLUMNS), page)
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        result = api.verify_pull_request_metadata(page, set(authors), {})
    assert result.iloc[0]["user_login"] == "alice"
    assert result.iloc[0]["pr_author_login"] == "copilot-swe-agent"
    assert result.iloc[0]["pr_metadata_verified"] == "true"


def test_ambiguous_copilot_search_is_retained_without_guessing_initiator(caplog):
    response = _make_response(json_data={
        "total_count": 1,
        "items": [{
            "id": 100, "node_id": "PR_bot", "updated_at": "2026-02-25T09:34:14Z",
            "user": {"login": "Copilot", "type": "Bot"}, "assignees": [],
        }],
    })
    payload = {"data": {"nodes": [{
        "id": "PR_bot", "createdAt": "2026-02-25T09:00:00Z",
        "author": {"login": "copilot-swe-agent"},
    }]}}
    with mock.patch("github_contributions.api.requests.get", return_value=response) as get:
        page = next(api.iter_authors_pull_requests(["alice", "bob"], {}))
    get.assert_called_once()
    page = api._prep_and_concat_dfs(pd.DataFrame(columns=DEFAULT_PR_COLUMNS), page)
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        result = api.verify_pull_request_metadata(page, {"alice", "bob"}, {})
    assert result.iloc[0]["user_login"] == "Copilot"
    assert result.iloc[0]["search_author_login"] == "Copilot"
    assert result.iloc[0]["pr_author_login"] == "copilot-swe-agent"
    assert result.iloc[0]["pr_metadata_verified"] == "search"
    assert "Cannot identify the initiator" in caplog.text


@pytest.mark.parametrize("bot_login", ["Copilot", "copilot-swe-agent", "copilot-swe-agent[bot]"])
def test_detect_agent_attribution_recognizes_copilot_author(bot_login):
    tools, signals = api.detect_agent_attribution({"author": {"login": bot_login}})
    assert tools == ["Copilot"]
    assert signals == ["copilot_author"]


@pytest.mark.parametrize("payload", [
    {"errors": [{"message": "failed"}], "data": {"nodes": [None]}},
    {"data": {"nodes": [None]}},
    {"data": {"nodes": []}},
])
def test_verify_metadata_fails_without_losing_unverified_records(payload):
    df = pd.DataFrame([{
        "node_id": "PR_1",
        "user_login": "alice",
        "pr_author_login": "",
        "agent_signals": "",
        "created_at": "old",
    }])
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        with pytest.raises(RuntimeError, match="metadata"):
            api.verify_pull_request_metadata(df, {"alice"}, {})
    assert df.iloc[0]["created_at"] == "old"
    assert "pr_metadata_verified" not in df.columns


def test_plugin_preserves_verified_data_when_metadata_budget_is_exhausted():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_pull_requests_df = pd.DataFrame([{
        **{col: "" for col in DEFAULT_PR_COLUMNS},
        "id": 1,
        "node_id": "PR_old",
        "user_login": "alice",
        "updated_at": "2025-01-01T00:00:00Z",
        "html_url": "https://github.com/org/repo/pull/1",
        "pr_metadata_verified": "true",
    }])
    page = pd.DataFrame([{
        "id": 2,
        "node_id": "PR_new",
        "user.login": "alice",
        "html_url": "https://github.com/org/other/pull/2",
    }])
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", side_effect=api.RateLimitBudgetExceeded("budget")),
        mock.patch("github_contributions.api.fetch_single_repository") as fetch_repo,
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        result = plugin._pull_requests_to_df({"alice"})
    assert list(result["id"]) == [1]
    assert plugin._stopped_early
    fetch_repo.assert_not_called()


def _ip_restricted_payload(nodes, position):
    return {
        "data": {"nodes": nodes},
        "errors": [{
            "type": "FORBIDDEN",
            "path": ["nodes", position],
            "extensions": {"ip_allow_list_failure": True},
            "message": "IP allow list restriction",
        }],
    }


def _not_found_payload(nodes, position):
    return {
        "data": {"nodes": nodes},
        "errors": [{
            "type": "NOT_FOUND",
            "path": ["nodes", position],
            "message": "Could not resolve the node",
        }],
    }


def _rest_pr(node_id):
    return {
        "node_id": node_id,
        "created_at": "2024-02-02T00:00:00Z",
        "user": {
            "login": "alice",
            "id": 123,
            "node_id": "U_alice",
            "avatar_url": "https://avatars.githubusercontent.com/u/123",
            "html_url": "https://github.com/alice",
            "site_admin": False,
        },
        "head": {"ref": "copilot/fix"},
        "body": "",
    }


def test_missing_node_is_excluded_and_retried_without_losing_other_results(caplog):
    df = pd.DataFrame([
        {
            "node_id": "PR_good", "user_login": "alice", "agent_signals": "",
            "created_at": "", "pr_author_login": "", "pr_metadata_verified": "",
        },
        {
            "node_id": "PR_missing", "user_login": "alice", "agent_signals": "",
            "created_at": "2023-01-01", "pr_author_login": "",
            "search_author_login": "alice", "pr_metadata_verified": "search",
            "html_url": "https://github.com/org/repo/pull/1",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/1",
        },
    ])
    payload = _not_found_payload([
        {"id": "PR_good", "createdAt": "2024-01-01T00:00:00Z", "author": {"login": "alice"}},
        None,
    ], 1)
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(status_code=404)) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, {})
    assert list(result["pr_metadata_verified"]) == ["true", "unavailable"]
    assert len(result) == 2
    assert "https://github.com/org/repo/pull/1" in caplog.text
    assert "PR_missing" in caplog.text
    assert "alice" in caplog.text
    get.assert_called_once()

    retry = {"data": {"nodes": [{
        "id": "PR_missing", "createdAt": "2024-02-02T00:00:00Z",
        "author": {"login": "alice"},
    }]}}
    with mock.patch("github_contributions.api.graphql_request", return_value=retry):
        recovered = api.verify_pull_request_metadata(result, {"alice"}, {})
    assert list(recovered["pr_metadata_verified"]) == ["true", "true"]
    assert recovered.iloc[1]["created_at"] == "2024-02-02T00:00:00Z"


def test_missing_node_uses_rest_when_pr_is_still_available():
    df = pd.DataFrame([{
        "node_id": "PR_missing", "user_login": "alice", "agent_signals": "",
        "created_at": "", "pr_author_login": "",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/1",
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_not_found_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            json_data=_rest_pr("PR_missing")
        )),
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, {})
    assert result.iloc[0]["pr_metadata_verified"] == "true"
    assert result.iloc[0]["created_at"] == "2024-02-02T00:00:00Z"


def test_unexpected_graphql_error_identifies_the_affected_pr():
    df = pd.DataFrame([{
        "node_id": "PR_1", "user_login": "alice", "agent_signals": "",
        "html_url": "https://github.com/org/repo/pull/1",
    }])
    payload = {"data": {"nodes": [None]}, "errors": [{
        "type": "FORBIDDEN", "path": ["nodes", 0], "message": "Other restriction",
    }]}
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        with pytest.raises(RuntimeError, match=r"org/repo/pull/1.*PR_1.*alice"):
            api.verify_pull_request_metadata(df, {"alice"}, {})


def test_verify_metadata_uses_rest_for_only_ip_restricted_nodes(caplog):
    df = pd.DataFrame([
        {
            "node_id": "PR_good",
            "user_login": "alice",
            "agent_signals": "",
            "pr_author_login": "",
            "created_at": "",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/1",
        },
        {
            "node_id": "PR_blocked",
            "user_login": "issue-reporter",
            "agent_signals": "",
            "pr_author_login": "",
            "created_at": "",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
        },
    ])
    payload = _ip_restricted_payload([
        {"id": "PR_good", "createdAt": "2024-01-01T00:00:00Z", "author": {"login": "alice"}},
        None,
    ], 1)
    headers = {"Authorization": "Bearer example"}
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            json_data=_rest_pr("PR_blocked")
        )) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, headers)
    get.assert_called_once_with(
        "https://api.github.com/repos/org/repo/pulls/2", headers=headers
    )
    assert list(result["user_login"]) == ["alice", "alice"]
    assert list(result["created_at"]) == ["2024-01-01T00:00:00Z", "2024-02-02T00:00:00Z"]
    assert list(result["pr_metadata_verified"]) == ["true", "true"]
    assert "trying authenticated REST" in caplog.text


def test_ip_restriction_rest_denial_is_deferred_without_bypass(caplog):
    df = pd.DataFrame([{
        "node_id": "PR_blocked",
        "user_login": "alice",
        "agent_signals": "",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
    }])
    payload = _ip_restricted_payload([None], 0)
    headers = {"Authorization": "Bearer example"}
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, headers)
    get.assert_called_once_with(
        "https://api.github.com/repos/org/repo/pulls/2", headers=headers
    )
    assert result.iloc[0]["pr_metadata_verified"] == "search"
    assert "deferring it for retry" in caplog.text


def test_ip_restricted_metadata_keeps_other_results_and_retries():
    df = pd.DataFrame([
        {
            "node_id": "PR_good",
            "user_login": "alice",
            "agent_signals": "",
            "pr_author_login": "",
            "created_at": "",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/1",
        },
        {
            "node_id": "PR_blocked",
            "user_login": "issue-reporter",
            "agent_signals": "",
            "pr_author_login": "",
            "created_at": "",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
        },
    ])
    payload = _ip_restricted_payload([
        {"id": "PR_good", "createdAt": "2024-01-01T00:00:00Z", "author": {"login": "alice"}},
        None,
    ], 1)
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
    ):
        deferred = api.verify_pull_request_metadata(df, {"alice"}, {})
    assert list(deferred["pr_metadata_verified"]) == ["true", "search"]
    assert list(deferred["user_login"]) == ["alice", "issue-reporter"]

    retry_payload = {"data": {"nodes": [{
        "id": "PR_blocked",
        "createdAt": "2024-02-02T00:00:00Z",
        "author": {"login": "alice", "id": "U_alice", "databaseId": 123},
    }]}}
    with mock.patch("github_contributions.api.graphql_request", return_value=retry_payload) as query:
        retried = api.verify_pull_request_metadata(deferred, {"alice"}, {})
    assert query.call_args.kwargs["variables"]["ids"] == ["PR_blocked"]
    assert list(retried["user_login"]) == ["alice", "alice"]
    assert list(retried["pr_metadata_verified"]) == ["true", "true"]


def test_search_attribution_uses_returned_author_instead_of_stale_attribution():
    df = pd.DataFrame([{
        "id": 42, "node_id": "PR_blocked", "user_login": "alice",
        "agent_signals": "", "created_at": "2023-01-01T00:00:00Z",
        "pr_metadata_verified": "search", "search_author_login": "Bob",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/42",
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice", "bob"}, {})
    get.assert_called_once()
    assert result.iloc[0]["user_login"] == "alice"
    assert result.iloc[0]["search_author_login"] == "alice"
    assert result.iloc[0]["created_at"] == "2023-01-01T00:00:00Z"
    assert result.iloc[0]["pr_metadata_verified"] == "search"

    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )) as get,
    ):
        retried = api.verify_pull_request_metadata(result, {"alice", "bob"}, {})
    get.assert_called_once()
    assert retried.iloc[0]["search_author_login"] == "alice"


def test_search_only_pr_accepts_untracked_returned_author():
    df = pd.DataFrame([{
        "id": 42, "node_id": "PR_blocked", "user_login": "outsider",
        "agent_signals": "", "pull_request_url": "https://api.github.com/repos/org/repo/pulls/42",
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403
        )) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, {})
    get.assert_called_once()
    assert result.iloc[0]["pr_metadata_verified"] == "search"
    assert result.iloc[0]["search_author_login"] == "outsider"


@pytest.mark.parametrize("stored_login", ["alice", "Copilot"])
def test_search_only_copilot_pr_uses_returned_bot_author(stored_login):
    df = pd.DataFrame([{
        "node_id": "PR_blocked", "user_login": stored_login,
        "pr_author_login": "Copilot", "agent_signals": "copilot_author",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/42",
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(status_code=403)) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice", "bob"}, {})
    get.assert_called_once()
    assert result.iloc[0]["pr_metadata_verified"] == "search"
    assert result.iloc[0]["search_author_login"] == "Copilot"


def test_search_only_pr_without_returned_author_remains_deferred(caplog):
    df = pd.DataFrame([{
        "node_id": "PR_blocked", "user_login": None, "agent_signals": "",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/42",
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(status_code=403)) as get,
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, {})
    get.assert_called_once()
    assert result.iloc[0]["pr_metadata_verified"] == ""
    assert "has no returned author" in caplog.text


def test_unavailable_pr_is_not_accepted_when_organization_is_blocked():
    df = pd.DataFrame([{
        "node_id": "PR_missing", "user_login": "alice", "agent_signals": "",
        "pr_metadata_verified": "unavailable",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/42",
    }])
    with mock.patch("github_contributions.api.graphql_request") as query:
        result = api.verify_pull_request_metadata(
            df, {"alice"}, {}, blocked_organizations={"org"}
        )
    query.assert_not_called()
    assert result.iloc[0]["pr_metadata_verified"] == "unavailable"


def test_staging_includes_search_only_pr_with_returned_author():
    duckdb = pytest.importorskip("duckdb")
    if not hasattr(duckdb, "connect"):
        pytest.skip("duckdb is not installed")
    jinja2 = pytest.importorskip("jinja2")
    base = {column: "" for column in DEFAULT_PR_COLUMNS}
    df = pd.DataFrame([
        {
            **base, "id": 1, "number": 1, "user_login": "issue-reporter",
            "user_id": 321, "user_node_id": "issue-user", "created_at": "2023-01-01",
            "pr_metadata_verified": "search", "search_author_login": "issue-reporter",
        },
        {
            **base, "id": 2, "number": 2, "user_login": "Bob", "user_id": 456,
            "pr_metadata_verified": "true",
        },
        {**base, "id": 3, "number": 3, "user_login": "unverified"},
        {
            **base, "id": 4, "number": 4, "user_login": "alice",
            "pr_metadata_verified": "unavailable",
        },
        {
            **base, "id": 5, "number": 5, "user_login": "alice", "user_id": 789,
            "agent_signals": "copilot_author", "pr_metadata_verified": "search",
            "search_author_login": "Copilot",
        },
    ])
    connection = duckdb.connect()
    connection.register("fixture", df)
    root = Path(__file__).resolve().parents[2]
    template = (root / "models" / "staging" / "stg_pull_requests.sql").read_text()
    macro = (root / "macros" / "nullable_cast.sql").read_text()
    environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
    sql = environment.from_string(template).render(
        ref=lambda _: "fixture",
        nullable_cast=environment.from_string(macro).module.nullable_cast,
    )
    rows = connection.execute(sql).fetchdf().sort_values("id")
    assert list(rows["id"]) == [1, 2, 5]
    search_row, verified_row, copilot_row = rows.iloc[0], rows.iloc[1], rows.iloc[2]
    assert search_row["user_login"] == "issue-reporter"
    assert search_row["user_id"] == 321
    assert search_row["user_node_id"] == "issue-user"
    assert search_row["created_at"] == "2023-01-01"
    assert search_row["pr_metadata_verified"] == "search"
    assert verified_row["user_login"] == "Bob"
    assert verified_row["user_id"] == 456
    assert copilot_row["user_login"] == "Copilot"
    assert pd.isna(copilot_row["user_id"])


def test_ip_restricted_organization_is_skipped_within_and_across_batches():
    df = pd.DataFrame([
        {
            "node_id": node, "user_login": "alice", "agent_signals": "",
            "pr_author_login": "", "created_at": "", "pull_request_url": url,
        }
        for node, url in [
            ("PR_blocked1", "https://api.github.com/repos/Databricks/repo/pulls/1"),
            ("PR_blocked2", "https://api.github.com/repos/databricks/other/pulls/2"),
            ("PR_blocked3", "https://api.github.com/repos/DATABRICKS/third/pulls/3"),
            ("PR_good", "https://api.github.com/repos/other/repo/pulls/4"),
        ]
    ])
    first = _ip_restricted_payload([None, None], 0)
    first["errors"].append({
        **first["errors"][0],
        "path": ["nodes", 1],
    })
    second = {"data": {"nodes": [{
        "id": "PR_good", "createdAt": "2024-01-01T00:00:00Z",
        "author": {"login": "alice"},
    }]}}
    blocked = set()
    with (
        mock.patch("github_contributions.api.graphql_request", side_effect=[first, second]) as query,
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )) as get,
    ):
        result = api.verify_pull_request_metadata(
            df, {"alice"}, {}, batch_size=2, blocked_organizations=blocked,
        )
    assert [call.kwargs["variables"]["ids"] for call in query.call_args_list] == [
        ["PR_blocked1", "PR_blocked2"], ["PR_good"]
    ]
    get.assert_called_once()
    assert blocked == {"databricks"}
    assert list(result["pr_metadata_verified"]) == ["search", "search", "search", "true"]


def test_rest_success_does_not_cache_ip_restriction():
    df = pd.DataFrame([{
        "node_id": "PR_blocked", "user_login": "alice", "agent_signals": "",
        "pr_author_login": "", "created_at": "",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
    }])
    blocked = set()
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            json_data=_rest_pr("PR_blocked")
        )),
    ):
        result = api.verify_pull_request_metadata(df, {"alice"}, {}, blocked_organizations=blocked)
    assert blocked == set()
    assert result.iloc[0]["pr_metadata_verified"] == "true"


def test_plugin_shares_restriction_across_pages_and_enrichment_but_not_runs():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_repositories_df = pd.DataFrame([{"id": 1, "full_name": "org/old"}])
    plugin._duckdb_src_pull_requests_df = pd.DataFrame([{
        **{col: "" for col in DEFAULT_PR_COLUMNS},
        "id": 3, "node_id": "PR_previously_verified", "user_login": "alice",
        "html_url": "https://github.com/org/old/pull/3",
        "pull_request_url": "https://api.github.com/repos/org/old/pulls/3",
        "updated_at": "2026-01-01T00:00:00Z", "pr_metadata_verified": "true",
    }])
    pages = [pd.DataFrame([{
        "id": n, "node_id": f"PR_{n}", "user.login": "alice",
        "html_url": f"https://github.com/org/repo/pull/{n}",
        "pull_request.url": f"https://api.github.com/repos/org/repo/pulls/{n}",
        "updated_at": "2026-02-01T00:00:00Z",
    }]) for n in (1, 2)]
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", side_effect=lambda **kwargs: iter(pages)),
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)) as query,
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )) as get,
    ):
        first = plugin._pull_requests_to_df({"alice"})
        second = plugin._pull_requests_to_df({"alice"})
    assert [call.kwargs["variables"]["ids"] for call in query.call_args_list] == [
        ["PR_1"], ["PR_1"]
    ]
    assert get.call_count == 2
    for result in (first, second):
        assert list(result["pr_metadata_verified"]) == ["true", "search", "search"]
        assert result.iloc[0]["agent_enriched_updated_at"] == ""


def test_agent_enrichment_skips_organization_after_pr_rest_denial():
    df = pd.DataFrame([
        {
            "node_id": node, "updated_at": updated, "pr_metadata_verified": "true",
            "pull_request_url": url,
        }
        for node, updated, url in [
            ("PR_blocked1", "2026-03-01T00:00:00Z", "https://api.github.com/repos/org/a/pulls/1"),
            ("PR_blocked2", "2026-02-01T00:00:00Z", "https://api.github.com/repos/org/b/pulls/2"),
            ("PR_good", "2026-01-01T00:00:00Z", "https://api.github.com/repos/other/a/pulls/3"),
        ]
    ])
    denied = _make_response(status_code=403, json_data={"message": "IP allow list"})
    denied.url = df.iloc[0]["pull_request_url"]
    blocked = set()
    with (
        mock.patch("github_contributions.api.graphql_request", side_effect=[
            _ip_restricted_payload([None], 0),
            {"data": {"nodes": [{"id": "PR_good", "author": {"login": "alice"}}]}},
        ]) as query,
        mock.patch("github_contributions.api.requests.get", return_value=denied) as get,
    ):
        result = api.enrich_pull_requests_agent_signals(
            df, {}, batch_size=1, blocked_organizations=blocked
        )
    assert [call.kwargs["variables"]["ids"] for call in query.call_args_list] == [
        ["PR_blocked1"], ["PR_good"]
    ]
    get.assert_called_once()
    assert blocked == {"org"}
    assert list(result["agent_enriched_updated_at"]) == ["", "", "2026-01-01T00:00:00Z"]


def test_commit_rest_denial_does_not_block_other_prs_in_organization():
    df = pd.DataFrame([
        {
            "node_id": node, "updated_at": updated, "pr_metadata_verified": "true",
            "pull_request_url": f"https://api.github.com/repos/org/repo/pulls/{number}",
        }
        for node, updated, number in [
            ("PR_1", "2026-02-01T00:00:00Z", 1),
            ("PR_2", "2026-01-01T00:00:00Z", 2),
        ]
    ])
    denied = _make_response(status_code=403, json_data={"message": "Forbidden"})
    denied.url = df.iloc[0]["pull_request_url"] + "/commits?per_page=20"
    blocked = set()
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)) as query,
        mock.patch("github_contributions.api.requests.get", side_effect=[
            _make_response(json_data=_rest_pr("PR_1")), denied,
            _make_response(json_data=_rest_pr("PR_2")), _make_response(json_data=[]),
        ]) as get,
    ):
        result = api.enrich_pull_requests_agent_signals(
            df, {}, batch_size=1, blocked_organizations=blocked
        )
    assert query.call_count == 2
    assert get.call_count == 4
    assert not blocked
    assert list(result["agent_enriched_updated_at"]) == ["", "2026-01-01T00:00:00Z"]


def test_plugin_keeps_deferred_pr_without_fetching_restricted_repository():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    page = pd.DataFrame([
        {
            "id": 1, "node_id": "PR_good", "user.login": "alice",
            "html_url": "https://github.com/org/good/pull/1",
            "pull_request.url": "https://api.github.com/repos/org/good/pulls/1",
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "id": 2, "node_id": "PR_blocked", "user.login": "outsider",
            "html_url": "https://github.com/org/restricted/pull/2",
            "pull_request.url": "https://api.github.com/repos/org/restricted/pulls/2",
            "updated_at": "2026-01-02T00:00:00Z",
        },
    ])
    payload = _ip_restricted_payload([
        {"id": "PR_good", "createdAt": "2024-01-01T00:00:00Z", "author": {"login": "alice"}},
        None,
    ], 1)
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
        mock.patch("github_contributions.api.fetch_single_repository", return_value=pd.DataFrame(
            [{"id": 1, "full_name": "org/good"}]
        )) as fetch,
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        prs = plugin._pull_requests_to_df({"alice"})
        repos = plugin._repositories_to_df()
    assert list(prs["pr_metadata_verified"]) == ["true", "search"]
    assert list(prs["id"]) == [1, 2]
    assert list(repos["full_name"]) == ["org/good"]
    assert fetch.call_args.kwargs["repository"] == "org/good"
    fetch.assert_called_once()


def test_plugin_keeps_page_when_all_prs_are_deferred():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    page = pd.DataFrame([{
        "id": 2, "node_id": "PR_blocked", "user.login": "alice",
        "html_url": "https://github.com/org/restricted/pull/2",
        "pull_request.url": "https://api.github.com/repos/org/restricted/pulls/2",
        "updated_at": "2026-01-02T00:00:00Z",
    }])
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
        mock.patch("github_contributions.api.fetch_single_repository") as fetch,
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        prs = plugin._pull_requests_to_df({"alice"})
        repos = plugin._repositories_to_df()
    assert list(prs["id"]) == [2]
    assert list(prs["pr_metadata_verified"]) == ["search"]
    assert repos.empty
    fetch.assert_not_called()


def test_plugin_watermarks_ignore_deferred_prs():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_repositories_df = pd.DataFrame([{"id": 1, "full_name": "org/good"}])
    plugin._duckdb_src_pull_requests_df = pd.DataFrame([
        {
            **{col: "" for col in DEFAULT_PR_COLUMNS},
            "id": 1, "node_id": "PR_good", "user_login": "alice",
            "html_url": "https://github.com/org/good/pull/1",
            "updated_at": "2025-01-01T00:00:00Z", "pr_metadata_verified": "true",
        },
        {
            **{col: "" for col in DEFAULT_PR_COLUMNS},
            "id": 2, "node_id": "PR_blocked", "user_login": "alice",
            "html_url": "https://github.com/org/restricted/pull/2",
            "pull_request_url": "https://api.github.com/repos/org/restricted/pulls/2",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    ])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
        mock.patch("github_contributions.api.group_authors_into_batches", return_value=[]) as batches,
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        result = plugin._pull_requests_to_df({"alice"})
    assert batches.call_args.args[1] == {"alice": "2025-01-01T00:00:00Z"}
    assert list(result["id"]) == [1, 2]


def test_plugin_preserves_verified_snapshot_when_update_is_restricted():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_pull_requests_df = pd.DataFrame([{
        **{col: "" for col in DEFAULT_PR_COLUMNS},
        "id": 2, "node_id": "PR_blocked", "user_login": "alice",
        "html_url": "https://github.com/org/restricted/pull/2",
        "pull_request_url": "https://api.github.com/repos/org/restricted/pulls/2",
        "updated_at": "2025-01-01T00:00:00Z", "pr_metadata_verified": "true",
        "title": "Previously verified",
    }])
    plugin._duckdb_src_repositories_df = pd.DataFrame([{
        **{col: "" for col in DEFAULT_REPO_COLUMNS},
        "id": 1, "full_name": "org/restricted",
    }])
    page = pd.DataFrame([{
        "id": 2, "node_id": "PR_blocked", "user.login": "issue-reporter",
        "html_url": "https://github.com/org/restricted/pull/2",
        "pull_request.url": "https://api.github.com/repos/org/restricted/pulls/2",
        "updated_at": "2026-01-01T00:00:00Z", "title": "Unverified update",
    }])
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
        mock.patch("github_contributions.api.enrich_pull_requests_agent_signals", side_effect=lambda prs_df, **kwargs: prs_df),
    ):
        result = plugin._pull_requests_to_df({"alice"})
    assert len(result) == 1
    assert result.iloc[0]["user_login"] == "alice"
    assert result.iloc[0]["title"] == "Previously verified"
    assert result.iloc[0]["updated_at"] == "2025-01-01T00:00:00Z"
    assert result.iloc[0]["pr_metadata_verified"] == "retry"

    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)) as query,
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
    ):
        still_deferred = api.verify_pull_request_metadata(result, {"alice"}, {})
    assert query.call_args.kwargs["variables"]["ids"] == ["PR_blocked"]
    assert still_deferred.iloc[0]["pr_metadata_verified"] == "retry"


def test_missing_updated_pr_does_not_restore_stale_verified_snapshot():
    Plugin = _import_plugin_class()
    plugin = Plugin()
    plugin.initialize({})
    plugin._duckdb_src_pull_requests_df = pd.DataFrame([{
        **{col: "" for col in DEFAULT_PR_COLUMNS},
        "id": 1, "node_id": "PR_missing", "user_login": "alice",
        "html_url": "https://github.com/org/repo/pull/1",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/1",
        "updated_at": "2025-01-01T00:00:00Z", "pr_metadata_verified": "true",
    }])
    page = pd.DataFrame([{
        "id": 1, "node_id": "PR_missing", "user.login": "alice",
        "html_url": "https://github.com/org/repo/pull/1",
        "pull_request.url": "https://api.github.com/repos/org/repo/pulls/1",
        "updated_at": "2026-01-01T00:00:00Z",
    }])
    with (
        mock.patch("github_contributions.api.iter_author_pull_requests", return_value=iter([page])),
        mock.patch("github_contributions.api.graphql_request", return_value=_not_found_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(status_code=404)),
        mock.patch("github_contributions.api.fetch_single_repository") as fetch,
    ):
        result = plugin._pull_requests_to_df({"alice"})
    assert len(result) == 1
    assert result.iloc[0]["pr_metadata_verified"] == "unavailable"
    assert result.iloc[0]["updated_at"] == "2026-01-01T00:00:00Z"
    fetch.assert_not_called()


def test_agent_enrichment_excludes_missing_pr_and_continues():
    df = pd.DataFrame([
        {
            "node_id": "PR_good", "user_login": "alice", "pr_metadata_verified": "true",
            "updated_at": "2026-02-01T00:00:00Z",
            "html_url": "https://github.com/org/good/pull/2",
        },
        {
            "node_id": "PR_missing", "user_login": "alice", "pr_metadata_verified": "true",
            "updated_at": "2026-01-01T00:00:00Z",
            "pull_request_url": "https://api.github.com/repos/org/gone/pulls/1",
        },
    ])
    payload = _not_found_payload([
        {"id": "PR_good", "author": {"login": "alice"}}, None,
    ], 1)
    denied = _make_response(status_code=404)
    denied.url = df.iloc[1]["pull_request_url"]
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", return_value=denied),
    ):
        result = api.enrich_pull_requests_agent_signals(df, {})
    assert list(result["pr_metadata_verified"]) == ["true", "unavailable"]
    assert list(result["agent_enriched_updated_at"]) == ["2026-02-01T00:00:00Z", ""]


def test_agent_enrichment_keeps_commit_with_missing_author_account(caplog):
    df = pd.DataFrame([
        {
            "node_id": "PR_missing_user", "user_login": "alice", "pr_metadata_verified": "true",
            "updated_at": "2026-02-01T00:00:00Z",
            "html_url": "https://github.com/org/repo/pull/22",
        },
        {
            "node_id": "PR_good", "user_login": "alice", "pr_metadata_verified": "true",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    ])
    payload = {
        "data": {"nodes": [
            {
                "id": "PR_missing_user", "author": {"login": "alice"},
                "commits": {"nodes": [{"commit": {
                    "message": "Fix\n\nCo-authored-by: Copilot <copilot@example.com>",
                    "authors": {"nodes": [{
                        "name": "Alice", "email": "alice@example.com", "user": None,
                    }]},
                }}]},
            },
            {"id": "PR_good", "author": {"login": "alice"}},
        ]},
        "errors": [{
            "type": "NOT_FOUND",
            "path": ["nodes", 0, "commits", "nodes", 0, "commit", "authors", "nodes", 0, "user"],
            "message": "Not Found",
        }],
    }
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        result = api.enrich_pull_requests_agent_signals(df, {})
    assert list(result["pr_metadata_verified"]) == ["true", "true"]
    assert list(result["agent_enriched_updated_at"]) == ["2026-02-01T00:00:00Z", "2026-01-01T00:00:00Z"]
    assert result.iloc[0]["commit_authors"] == "Alice <alice@example.com>"
    assert result.iloc[0]["agent_tools"] == "Copilot"
    assert "Commit author account unavailable" in caplog.text
    assert "org/repo/pull/22" in caplog.text


@pytest.mark.parametrize(("error_type", "field", "user"), [
    ("FORBIDDEN", "user", None),
    ("NOT_FOUND", "email", None),
    ("NOT_FOUND", "user", {"login": "alice"}),
])
def test_agent_enrichment_does_not_ignore_other_nested_errors(error_type, field, user):
    df = pd.DataFrame([{
        "node_id": "PR_1", "user_login": "alice", "updated_at": "2026-01-01T00:00:00Z",
    }])
    payload = {
        "data": {"nodes": [{
            "id": "PR_1",
            "commits": {"nodes": [{"commit": {"authors": {"nodes": [{"user": user}]}}}]},
        }]},
        "errors": [{
            "type": error_type,
            "path": ["nodes", 0, "commits", "nodes", 0, "commit", "authors", "nodes", 0, field],
            "message": "Unexpected",
        }],
    }
    with mock.patch("github_contributions.api.graphql_request", return_value=payload):
        with pytest.raises(RuntimeError, match="metadata lookup failed"):
            api.enrich_pull_requests_agent_signals(df, {})


@pytest.mark.parametrize("url, response_id", [
    ("https://attacker.example/repos/org/repo/pulls/2", "PR_blocked"),
    ("https://api.github.com/repos/org/repo/pulls/2", "PR_wrong"),
])
def test_ip_restriction_fallback_rejects_invalid_urls_and_identities(url, response_id):
    df = pd.DataFrame([{
        "node_id": "PR_blocked",
        "user_login": "alice",
        "agent_signals": "",
        "pull_request_url": url,
    }])
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=_ip_restricted_payload([None], 0)),
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            json_data=_rest_pr(response_id)
        )) as get,
    ):
        with pytest.raises((ValueError, RuntimeError)):
            api.verify_pull_request_metadata(df, {"alice"}, {})
    assert get.call_count == (0 if response_id == "PR_blocked" else 1)


def test_agent_enrichment_uses_rest_commits_for_ip_restricted_node():
    df = pd.DataFrame([{
        "node_id": "PR_blocked",
        "updated_at": "2026-01-01T00:00:00Z",
        "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
    }])
    payload = _ip_restricted_payload([None], 0)
    commits = [{
        "commit": {
            "message": "Fix issue\n\nCo-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>",
            "author": {"name": "Alice", "email": "alice@example.com"},
        },
        "author": {"login": "alice"},
    }]
    headers = {"Authorization": "Bearer example"}
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload),
        mock.patch("github_contributions.api.requests.get", side_effect=[
            _make_response(json_data=_rest_pr("PR_blocked")),
            _make_response(json_data=commits),
        ]) as get,
    ):
        result = api.enrich_pull_requests_agent_signals(df, headers)
    assert get.call_args_list == [
        mock.call("https://api.github.com/repos/org/repo/pulls/2", headers=headers),
        mock.call("https://api.github.com/repos/org/repo/pulls/2/commits?per_page=20", headers=headers),
    ]
    assert result.iloc[0]["agent_tools"] == "Copilot"
    assert result.iloc[0]["agent_signals"] == "branch_name,co_authored_by"
    assert result.iloc[0]["agent_enriched_updated_at"] == "2026-01-01T00:00:00Z"


def test_agent_enrichment_does_not_mark_missing_node_as_complete(caplog):
    df = pd.DataFrame([{"node_id": "PR_missing", "updated_at": "2026-01-01T00:00:00Z"}])
    with mock.patch("github_contributions.api.graphql_request", return_value={"data": {"nodes": [None]}}):
        result = api.enrich_pull_requests_agent_signals(df, {})
    assert result.iloc[0]["agent_enriched_updated_at"] == ""
    assert "will retry" in caplog.text


def test_agent_enrichment_defers_only_ip_restricted_node():
    df = pd.DataFrame([
        {
            "node_id": "PR_good", "updated_at": "2026-01-01T00:00:00Z",
            "pr_metadata_verified": "true",
        },
        {
            "node_id": "PR_blocked", "updated_at": "2026-01-01T00:00:00Z",
            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/2",
            "pr_metadata_verified": "true",
        },
        {
            "node_id": "PR_unverified", "updated_at": "2026-01-01T00:00:00Z",
            "pr_metadata_verified": "",
        },
    ])
    payload = _ip_restricted_payload([
        {"id": "PR_good", "author": {"login": "alice"}, "headRefName": "main"},
        None,
    ], 1)
    with (
        mock.patch("github_contributions.api.graphql_request", return_value=payload) as query,
        mock.patch("github_contributions.api.requests.get", return_value=_make_response(
            status_code=403, json_data={"message": "IP allow list"}
        )),
    ):
        result = api.enrich_pull_requests_agent_signals(df, {})
    assert query.call_args.kwargs["variables"]["ids"] == ["PR_good", "PR_blocked"]
    assert list(result["agent_enriched_updated_at"]) == ["2026-01-01T00:00:00Z", "", ""]




