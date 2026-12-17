"""Git provider implementations for accessing sandbox definition files."""

import base64
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, override
from urllib.parse import ParseResult, urlparse

import gitlab
import requests
import structlog
from github import (
    Auth,
    BadCredentialsException,
    Github,
    GithubException,
    GithubRetry,
    RateLimitExceededException,
)
from github.Branch import Branch
from github.Repository import Repository
from github.Tag import Tag
from gitlab.v4.objects import Project

from crczp.sandbox_common_lib import exceptions, git_config
from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration, TopologyCacheMode

LOG = structlog.get_logger()
CRCZP_GIT_PREFIX = 'repos'
FULL_COMMIT_ID = re.compile(r'[0-9a-fA-F]{40}')

# PyGithub otherwise sleeps until the rate limit resets, up to an hour, past the request timeout.
# urllib3 still waits out a Retry-After answer (secondary limits) in full: rare at our request rate.
GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS = 10
# python-gitlab waits for an answer forever by default; this is PyGithub's default timeout.
GITLAB_TIMEOUT_SECONDS = 15

GitHubErrors = (GithubException, requests.exceptions.RequestException)
GitlabErrors = (gitlab.exceptions.GitlabError, requests.exceptions.RequestException)


class DefinitionProvider(ABC):
    """Abstract base class for definition providers."""

    def __init__(self, url: str, config: CrczpConfiguration) -> None:
        super().__init__()
        self.git_rest_server = git_config.get_rest_server(url)
        self.git_access_token = git_config.get_git_token(url, config)

    @abstractmethod
    def get_file(self, path: str, rev: str) -> str:
        """Get file from repo as a string."""

    @abstractmethod
    def get_refs(self) -> list[Any]:
        """Get a list of refs (branches + tags)."""

    @abstractmethod
    def get_rev_sha(self, rev: str) -> str:
        """Get a sha of a rev."""

    @staticmethod
    def validate_https(url: str) -> ParseResult:
        """Validate and parse an HTTPS git URL."""
        if not url.startswith('https://') or not url.endswith('.git'):
            raise exceptions.GitError(
                f'Invalid URL. Has to be a GIT URL cloned with HTTPS: expected='
                f'https://example.gitlab.com/[url path].git, actual={url}'
            )

        return urlparse(url)


class GitlabProvider(DefinitionProvider):
    """Definition provider for Gitlab API.

    Its requests fail on a rate limit at once: python-gitlab would otherwise sleep out each
    429 answer and retry the request up to ten times.
    """

    def __init__(self, url: str, config: CrczpConfiguration):
        super().__init__(url, config)
        url_parsed = self.validate_https(url)
        self.project_path = self.get_project_path(url_parsed)
        self.gl = gitlab.Gitlab(
            self.git_rest_server,
            private_token=self.git_access_token or None,
            ssl_verify=not config.git_skip_ssl_verification,
            timeout=GITLAB_TIMEOUT_SECONDS,
        )

    def _project(self) -> Project:
        try:
            return self.gl.projects.get(self.project_path, obey_rate_limit=False)
        except GitlabErrors as ex:
            raise _gitlab_error(
                ex,
                f'the GitLab project {ascii(self.project_path)}',
                has_token=bool(self.git_access_token),
                repository=True,
            ) from ex

    def _error(self, ex: Exception, what: str) -> exceptions.GitError:
        return _gitlab_error(ex, what, bool(self.git_access_token))

    @override
    def get_file(self, path: str, rev: str) -> str:
        """Get file from repo as a string."""
        project = self._project()
        try:
            file = project.files.get(file_path=path, ref=rev, obey_rate_limit=False)
        except GitlabErrors as ex:
            raise self._error(ex, f"'{path}' in {self.project_path} [rev: '{rev}']") from ex
        return file.decode().decode()  # One decode to get content, one from bytes to str

    def get_branches(self) -> list[Any]:
        """Return a list of branches for this repository."""
        project = self._project()
        try:
            return project.branches.list(obey_rate_limit=False)
        except GitlabErrors as ex:
            raise self._error(ex, f'the branches of {self.project_path}') from ex

    def get_tags(self) -> list[Any]:
        """Return a list of tags for this repository."""
        project = self._project()
        try:
            return project.tags.list(obey_rate_limit=False)
        except GitlabErrors as ex:
            raise self._error(ex, f'the tags of {self.project_path}') from ex

    @override
    def get_refs(self) -> list[Any]:
        return self.get_branches() + self.get_tags()

    @override
    def get_rev_sha(self, rev: str) -> str:
        """
        Resolve a branch, a tag or a commit id to a full commit id.

        A full commit id is returned as given, without a request to GitLab.
        """
        if FULL_COMMIT_ID.fullmatch(rev):
            return rev.lower()
        for ref in self.get_refs():
            if ref.name == rev:
                return ref.commit['id']
        project = self._project()
        try:
            return project.commits.get(rev, obey_rate_limit=False).id
        except GitlabErrors as ex:
            raise self._error(ex, f"the revision '{rev}' in {self.project_path}") from ex

    @staticmethod
    def get_project_path(url_parsed: ParseResult) -> str:
        """Extract the GitLab project path from a parsed HTTPS URL."""
        project_path = url_parsed.path[:-4] if url_parsed.path[-4:] == '.git' else url_parsed.path
        path_start = project_path.index('/') + 1
        return project_path[path_start:]


