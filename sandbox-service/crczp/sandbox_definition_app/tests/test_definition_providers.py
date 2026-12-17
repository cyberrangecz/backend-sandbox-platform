"""Tests for definition provider implementations."""

import io

import pytest
import requests
from github import (
    BadCredentialsException,
    GithubException,
    RateLimitExceededException,
    UnknownObjectException,
)
from github.GithubException import RateLimitExceededExceedsMaxWait
from gitlab import GitlabError
from gitlab.exceptions import GitlabAuthenticationError, GitlabGetError

from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration, TopologyCacheMode
from crczp.sandbox_common_lib.exceptions import GitError, GitNotFoundError, GitUnavailableError
from crczp.sandbox_definition_app.lib.definition_providers import (
    GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS,
    GITLAB_TIMEOUT_SECONDS,
    GitHubProvider,
    GitlabProvider,
)

EXPECTED_RESULT_ARRAY = ['t', 'e', 's', 't']
EXPECTED_RESULT_STR = 'test'


class TestGitlabProvider:
    """Tests for the GitlabProvider implementation."""

    URL1 = 'https://gitlab.com/crczp/backend-python/sandbox-service.git'
    URL2 = 'https://gitlab.com/crczp/backend-python/sub-group/GRPX/sandbox-service.git'
    URL3 = 'https://gitlab.com:123456/sandbox-service.git'
    CFG = CrczpConfiguration.model_construct()

    @staticmethod
    def get_expected_url(url: str) -> str:
        """Return the expected project path derived from the URL."""
        no_prefix = url.replace('https://', '')
        return no_prefix[no_prefix.find('/') + 1 : -4]

    @pytest.mark.parametrize('url', [URL1, URL2, URL3])
    def test_get_project_path(self, url):
        """Test that the project path is correctly extracted from the URL."""
        gitlab_provider = GitlabProvider(url, self.CFG)
        assert gitlab_provider.project_path == self.get_expected_url(url)

    @pytest.fixture
    def gitlab_project(self, mocker):
        """Return a mocked Gitlab project."""
        project = mocker.MagicMock()
        return project

    @pytest.fixture
    def gitlab_provider(self, mocker, gitlab_project):  # pylint: disable=redefined-outer-name
        """Return a GitlabProvider with a mocked Gitlab client."""
        gitlab_provider = GitlabProvider(self.URL1, self.CFG)
        gitlab_provider.gl.projects.get = mocker.MagicMock()
        gitlab_provider.gl.projects.get.return_value = gitlab_project
        return gitlab_provider

    def test_get_file(self, mocker, gitlab_provider, gitlab_project):
        """Test that get_file returns the decoded file content."""
        file = mocker.MagicMock()
        file.decode.return_value = EXPECTED_RESULT_STR.encode()
        gitlab_project.files.get.return_value = file
        assert gitlab_provider.get_file('path', 'rev') == EXPECTED_RESULT_STR

    def test_get_file_project_not_found(self, gitlab_provider):
        """Test that a GitlabError from get_file raises GitError."""
        gitlab_provider.gl.projects.get.side_effect = GitlabError('project request error')
        with pytest.raises(GitError):
            gitlab_provider.get_file('path', 'rev')

    def test_get_file_file_not_found(self, gitlab_provider, gitlab_project):
        """Test that a RequestException from get_file raises GitError."""
        gitlab_project.files.get.side_effect = requests.exceptions.RequestException(
            'file request error'
        )
        with pytest.raises(GitError):
            gitlab_provider.get_file('path', 'rev')

    def test_get_branches(self, gitlab_provider, gitlab_project):
        """Test that get_branches returns the expected branch list."""
        gitlab_project.branches.list.return_value = EXPECTED_RESULT_ARRAY
        assert gitlab_provider.get_branches() == EXPECTED_RESULT_ARRAY

    def test_get_branches_project_not_found(self, gitlab_provider):
        """Test that a GitlabError from get_branches raises GitError."""
        gitlab_provider.gl.projects.get.side_effect = GitlabError('project request error')
        with pytest.raises(GitError):
            gitlab_provider.get_branches()

    def test_get_branches_branches_not_found(self, gitlab_provider, gitlab_project):
        """Test that a RequestException from get_branches raises GitError."""
        gitlab_project.branches.list.side_effect = requests.exceptions.RequestException(
            'branch request mock error'
        )
        with pytest.raises(GitError):
            gitlab_provider.get_branches()

    def test_get_tags(self, gitlab_provider, gitlab_project):
        """Test that get_tags returns the expected tag list."""
        gitlab_project.tags.list.return_value = EXPECTED_RESULT_ARRAY
        assert gitlab_provider.get_tags() == EXPECTED_RESULT_ARRAY

    def test_get_tags_project_not_found(self, gitlab_provider):
        """Test that a GitlabError from get_tags raises GitError."""
        gitlab_provider.gl.projects.get.side_effect = GitlabError('project request mock error')
        with pytest.raises(GitError):
            gitlab_provider.get_tags()

    def test_get_tags_tags_not_found(self, gitlab_provider, gitlab_project):
        """Test that a RequestException from get_tags raises GitError."""
        gitlab_project.tags.list.side_effect = requests.exceptions.RequestException(
            'tags request mock error'
        )
        with pytest.raises(GitError):
            gitlab_provider.get_tags()

    def test_get_refs(self, mocker, gitlab_provider):
        """Test that get_refs returns branches and tags combined."""
        gitlab_provider.get_branches = mocker.MagicMock()
        gitlab_provider.get_branches.return_value = EXPECTED_RESULT_ARRAY[:2]
        gitlab_provider.get_tags = mocker.MagicMock()
        gitlab_provider.get_tags.return_value = EXPECTED_RESULT_ARRAY[2:]
        assert gitlab_provider.get_refs() == EXPECTED_RESULT_ARRAY

    def test_get_rev_sha_from_refs(self, mocker, gitlab_provider):
        """Test that get_rev_sha returns the correct commit SHA from refs."""
        revision1 = mocker.MagicMock()
        revision1.name = 'other'
        revision1.id = '1'

        rev_name = 'test'
        expected_rev_sha = '2'
        revision2 = mocker.MagicMock()
        revision2.name = rev_name
        revision2.id = expected_rev_sha
        revision2.commit = {'id': expected_rev_sha}

        gitlab_provider.get_refs = mocker.MagicMock()
        gitlab_provider.get_refs.return_value = [revision1, revision2]
        assert gitlab_provider.get_rev_sha(rev_name) == expected_rev_sha

    def test_get_rev_sha_from_commits(self, mocker, gitlab_provider, gitlab_project):
        """Test that get_rev_sha falls back to commits when rev not found in refs."""
        expected_id = '1'
        commit = mocker.MagicMock()
        commit.id = expected_id
        gitlab_project.commits.get.return_value = commit

        gitlab_provider.get_refs = mocker.MagicMock()
        gitlab_provider.get_refs.return_value = []
        assert gitlab_provider.get_rev_sha('rev') == expected_id

    def test_get_rev_sha_project_not_found(self, gitlab_provider):
        """Test that a GitlabError from get_rev_sha raises GitError."""
        gitlab_provider.gl.projects.get.side_effect = GitlabError('project request mock error')
        with pytest.raises(GitError):
            gitlab_provider.get_rev_sha('rev')

    def test_get_rev_sha_commit_not_found(self, gitlab_provider, gitlab_project):
        """Test that a RequestException from get_rev_sha raises GitError."""
        gitlab_project.commits.get.side_effect = requests.exceptions.RequestException(
            'commit request mock error'
        )
        with pytest.raises(GitError):
            gitlab_provider.get_rev_sha('rev')

    def test_get_rev_sha_full_commit_id_makes_no_request(self, gitlab_provider):
        """Test that a full commit id is returned lowercased without asking GitLab."""
        full_sha = 'A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5F6A1B2'
        assert gitlab_provider.get_rev_sha(full_sha) == full_sha.lower()
        gitlab_provider.gl.projects.get.assert_not_called()


