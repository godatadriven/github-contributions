import functools
import logging
import os
import sys
import time
from typing import Any

import frozendict
import pandas as pd
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig
from duckdb import DuckDBPyConnection

from . import api as github_api
from .constants import REPOS_TABLE, PRS_TABLE, DEFAULT_PR_COLUMNS, DEFAULT_REPO_COLUMNS


def setup_logger(info: bool = False, debug: bool = False) -> logging.Logger:
    """Setup the logger.

    Default log level is warning.

    Parameters
    ----------
    info : bool (default : False)
        Set the log level to info
    debug : bool (default : False)
        Set the log level to debug
    """
    if debug:
        log_level = logging.DEBUG
    elif info:
        log_level = logging.INFO
    else:
        log_level = logging.WARNING

    if debug:
        date_format = "%Y-%m-%d %H:%M:%S"
        log_format = (
            "%(asctime)s - [%(levelname)s] - %(name)s - "
            "(%(filename)s).%(funcName)s(%(lineno)d) - %(message)s"
        )
    else:
        date_format = "%H:%M:%S"
        log_format = "%(asctime)s  %(message)s"

    package_name = __name__.split(".")[0]
    logger = logging.getLogger(package_name)

    formatter = logging.Formatter(log_format, datefmt=date_format)
    formatter.converter = time.gmtime

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    logger.setLevel(log_level)
    logger.addHandler(handler)
    return logger


def extract_repositories_from_pull_requests(pull_requests: pd.DataFrame) -> list[str]:
    """Extract repositories from pull requests

    Parameters
    ----------
    pull_requests : pd.DataFrame
        The pull requests

    Returns
    -------
    list[str] :
        The repositories
    """
    regex_pattern = "^https:\/\/github\.com\/((.+)\/(.+))\/pull\/\d+$"
    repositories = pull_requests["html_url"].str.extract(regex_pattern)[0].unique()
    return repositories


