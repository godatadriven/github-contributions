import logging
import re
import time
from typing import Any, Iterator, Optional
import pandas as pd
import requests
from requests.models import Response

GITHUB_API_BASE_URL = "https://api.github.com"


class RateLimitBudgetExceeded(Exception):
    """Raised when a rate-limit wait or request would exceed the allowed budget."""


def _is_rate_limit_response(response: Response) -> bool:
    """Return True if the HTTP response indicates a primary or secondary rate limit."""
    if response.status_code == 429:
        return True
    if response.headers.get("X-RateLimit-Remaining") == "0":
        return True
    if response.status_code == 403:
        if response.headers.get("Retry-After") is not None:
            return True
        try:
            message = response.json().get("message", "")
        except ValueError:
            message = ""
        if "rate limit" in message.lower():
            return True
    return False


def wait_for_rate_limit_to_reset(
    response: Response,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> None:
    """Wait for the rate limit to reset, or stop if waiting exceeds the budget.

    Parameters
    ----------
    response : Response
        The response
    deadline : Optional[float]
        Monotonic timestamp after which no new requests or waits should occur
    max_wait_seconds : Optional[float]
        Maximum number of seconds allowed for a single rate-limit wait

    Raises
    ------
    RateLimitBudgetExceeded :
        If waiting for the rate limit reset would exceed the configured budget
    requests.HTTPError :
        The requests error if the rate limit is not the issue
    """
    wait_buffer = 5
    logger = logging.getLogger(__name__)

    if not _is_rate_limit_response(response):
        response.raise_for_status()
        return

    retry_after = response.headers.get("Retry-After")
    rate_limit_reset = response.headers.get("X-RateLimit-Reset")

    if retry_after is not None:
        wait_time = max(int(float(retry_after)) + wait_buffer, wait_buffer)
    elif rate_limit_reset is not None:
        wait_time = max(
            int(int(rate_limit_reset) - time.time() + wait_buffer + 1),
            wait_buffer,
        )
    else:
        wait_time = 60 + wait_buffer

    if max_wait_seconds is not None and wait_time > max_wait_seconds:
        raise RateLimitBudgetExceeded(
            f"Rate limit reset wait ({wait_time}s) exceeds max wait ({int(max_wait_seconds)}s)"
        )

    if deadline is not None:
        remaining = deadline - time.monotonic()
        if wait_time >= remaining:
            raise RateLimitBudgetExceeded(
                f"Rate limit reset wait ({wait_time}s) exceeds remaining runtime budget ({max(0, int(remaining))}s)"
            )

    logger.info("Waiting %s seconds for Github API rate limit to reset", wait_time)
    time.sleep(wait_time)


def paginate(
    url: str,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
    **request_arguments: Any,
) -> Response:
    """Paginate a request

    Parameters
    ------------
    url : str
        The url to paginate
    deadline : Optional[float]
        Monotonic timestamp after which no new requests should be started
    max_wait_seconds : Optional[float]
        Maximum number of seconds allowed for a single rate-limit wait
    request_arguments : Any
        The request arguments

    Yields
    ------
    out : Response
        The response
    """
    regex = re.compile('.*<([^>]+)>; rel="next"')
    match_next = True
    logger = logging.getLogger(__name__)

    while match_next:
        if deadline is not None and time.monotonic() >= deadline:
            raise RateLimitBudgetExceeded(
                "Runtime budget exceeded before starting next request"
            )
        logger.debug(f"Doing request towards: {url}")
        response = requests.get(url, **request_arguments)
        while not response.ok:
            wait_for_rate_limit_to_reset(
                response,
                deadline=deadline,
                max_wait_seconds=max_wait_seconds,
            )
            if deadline is not None and time.monotonic() >= deadline:
                raise RateLimitBudgetExceeded(
                    "Runtime budget exceeded before retrying request"
                )
            response = requests.get(url, **request_arguments)

        yield response

        link_header = response.headers.get("Link")
        match_next = link_header and regex.match(link_header)

        if match_next:
            url = match_next.group(1)


def create_headers(
    authorization_token: Optional[str] = None,
) -> dict[str, str]:
    """Create the API headers.

    Parameters
    ----------
    authorization_token : Optional[str] (default : None)
        The API authorization token

    Returns
    -------
    out : dict[str, str]
        The API headers
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    if authorization_token is not None:
        headers["Authorization"] = f"Bearer {authorization_token}"

    return headers


def _prep_and_concat_dfs(
    initial_df: pd.DataFrame, api_df: pd.DataFrame
) -> pd.DataFrame:
    """
    prepares and concat the api dataframe to the initial dataframe

    Parameters
    ----------
    initial_df : pd.DataFrame
    api_df : pd.DataFrame

    Returns
    -------
    out : pd.DataFrame
        concat of both dataframes
    """
    api_df = api_df.rename(
        columns={column: column.replace(".", "_") for column in api_df.columns},
    )
    new_df = pd.concat((initial_df, api_df), axis=0)
    final_df = new_df[initial_df.columns]
    if "id" in final_df.columns:
        final_df = final_df.drop_duplicates(subset=["id"], keep="last")
    final_df = final_df.reset_index(drop=True).fillna("")
    return final_df


def sort_authors(
    authors: set[str], author_updates: dict[str, str]
) -> list[str]:
    """Sort authors so unfetched authors come first, then stalest updates first."""
    return sorted(
        authors,
        key=lambda author: (
            author.lower() in author_updates,
            author_updates.get(author.lower(), ""),
            author.lower(),
        ),
    )


def iter_author_pull_requests(
    author: str,
    headers: dict[str, str],
    last_update: Optional[str] = None,
    per_page: int = 100,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> Iterator[pd.DataFrame]:
    """Yield pages of public pull requests for a single author, oldest to newest.

    Uses ``sort=updated&order=asc`` and advances an ``updated:>={cursor}`` window
    whenever a search query hits GitHub's 1,000-result cap so authors with more
    than 1,000 PRs are fetched completely and partial runs can resume without gaps.
    """
    logger = logging.getLogger(__name__)
    cursor = last_update
    seen_ids: set[Any] = set()

    while True:
        query = f"is:public+is:pr+author:{author}"
        if cursor:
            query += f"+updated:>={cursor}"
        url = (
            f"{GITHUB_API_BASE_URL}/search/issues"
            f"?sort=updated&order=asc&per_page={per_page}&q={query}"
        )

        window_count = 0
        total_count = 0
        last_item_updated_at: Optional[str] = None

        try:
            for response in paginate(
                url,
                headers=headers,
                deadline=deadline,
                max_wait_seconds=max_wait_seconds,
            ):
                payload = response.json()
                total_count = payload.get("total_count", total_count)
                items = payload.get("items") or []
                if not items:
                    break

                window_count += len(items)
                last_item_updated_at = (
                    items[-1].get("updated_at") or last_item_updated_at
                )

                new_items = [
                    item for item in items if item.get("id") not in seen_ids
                ]
                for item in new_items:
                    if "id" in item:
                        seen_ids.add(item["id"])

                if new_items:
                    yield pd.json_normalize(new_items)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 422:
                logger.warning(
                    "Handle '%s' - Skipping unsearchable GitHub handle (HTTP 422).",
                    author,
                )
                return
            raise

        if (
            window_count == 0
            or window_count >= total_count
            or not last_item_updated_at
        ):
            break

        if last_item_updated_at == cursor:
            logger.warning(
                "Handle '%s' - Stopping search window pagination because cursor '%s' did not advance (%d/%d results).",
                author,
                cursor,
                window_count,
                total_count,
            )
            break

        cursor = last_item_updated_at


def fetch_author_pull_requests(
    author: str,
    headers: dict[str, str],
    last_update: Optional[str] = None,
    per_page: int = 100,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> Optional[pd.DataFrame]:
    """Fetch all pages of public pull requests for a single author."""
    page_dfs = list(
        iter_author_pull_requests(
            author=author,
            headers=headers,
            last_update=last_update,
            per_page=per_page,
            deadline=deadline,
            max_wait_seconds=max_wait_seconds,
        )
    )
    if not page_dfs:
        return None
    return pd.concat(page_dfs, axis=0, ignore_index=True)


def fetch_single_repository(
    repository: str,
    headers: dict[str, str],
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> pd.DataFrame:
    """Fetch metadata for a single repository."""
    repo_url = f"{GITHUB_API_BASE_URL}/repos/{repository}"
    repo_dfs: list[pd.DataFrame] = []
    for response in paginate(
        repo_url,
        headers=headers,
        deadline=deadline,
        max_wait_seconds=max_wait_seconds,
    ):
        repo_dfs.append(pd.json_normalize(response.json()))
    return pd.concat(repo_dfs, axis=0, ignore_index=True)


def search_author_public_pull_requests(
    initial_df: pd.DataFrame,
    authors: set[str],
    headers: dict[str, str],
    author_updates: dict[str, str],
    per_page: int = 100,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> pd.DataFrame:
    """Search for the public pull requests of an author.

    Parameters
    ----------
    initial_df:
        Initial dataframe can come from the already existing data in duckdb (incremental load)
        Or a newly initialized dataframe with only the specified columns
    authors : set[str]
        The authors
    headers : dict[str, str]
        The API call headers
    author_updates : dict[str, str]
        Dictionary of GitHub handle : latest update for incremental runs
    per_page : int (default: 100)
        The number of results returned per page
    deadline : Optional[float]
        Monotonic timestamp after which fetching stops and returns data collected so far
    max_wait_seconds : Optional[float]
        Maximum number of seconds allowed for a single rate-limit wait

    Returns
    -------
    out : pd.DataFrame
        The author's public pull requests
    """
    logger = logging.getLogger(__name__)
    ordered_authors = sort_authors(authors, author_updates)
    completed = 0
    for author in ordered_authors:
        last_update = author_updates.get(author.lower())
        try:
            author_df = fetch_author_pull_requests(
                author=author,
                headers=headers,
                last_update=last_update,
                per_page=per_page,
                deadline=deadline,
                max_wait_seconds=max_wait_seconds,
            )
        except RateLimitBudgetExceeded as exc:
            logger.warning(
                "Stopping pull request fetch early (%s). Completed %d/%d authors.",
                exc,
                completed,
                len(ordered_authors),
            )
            break

        counter = 0
        if author_df is not None and not author_df.empty:
            counter = len(author_df)
            initial_df = _prep_and_concat_dfs(initial_df, author_df)
        completed += 1
        logger.info(
            f"Handle '{author}' - Fetched {counter} new pull requests {'since ' + last_update if last_update else ''}"
        )
    return initial_df


def get_repository(
    initial_df: pd.DataFrame,
    repositories: set[str],
    headers: dict[str, str],
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> pd.DataFrame:
    """Get a repository.

    Parameters
    ----------
    initial_df:
        Initial dataframe can come from the already existing data in duckdb (incremental load)
        Or a newly initialized dataframe with only the specified columns
    repositories : set[str]
        The full name of the repositories, like "{owner}/{repo}".
    headers : dict[str, str]
        The API call headers
    deadline : Optional[float]
        Monotonic timestamp after which fetching stops and returns data collected so far
    max_wait_seconds : Optional[float]
        Maximum number of seconds allowed for a single rate-limit wait

    Returns
    -------
    out : pd.DataFrame
        The repository
    """
    logger = logging.getLogger(__name__)
    ordered_repos = sorted(repositories)
    completed = 0
    for repository in ordered_repos:
        try:
            repo_df = fetch_single_repository(
                repository=repository,
                headers=headers,
                deadline=deadline,
                max_wait_seconds=max_wait_seconds,
            )
        except RateLimitBudgetExceeded as exc:
            logger.warning(
                "Stopping repository fetch early (%s). Completed %d/%d repositories.",
                exc,
                completed,
                len(ordered_repos),
            )
            break
        initial_df = _prep_and_concat_dfs(initial_df, repo_df)
        completed += 1
    return initial_df