class TestGitHubProvider:
    """Tests for the GitHubProvider implementation."""

    URL = 'https://github.com/crczp/sandbox-service.git'

    @pytest.fixture
    def github_repo(self, mocker):
        """Return a mocked GitHub repository."""
        return mocker.MagicMock()

    @pytest.fixture
    def make_github_provider(self, mocker, github_repo):  # pylint: disable=redefined-outer-name
        """Return a factory building a GitHubProvider in a given topology cache mode."""
        mock_github = mocker.MagicMock()
        mock_github.get_repo.return_value = github_repo
        mocker.patch(
            'crczp.sandbox_definition_app.lib.definition_providers.Github',
            return_value=mock_github,
        )

        def _make(mode: TopologyCacheMode = TopologyCacheMode.AGGRESSIVE) -> GitHubProvider:
            return GitHubProvider(
                self.URL, CrczpConfiguration.model_construct(topology_cache_mode=mode)
            )

        return _make

    @pytest.fixture
    def github_provider(self, make_github_provider):  # pylint: disable=redefined-outer-name
        """Return a GitHubProvider in the default (AGGRESSIVE) topology cache mode."""
        return make_github_provider()

    def test_uses_the_token_of_the_repository_organization(self, mocker):
        """The client authenticates with the token of the organization the repository is in."""
        github = mocker.patch('crczp.sandbox_definition_app.lib.definition_providers.Github')
        config = CrczpConfiguration.model_construct(
            git_providers={'https://github.com/': 'host', 'https://github.com/crczp/': 'org'}
        )

        _ = GitHubProvider(self.URL, config).repo

        assert github.call_args.kwargs['auth'].token == 'org'
        github.return_value.get_repo.assert_called_once_with('crczp/sandbox-service')

    def test_get_refs_returns_branches_and_tags(self, github_provider, github_repo):
        """Test that get_refs returns the combined list of branches and tags."""
        branches = ['branch1', 'branch2']
        tags = ['tag1']
        github_repo.get_branches.return_value = branches
        github_repo.get_tags.return_value = tags
        assert github_provider.get_refs() == branches + tags

    def test_get_refs_raises_git_error_on_github_exception(self, github_provider, github_repo):
        """Test that a GithubException from get_refs raises GitError."""
        github_repo.get_branches.side_effect = GithubException(status=404, data={})
        with pytest.raises(GitError):
            github_provider.get_refs()

    def test_get_refs_raises_git_error_on_request_exception(self, github_provider, github_repo):
        """Test that a network error from get_refs raises GitError."""
        github_repo.get_branches.side_effect = requests.exceptions.ConnectionError()
        with pytest.raises(GitError):
            github_provider.get_refs()

    def test_get_file_raises_git_error_on_request_exception(self, github_provider, github_repo):
        """Test that a network error from get_file raises GitError."""
        github_repo.get_contents.side_effect = requests.exceptions.ConnectionError()
        with pytest.raises(GitError):
            github_provider.get_file('topology.yml', 'main')

    def test_get_rev_sha_fresh_resolves_ref_to_commit_sha(self, make_github_provider, github_repo):
        """Test that FRESH mode resolves a branch/tag name to its commit SHA."""
        provider = make_github_provider(TopologyCacheMode.FRESH)
        expected_sha = 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2'
        github_repo.get_commit.return_value.sha = expected_sha
        assert provider.get_rev_sha('main') == expected_sha
        github_repo.get_commit.assert_called_once_with('main')

    def test_get_rev_sha_fresh_idempotent_for_full_sha(self, make_github_provider, github_repo):
        """Test that FRESH mode returns an already-resolved SHA unchanged without asking GitHub."""
        provider = make_github_provider(TopologyCacheMode.FRESH)
        full_sha = 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2'
        assert provider.get_rev_sha(full_sha) == full_sha
        github_repo.get_commit.assert_not_called()

    def test_get_rev_sha_fresh_raises_git_error_when_ref_not_found(
        self, make_github_provider, github_repo
    ):
        """Test that an UnknownObjectException in FRESH mode raises GitError."""
        provider = make_github_provider(TopologyCacheMode.FRESH)
        github_repo.get_commit.side_effect = UnknownObjectException(status=404, data={})
        with pytest.raises(GitError):
            provider.get_rev_sha('nonexistent')

    def test_get_rev_sha_fresh_raises_git_error_on_github_exception(
        self, make_github_provider, github_repo
    ):
        """Test that a GithubException in FRESH mode raises GitError."""
        provider = make_github_provider(TopologyCacheMode.FRESH)
        github_repo.get_commit.side_effect = GithubException(status=500, data={})
        with pytest.raises(GitError):
            provider.get_rev_sha('main')

    def test_get_rev_sha_fresh_raises_git_error_on_request_exception(
        self, make_github_provider, github_repo
    ):
        """Test that a network error in FRESH mode raises GitError."""
        provider = make_github_provider(TopologyCacheMode.FRESH)
        github_repo.get_commit.side_effect = requests.exceptions.ConnectionError()
        with pytest.raises(GitError):
            provider.get_rev_sha('main')

    @pytest.mark.parametrize('mode', [TopologyCacheMode.AGGRESSIVE, TopologyCacheMode.FRESH_IMPORT])
    def test_get_rev_sha_branch_keyed_returns_rev_unchanged(
        self, make_github_provider, github_repo, mode
    ):
        """Test that AGGRESSIVE/FRESH_IMPORT return the rev unchanged with no GitHub call."""
        provider = make_github_provider(mode)
        assert provider.get_rev_sha('main') == 'main'
        github_repo.get_commit.assert_not_called()