class Plugin(BasePlugin):
    def initialize(self, plugin_config: dict[str, Any]) -> None:
        """Initialize the plugin

        The configuration is specfied in the profile.

        Parameters
        ----------
        plugin_config : dict[str, Any]
            A dictionary representing the plugin configuration
        """
        log_info = plugin_config.get("info", False)
        log_debug = plugin_config.get("debug", False)
        github_token = plugin_config.get("GITHUB_TOKEN", os.getenv("GITHUB_TOKEN"))
        use_cache = plugin_config.get("cache", False)

        raw_timeout = plugin_config.get(
            "fetch_timeout_seconds", os.getenv("GITHUB_FETCH_TIMEOUT_SECONDS")
        )
        self._deadline = (
            time.monotonic() + float(raw_timeout)
            if raw_timeout not in (None, "") and float(raw_timeout) > 0
            else None
        )
        raw_max_wait = plugin_config.get(
            "max_rate_limit_wait_seconds",
            os.getenv("GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS"),
        )
        self._max_wait_seconds = (
            float(raw_max_wait)
            if raw_max_wait not in (None, "")
            else None
        )
        raw_enrichment_since = plugin_config.get(
            "agent_enrichment_since",
            os.getenv("GITHUB_AGENT_ENRICHMENT_SINCE"),
        )
        self._agent_enrichment_since = (
            str(raw_enrichment_since)
            if raw_enrichment_since not in (None, "")
            else github_api.DEFAULT_AGENT_ENRICHMENT_SINCE
        )

        self.logger = setup_logger(info=log_info, debug=log_debug)
        self.headers = frozendict.frozendict(github_api.create_headers(github_token))
        self.repositories = None
        self._stopped_early = False
        self._repositories_df = None
        self._initital_configure_connection_execution = True
        self._duckdb_src_pull_requests_df = pd.DataFrame(columns=DEFAULT_PR_COLUMNS)
        self._duckdb_src_repositories_df = pd.DataFrame(columns=DEFAULT_REPO_COLUMNS)
        self._duckdb_known_author_updates = dict()

        self.methods = {
            "pull_requests": github_api.search_author_public_pull_requests,
            "repositories": github_api.get_repository,
        }
        if use_cache:
            self.methods = {
                method: functools.cache(method_function)
                for method, method_function in self.methods.items()
            }

    def _filter_out_duckdb_repositories(self, repositories: list[str]) -> set[str]:
        """

        Parameters
        ----------
        repositories : list[str]
            list of repositories that are part of the PRs from different authors

        Returns
        -------
        out - set[str]
            set of repositories that are new, to not do unnecessary API calls for incremental loads

        """
        self.logger.info(
            "Filtering out duckdb repositories from all repos to get the list of new repos"
        )
        new_repos = {
            repo
            for repo in repositories
            if repo not in self._duckdb_src_repositories_df["full_name"].tolist()
        }
        self.logger.info(f"{new_repos=}")
        return new_repos

    def configure_connection(self, conn: DuckDBPyConnection):
        """
        This function is called with the DuckDB connection object for every defined source
        Using this function to be able to query DuckDB for existing records to make incremental loads possible

        Parameters
        ----------
        conn : DuckDBPyConnection

        Returns
        -------

        """
        if not self._initital_configure_connection_execution:
            return  # I want to avoid query-ing DuckDB on every dbt model, only the first execution is fine
        available_tables = conn.cursor().execute("SHOW TABLES").fetchall()
        if all(
            (
                (PRS_TABLE,) in available_tables,
                (REPOS_TABLE,) in available_tables,
            )
        ):
            # This is a hack because there is no concept such as "incremental" sources in dbt-duckdb plugin ecosystem
            # I load the src_pull_requests and src_repositories from the .duckdb file in to a dataframe
            # then fetch all the new records, and concat it to the already existing dataframe and return
            # that as new dataframe
            self.logger.info(
                "found required views in existing .duckdb file, switching to incremental load"
            )
            self._duckdb_src_pull_requests_df = (
                conn.cursor().execute(f"SELECT * FROM {PRS_TABLE}").df()
            )
            for col in DEFAULT_PR_COLUMNS:
                if col not in self._duckdb_src_pull_requests_df.columns:
                    self._duckdb_src_pull_requests_df[col] = ""
            self._duckdb_src_repositories_df = (
                conn.cursor().execute(f"SELECT * FROM {REPOS_TABLE}").df()
            )
            author_updates = (
                self._duckdb_src_pull_requests_df.groupby("user_login")
                .agg(last_update=("updated_at", "max"))
                .reset_index()
            )
            author_updates['user_login'] = author_updates['user_login'].str.lower()
            self._duckdb_known_author_updates = dict(
                zip(author_updates["user_login"], author_updates["last_update"])
            )
            self.logger.info(f"{self._duckdb_known_author_updates=}")
        self._initital_configure_connection_execution = False

    def load(self, source_config: SourceConfig) -> pd.DataFrame:
        """Load the data for a source.

        Parameters
        ----------
        source_config : SourceConfig
            The configuration of the source

        Returns
        -------
        out : pd.DataFrame
            The public pull requests

        """
        resource = source_config.get("resource")

        df = None
        if resource == "pull_requests":
            authors = {author["name"] for author in source_config.get("authors", [])}
            df = self._pull_requests_to_df(authors)
        if resource == "repositories":
            df = self._repositories_to_df()

        if df is None:
            raise ValueError(f"Unrecognized resource: {resource}")
        return df

    def _pull_requests_to_df(self, authors: set[str]):
        """
        Fetches pull requests and their referenced repositories per author so that
        an early stop due to rate limits or timeout keeps PRs and repositories consistent.

        Parameters
        ----------
        authors : set[str]
            set of authors to fetch PRs for

        Returns
        -------
        out - pd.DataFrame
        """
        author_logins = {author.lower() for author in authors}
        blocked_organizations: set[str] = set()
        prs_df = self._duckdb_src_pull_requests_df
        if not prs_df.empty:
            prs_df = github_api.verify_pull_request_metadata(
                prs_df, author_logins, self.headers,
                deadline=self._deadline, max_wait_seconds=self._max_wait_seconds,
                blocked_organizations=blocked_organizations,
                search_authors=sorted(authors),
            )
            verified_prs = prs_df[prs_df["pr_metadata_verified"].isin(["true", "retry"])]
            updates = verified_prs.groupby("user_login")["updated_at"].max()
            self._duckdb_known_author_updates = {
                login.lower(): updated_at for login, updated_at in updates.items()
            }
        repos_df = self._duckdb_src_repositories_df
        known_repos = set(repos_df["full_name"].dropna().tolist())
        known_pr_updates: dict[Any, str] = {}
        if not prs_df.empty and "id" in prs_df.columns and "updated_at" in prs_df.columns:
            known_pr_updates = dict(
                zip(prs_df["id"].tolist(), prs_df["updated_at"].astype(str).tolist())
            )
        ordered_authors = github_api.sort_authors(
            authors, self._duckdb_known_author_updates
        )
        batches = github_api.group_authors_into_batches(
            ordered_authors, self._duckdb_known_author_updates
        )
        completed_authors = 0

        for batch_authors, last_update in batches:
            batch_counter = 0
            batch_label = (
                f"Handle '{batch_authors[0]}'"
                if len(batch_authors) == 1
                else f"Batch {batch_authors}"
            )
            try:
                if len(batch_authors) == 1:
                    page_iter = github_api.iter_author_pull_requests(
                        author=batch_authors[0],
                        headers=self.headers,
                        last_update=last_update,
                        deadline=self._deadline,
                        max_wait_seconds=self._max_wait_seconds,
                    )
                else:
                    page_iter = github_api.iter_authors_pull_requests(
                        authors=batch_authors,
                        headers=self.headers,
                        last_update=last_update,
                        known_pr_updates=known_pr_updates,
                        deadline=self._deadline,
                        max_wait_seconds=self._max_wait_seconds,
                    )

                for page_df in page_iter:
                    if page_df is None or page_df.empty:
                        continue
                    if (
                        known_pr_updates
                        and "id" in page_df.columns
                        and "updated_at" in page_df.columns
                    ):
                        mask = [
                            not (
                                pr_id in known_pr_updates
                                and known_pr_updates[pr_id] == str(updated_at)
                            )
                            for pr_id, updated_at in zip(
                                page_df["id"].tolist(),
                                page_df["updated_at"].tolist(),
                            )
                        ]
                        page_df = page_df.loc[mask]
                        if page_df.empty:
                            continue
                    page_df = github_api._prep_and_concat_dfs(
                        pd.DataFrame(columns=DEFAULT_PR_COLUMNS), page_df
                    )
                    page_df = github_api.verify_pull_request_metadata(
                        page_df, author_logins, self.headers,
                        deadline=self._deadline, max_wait_seconds=self._max_wait_seconds,
                        blocked_organizations=blocked_organizations,
                        search_authors=batch_authors,
                        search_match_is_guaranteed=True,
                    )
                    if page_df.empty:
                        continue
                    deferred_ids = page_df.loc[
                        ~page_df["pr_metadata_verified"].isin(["true", "retry"]), "id"
                    ]
                    previous = prs_df.loc[
                        prs_df["id"].isin(deferred_ids)
                        & prs_df["pr_metadata_verified"].isin(["true", "retry"])
                    ].copy()
                    if not previous.empty:
                        self.logger.warning(
                            "Retaining the last verified version of %d deferred PR(s).",
                            len(previous),
                        )
                        page_df = page_df.loc[~page_df["id"].isin(previous["id"])]
                        # Keep the verified snapshot visible while retrying the update.
                        previous["pr_metadata_verified"] = "retry"
                        page_df = pd.concat([page_df, previous], ignore_index=True)
                    verified_page = page_df[
                        page_df["pr_metadata_verified"].isin(["true", "retry"])
                    ]
                    page_repos = extract_repositories_from_pull_requests(verified_page)
                    missing_repos = sorted(
                        repo
                        for repo in page_repos
                        if pd.notna(repo) and repo not in known_repos
                    )
                    for repo in missing_repos:
                        repo_df = github_api.fetch_single_repository(
                            repository=repo,
                            headers=self.headers,
                            deadline=self._deadline,
                            max_wait_seconds=self._max_wait_seconds,
                        )
                        repos_df = github_api._prep_and_concat_dfs(repos_df, repo_df)
                        known_repos.add(repo)
                        if "full_name" in repo_df.columns:
                            known_repos.update(
                                repo_df["full_name"].dropna().tolist()
                            )
                    prs_df = github_api._prep_and_concat_dfs(prs_df, page_df)
                    if "id" in page_df.columns and "updated_at" in page_df.columns:
                        for pr_id, updated_at in zip(
                            page_df["id"].tolist(),
                            page_df["updated_at"].tolist(),
                        ):
                            known_pr_updates[pr_id] = str(updated_at)
                    batch_counter += len(page_df)
                completed_authors += len(batch_authors)
                self.logger.info(
                    f"{batch_label} - Fetched {batch_counter} new pull requests {'since ' + last_update if last_update else ''}"
                )
            except github_api.RateLimitBudgetExceeded as exc:
                self._stopped_early = True
                remaining_authors = len(ordered_authors) - completed_authors
                self.logger.warning(
                    "Stopping early (%s). Saved data for %d/%d authors (%d PRs from in-progress %s); %d author(s) deferred to next run.",
                    exc,
                    completed_authors,
                    len(ordered_authors),
                    batch_counter,
                    batch_label,
                    remaining_authors,
                )
                break

        prs_df = github_api.enrich_pull_requests_agent_signals(
            prs_df=prs_df,
            headers=self.headers,
            since=self._agent_enrichment_since,
            deadline=self._deadline,
            max_wait_seconds=self._max_wait_seconds,
            blocked_organizations=blocked_organizations,
        )

        self._repositories_df = repos_df
        verified_prs = prs_df[prs_df["pr_metadata_verified"].isin(["true", "retry"])]
        self.repositories = extract_repositories_from_pull_requests(verified_prs)
        return prs_df

    def _repositories_to_df(self):
        """
        Fetches any remaining repositories not already loaded with pull requests
        and returns a pandas dataframe.

        Returns
        -------
        out - pd.DataFrame
        """
        base_repos_df = (
            self._repositories_df
            if self._repositories_df is not None
            else self._duckdb_src_repositories_df
        )
        if self.repositories is None:
            return base_repos_df

        existing_full_names = set(base_repos_df["full_name"].dropna().tolist())
        filtered_repositories = {
            repo
            for repo in self.repositories
            if pd.notna(repo) and repo not in existing_full_names
        }
        if not filtered_repositories:
            return base_repos_df

        if self._stopped_early:
            self.logger.warning(
                "Skipping %d remaining repository fetch(es) because fetch budget/rate limit was reached.",
                len(filtered_repositories),
            )
            return base_repos_df

        df = self.methods["repositories"](
            initial_df=base_repos_df,
            repositories=filtered_repositories,
            headers=self.headers,
            deadline=self._deadline,
            max_wait_seconds=self._max_wait_seconds,
        )
        self._repositories_df = df
        return df
