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