def config_with_token(server: str | None) -> CrczpConfiguration:
    """A configuration with an access token for server, or with none."""
    return CrczpConfiguration.model_construct(
        git_providers={server: 'token'} if server else {},
        topology_cache_mode=TopologyCacheMode.AGGRESSIVE,
    )


class TestGitHubErrorMessages:
    """GitHub failures reach the user as messages that name their cause."""

    URL = 'https://github.com/crczp/sandbox-service.git'

    @pytest.fixture
    def github(self, mocker):
        """The mocked GitHub client the provider builds."""
        client = mocker.MagicMock()
        mocker.patch(
            'crczp.sandbox_definition_app.lib.definition_providers.Github', return_value=client
        )
        return client

    def test_missing_repository_without_token(self, github):
        github.get_repo.side_effect = UnknownObjectException(404, {'message': 'Not Found'})
        with pytest.raises(GitError) as error:
            _ = GitHubProvider(self.URL, config_with_token(None)).repo
        assert type(error.value) is GitError
        assert str(error.value) == (
            "Cannot find the GitHub repository 'crczp/sandbox-service' [url: "
            f'{self.URL}]. It does not exist, or it is private and no access token is '
            'configured for it.'
        )

    def test_missing_repository_with_token(self, github):
        """A token that cannot read the repository gets a 404 too, so it is no missing file."""
        github.get_repo.side_effect = UnknownObjectException(404, {'message': 'Not Found'})
        with pytest.raises(GitError, match='the configured access token cannot read it') as error:
            _ = GitHubProvider(self.URL, config_with_token('https://github.com/')).repo
        assert type(error.value) is GitError

    def test_repository_name_shows_look_alike_characters(self, github):
        github.get_repo.side_effect = UnknownObjectException(404, {'message': 'Not Found'})
        url = 'https://github.com/crczp‑org/sandbox-service.git'
        with pytest.raises(GitError, match=r"'crczp\\u2011org/sandbox-service'"):
            _ = GitHubProvider(url, config_with_token(None)).repo

    def test_rejected_token(self, github):
        github.get_repo.side_effect = BadCredentialsException(401, {'message': 'Bad credentials'})
        with pytest.raises(GitError) as error:
            _ = GitHubProvider(self.URL, config_with_token('https://github.com/')).repo
        assert type(error.value) is GitError
        assert 'GitHub rejected the configured access token' in str(error.value)

    def test_rate_limit_without_token(self, github):
        github.get_repo.side_effect = RateLimitExceededException(
            403,
            {'message': 'API rate limit exceeded for 192.0.2.1.'},
            {'X-RateLimit-Reset': '1700000000'},
        )
        with pytest.raises(GitUnavailableError) as error:
            _ = GitHubProvider(self.URL, config_with_token(None)).repo
        assert error.value.status_code == 503
        assert str(error.value) == (
            'GitHub API rate limit exceeded while reading the GitHub repository '
            f"'crczp/sandbox-service' [url: {self.URL}]; it resets at 22:13 UTC. "
            'Configure a GitHub access token for it to raise the limit.'
        )

    def test_rate_limit_longer_than_the_wait(self, github):
        github.get_repo.side_effect = RateLimitExceededExceedsMaxWait(
            403, b'{"message": "API rate limit exceeded"}', {'x-ratelimit-reset': 'soon'}, wait=900
        )
        with pytest.raises(GitUnavailableError, match='rate limit exceeded') as error:
            _ = GitHubProvider(self.URL, config_with_token('https://github.com/')).repo
        assert 'resets at' not in str(error.value)
        assert 'Configure' not in str(error.value)

    def test_rate_limit_wait_is_capped(self, mocker):
        github_class = mocker.patch('crczp.sandbox_definition_app.lib.definition_providers.Github')
        GitHubProvider(self.URL, config_with_token(None))
        retry = github_class.call_args.kwargs['retry']
        assert retry.max_rate_limit_wait == GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS

    def test_other_api_error_carries_github_message(self, github):
        github.get_repo.side_effect = GithubException(
            403, {'message': 'Resource protected by organization SAML enforcement.'}
        )
        with pytest.raises(GitError) as error:
            _ = GitHubProvider(self.URL, config_with_token('https://github.com/')).repo
        assert str(error.value) == (
            "GitHub API error 403 while reading the GitHub repository 'crczp/sandbox-service' "
            f'[url: {self.URL}]: Resource protected by organization SAML enforcement.'
        )

    def test_unreachable_api(self, github):
        github.get_repo.side_effect = requests.exceptions.ConnectionError()
        with pytest.raises(
            GitUnavailableError, match='Cannot reach the GitHub API.*ConnectionError'
        ):
            _ = GitHubProvider(self.URL, config_with_token(None)).repo

    def test_missing_file_carries_github_reason(self, github):
        github.get_repo.return_value.full_name = 'crczp/sandbox-service'
        # GitHub's 404 for a missing ref is a plain GithubException in PyGithub.
        github.get_repo.return_value.get_contents.side_effect = GithubException(
            404, {'message': 'No commit found for the ref nope'}
        )
        provider = GitHubProvider(self.URL, config_with_token(None))
        with pytest.raises(GitNotFoundError) as error:
            provider.get_file('topology.yml', 'nope')
        assert str(error.value) == (
            "Cannot find 'topology.yml' in crczp/sandbox-service [rev: 'nope']: "
            'No commit found for the ref nope.'
        )