class GitHubProvider(DefinitionProvider):
    """
    Sandbox definition provider compatible with GitHub.

    The repository is looked up on the first call that needs it, so a provider whose answers all
    come from a cache makes no GitHub API request. A rate limit that would take longer than a few
    seconds to lift fails the request at once instead of holding the worker.
    """

    def __init__(self, url: str, config: CrczpConfiguration) -> None:
        super().__init__(url, config)
        self.url = url
        self.topology_cache_mode = config.topology_cache_mode
        self._github_client = Github(
            auth=Auth.Token(self.git_access_token) if self.git_access_token else None,
            retry=GithubRetry(max_rate_limit_wait=GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS),
        )
        self._repo: Repository | None = None

    @property
    def repo(self) -> Repository:
        """The GitHub repository, looked up once on first access."""
        if self._repo is None:
            repo_name = self._get_repo_name(self.url)
            try:
                self._repo = self._github_client.get_repo(repo_name)
            except GitHubErrors as exc:
                raise _github_error(
                    exc,
                    f'the GitHub repository {ascii(repo_name)} [url: {self.url}]',
                    has_token=bool(self.git_access_token),
                    repository=True,
                ) from exc
        return self._repo

    def _get_repo_name(self, url: str) -> str:
        return url.removeprefix(self.git_rest_server).removesuffix('.git')

    def _error(self, exc: Exception, what: str) -> exceptions.GitError:
        return _github_error(exc, what, bool(self.git_access_token))

    @override
    def get_file(self, path: str, rev: str) -> str:
        """
        Get the plain text content of the file.
        """
        repo = self.repo
        try:
            contents = repo.get_contents(path, ref=rev)
        except GitHubErrors as exc:
            raise self._error(exc, f"'{path}' in {repo.full_name} [rev: '{rev}']") from exc
        if isinstance(contents, list):
            raise exceptions.GitError(
                f"Path '{path}' is a directory in {self.repo.full_name} [rev: '{rev}']"
            )
        return base64.b64decode(contents.content).decode()

    @override
    def get_refs(self) -> list[Branch | Tag]:
        """Return a list of branches and tags for this repository."""
        try:
            return list(self.repo.get_branches()) + list(self.repo.get_tags())
        except GitHubErrors as exc:
            raise self._error(exc, f'the branches and tags of {self.repo.full_name}') from exc

    @override
    def get_rev_sha(self, rev: str) -> str:
        """
        Resolve a rev to the value used in the topology cache key.

        A full commit id is returned as given, without a request to GitHub. In FRESH mode,
        resolve any other branch/tag/rev to its commit SHA via GitHub, so a moved branch
        yields a new cache key and pushes are picked up. In AGGRESSIVE and FRESH_IMPORT
        modes, return the rev unchanged (branch name) for a cache key that is stable per
        branch.
        """
        if FULL_COMMIT_ID.fullmatch(rev):
            return rev.lower()
        if self.topology_cache_mode is not TopologyCacheMode.FRESH:
            return rev
        try:
            return self.repo.get_commit(rev).sha
        except GitHubErrors as exc:
            raise self._error(exc, f"the revision '{rev}' in {self.repo.full_name}") from exc