class TestGitlabErrorMessages:
    """GitLab failures reach the user as messages that name their cause."""

    URL = 'https://gitlab.com/crczp/sandbox-service.git'

    def make_provider(self, mocker, server: str | None, project_error=None) -> GitlabProvider:
        """A GitlabProvider whose project lookup fails with project_error, if given."""
        provider = GitlabProvider(self.URL, config_with_token(server))
        provider.gl.projects.get = mocker.MagicMock(side_effect=project_error)
        return provider

    def test_missing_project(self, mocker):
        provider = self.make_provider(
            mocker, None, GitlabGetError('404 Project Not Found', response_code=404)
        )
        with pytest.raises(GitError) as error:
            provider.get_file('topology.yml', 'master')
        assert type(error.value) is GitError
        assert str(error.value) == (
            "Cannot find the GitLab project 'crczp/sandbox-service': 404 Project Not Found. "
            'It does not exist, or it is private and no access token is configured for it.'
        )

    def test_missing_file(self, mocker):
        provider = self.make_provider(mocker, 'https://gitlab.com/')
        project = mocker.MagicMock()
        project.files.get.side_effect = GitlabGetError('404 File Not Found', response_code=404)
        provider.gl.projects.get = mocker.MagicMock(return_value=project)
        with pytest.raises(GitNotFoundError) as error:
            provider.get_file('topology.yml', 'master')
        assert str(error.value) == (
            "Cannot find 'topology.yml' in crczp/sandbox-service [rev: 'master']: "
            '404 File Not Found.'
        )

    @pytest.mark.parametrize(
        ('server', 'expected'),
        [
            ('https://gitlab.com/', 'GitLab rejected the configured access token'),
            (None, 'GitLab requires an access token'),
        ],
    )
    def test_authentication(self, mocker, server, expected):
        provider = self.make_provider(
            mocker, server, GitlabAuthenticationError('401 Unauthorized', response_code=401)
        )
        with pytest.raises(GitError, match=expected) as error:
            provider.get_refs()
        assert type(error.value) is GitError

    def test_rate_limit(self, mocker):
        provider = self.make_provider(
            mocker, None, GitlabGetError('429 Too Many Requests', response_code=429)
        )
        with pytest.raises(GitUnavailableError, match='GitLab API rate limit exceeded'):
            provider.get_refs()

    def test_rate_limit_fails_without_waiting(self, mocker):
        sleep = mocker.patch('gitlab.utils.time.sleep')
        response = requests.Response()
        response.status_code = 429
        response.headers['Retry-After'] = '60'
        response.raw = io.BytesIO(b'{"message": "429 Too Many Requests"}')
        request = mocker.patch.object(requests.Session, 'request', return_value=response)
        provider = GitlabProvider(self.URL, config_with_token(None))

        with pytest.raises(GitUnavailableError, match='GitLab API rate limit exceeded'):
            provider.get_file('topology.yml', 'master')
        sleep.assert_not_called()
        assert request.call_args.kwargs['timeout'] == GITLAB_TIMEOUT_SECONDS

    def test_other_api_error(self, mocker):
        provider = self.make_provider(
            mocker, None, GitlabGetError('500 Internal Server Error', response_code=500)
        )
        with pytest.raises(GitError, match='GitLab API error 500 .*500 Internal Server Error'):
            provider.get_rev_sha('master')

    def test_rejected_certificate_is_a_configuration_error(self, mocker):
        provider = self.make_provider(
            mocker, None, requests.exceptions.SSLError('certificate verify failed')
        )
        with pytest.raises(GitError, match='git_skip_ssl_verification') as error:
            provider.get_file('topology.yml', 'master')
        assert type(error.value) is GitError

    def test_unreachable_api(self, mocker):
        provider = self.make_provider(mocker, None, requests.exceptions.ConnectTimeout())
        with pytest.raises(
            GitUnavailableError, match='Cannot reach the GitLab API.*ConnectTimeout'
        ):
            provider.get_file('topology.yml', 'master')


@pytest.mark.integration
class TestGitIntegration:
    """Integration tests for Git definition providers."""  # pylint: disable=too-few-public-methods

    def test_def_provider(self):
        """Placeholder integration test."""
        assert True