def _missing_repository(what: str, detail: str, has_token: bool) -> exceptions.GitError:
    """The error for a repository the Git server answers 404 for."""
    # Not a GitNotFoundError, which callers take for a missing optional file: the server also
    # answers 404 when the access token cannot read the repository.
    if has_token:
        hint = 'the configured access token cannot read it'
    else:
        hint = 'it is private and no access token is configured for it'
    return exceptions.GitError(f'Cannot find {what}{detail}. It does not exist, or {hint}.')


def _github_error(
    exc: Exception, what: str, has_token: bool, repository: bool = False
) -> exceptions.GitError:
    """Turn a GitHub API or network failure into a GitError that says what went wrong."""
    if not isinstance(exc, GithubException):
        return exceptions.GitUnavailableError(
            f'Cannot reach the GitHub API to read {what}: {type(exc).__name__}.'
        )
    if isinstance(exc, RateLimitExceededException):
        message = f'GitHub API rate limit exceeded while reading {what}'
        reset = _header(exc.headers, 'x-ratelimit-reset')
        if reset and reset.isdigit():
            message += f'; it resets at {datetime.fromtimestamp(int(reset), UTC):%H:%M} UTC'
        if not has_token:
            message += '. Configure a GitHub access token for it to raise the limit'
        return exceptions.GitUnavailableError(f'{message}.')
    if isinstance(exc, BadCredentialsException):
        return exceptions.GitError(
            f'GitHub rejected the configured access token while reading {what}: '
            'it is invalid or expired.'
        )
    reason = _github_reason(exc)
    # PyGithub raises a plain GithubException for some 404s, e.g. a missing ref.
    if exc.status == 404:
        detail = f': {reason}' if reason and reason != 'Not Found' else ''
        if repository:
            return _missing_repository(what, detail, has_token)
        return exceptions.GitNotFoundError(f'Cannot find {what}{detail}.')
    detail = f': {reason}' if reason else ''
    return exceptions.GitError(f'GitHub API error {exc.status} while reading {what}{detail}')


def _github_reason(exc: GithubException) -> str | None:
    """The message GitHub sent with an error response."""
    data = exc.data
    if isinstance(data, bytes):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    if isinstance(data, dict) and isinstance(data.get('message'), str):
        return data['message']
    return exc.message


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    return next((value for key, value in (headers or {}).items() if key.lower() == name), None)


def _gitlab_error(
    exc: Exception, what: str, has_token: bool, repository: bool = False
) -> exceptions.GitError:
    """Turn a GitLab API or network failure into a GitError that says what went wrong."""
    # Before the network errors it belongs to: retrying will not fix the server's certificate.
    if isinstance(exc, requests.exceptions.SSLError):
        return exceptions.GitError(
            f'The TLS connection to the GitLab server failed while reading {what}. If its '
            'certificate is self-signed or from a private CA, add the CA to '
            'ssl_ca_certificate_verify, or set git_skip_ssl_verification.'
        )
    if not isinstance(exc, gitlab.exceptions.GitlabError):
        return exceptions.GitUnavailableError(
            f'Cannot reach the GitLab API to read {what}: {type(exc).__name__}.'
        )
    reason = exc.error_message
    if isinstance(exc, gitlab.exceptions.GitlabAuthenticationError):
        if has_token:
            return exceptions.GitError(
                f'GitLab rejected the configured access token while reading {what}: '
                'it is invalid or expired.'
            )
        return exceptions.GitError(
            f'GitLab requires an access token to read {what}, and none is configured for it.'
        )
    if exc.response_code == 404:
        if repository:
            return _missing_repository(what, f': {reason}', has_token)
        return exceptions.GitNotFoundError(f'Cannot find {what}: {reason}.')
    if exc.response_code == 429:
        return exceptions.GitUnavailableError(
            f'GitLab API rate limit exceeded while reading {what}.'
        )
    if exc.response_code is None:
        return exceptions.GitError(f'GitLab error while reading {what}: {reason}')
    return exceptions.GitError(
        f'GitLab API error {exc.response_code} while reading {what}: {reason}'
    )
