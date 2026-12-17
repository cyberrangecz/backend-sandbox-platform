"""Tests for the generic git definition provider, run against a real local HTTPS git server."""

# pylint: disable=redefined-outer-name

import base64
import datetime
import os
import shutil
import ssl
import subprocess  # noqa: S404
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from dulwich import porcelain
from dulwich.objects import Blob, ObjectID
from dulwich.refs import Ref
from dulwich.repo import MemoryRepo, Repo
from dulwich.web import DictBackend, make_wsgi_chain

from crczp.sandbox_common_lib import git_config
from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration, GitType
from crczp.sandbox_common_lib.crczp_service_config import CrczpServiceConfig
from crczp.sandbox_common_lib.exceptions import GitError, GitNotFoundError
from crczp.sandbox_definition_app.lib import definitions
from crczp.sandbox_definition_app.lib.definition_providers import (
    GenericGitProvider,
    GitlabProvider,
)

CONFIG_PATH = Path(__file__).parents[2] / 'sandbox_service_project' / 'tests' / 'config.yml'
GIT_USER = 'git'
GIT_TOKEN = 'test-token'  # noqa: S105  # grants access to nothing
TOPOLOGY_TEXT = 'name: topology\n'
BUILD_TOPOLOGY_TEXT = 'name: build-topology\n'


@dataclass
class GitServer:
    """A running HTTPS git server and the commits it serves."""

    base_url: str
    repository_url: str
    master_sha: str
    build_sha: str
    upload_pack_requests: list[str] = field(default_factory=list)


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence request logging."""


def _write_certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509
        .CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    certificate_path, key_path = directory / 'cert.pem', directory / 'key.pem'
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certificate_path, key_path


def _commit(repository_path: Path, files: dict[str, str], message: str) -> str:
    for relative_path, text in files.items():
        target = repository_path / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    porcelain.add(str(repository_path), [str(repository_path / name) for name in files])
    return porcelain.commit(
        str(repository_path),
        message=message.encode(),
        author=b'a <a@a>',
        committer=b'a <a@a>',
        sign=False,
    ).decode()


def _create_repository(path: Path) -> tuple[str, str]:
    """Create a repository with master, a lightweight and an annotated tag, and a build branch."""
    Repo.init(str(path), mkdir=True, default_branch=b'master').close()
    master_sha = _commit(
        path, {'topology.yml': TOPOLOGY_TEXT, 'nested/file.txt': 'nested\n'}, 'one'
    )
    porcelain.tag_create(str(path), b'light')
    porcelain.tag_create(
        str(path), b'annotated', annotated=True, message=b'note', author=b'a <a@a>', sign=False
    )
    porcelain.branch_create(str(path), b'feature')
    porcelain.checkout(str(path), b'feature')
    build_sha = _commit(path, {'topology.yml': BUILD_TOPOLOGY_TEXT}, 'build')
    porcelain.branch_create(str(path), f'build/{build_sha}'.encode(), objectish=build_sha.encode())
    porcelain.checkout(str(path), b'master')
    porcelain.branch_delete(str(path), b'feature')
    return master_sha, build_sha


@contextmanager
def _serving(
    certificate_directory: Path, git_application, master_sha: str, build_sha: str
) -> Generator[GitServer]:
    """Serve a git WSGI application over HTTPS with basic authentication."""
    expected = 'Basic ' + base64.b64encode(f'{GIT_USER}:{GIT_TOKEN}'.encode()).decode()
    upload_pack_requests: list[str] = []

    def application(environ, start_response):
        if environ.get('HTTP_AUTHORIZATION') != expected:
            start_response('401 Unauthorized', [('WWW-Authenticate', 'Basic realm="git"')])
            return [b'']
        if environ['PATH_INFO'].endswith('git-upload-pack'):
            upload_pack_requests.append(environ['PATH_INFO'])
        return git_application(environ, start_response)

    server = make_server(
        '127.0.0.1', 0, application, server_class=WSGIServer, handler_class=_QuietHandler
    )
    certificate_path, key_path = _write_certificate(certificate_directory)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f'https://127.0.0.1:{server.server_port}/'
    try:
        yield GitServer(
            base_url, f'{base_url}repo.git', master_sha, build_sha, upload_pack_requests
        )
    finally:
        server.shutdown()
        server.server_close()


def _git_http_backend(project_root: Path, protocol_version: str | None = None):
    """
    A WSGI application running git's own smart HTTP server on the repositories of a folder.

    A protocol version replaces the one the client asks for.
    """

    def application(environ, start_response):
        body = environ['wsgi.input'].read(int(environ.get('CONTENT_LENGTH') or 0))
        variables = {
            'PATH': os.environ['PATH'],
            'GIT_PROJECT_ROOT': str(project_root),
            'GIT_HTTP_EXPORT_ALL': '1',
            'GIT_PROTOCOL': (
                environ.get('HTTP_GIT_PROTOCOL', '')
                if protocol_version is None
                else f'version={protocol_version}'
            ),
            'HTTP_CONTENT_ENCODING': environ.get('HTTP_CONTENT_ENCODING', ''),
            'REQUEST_METHOD': environ['REQUEST_METHOD'],
            'PATH_INFO': environ['PATH_INFO'],
            'QUERY_STRING': environ.get('QUERY_STRING', ''),
            'CONTENT_TYPE': environ.get('CONTENT_TYPE', ''),
            'CONTENT_LENGTH': str(len(body)),
        }
        output = subprocess.run(  # noqa: S603
            ['git', 'http-backend'],  # noqa: S607
            input=body,
            env=variables,
            capture_output=True,
            check=False,
        ).stdout
        head, _, payload = output.partition(b'\r\n\r\n')
        headers = [tuple(line.split(': ', 1)) for line in head.decode().split('\r\n')]
        status = next((value for name, value in headers if name == 'Status'), '200 OK')
        start_response(status, [(name, value) for name, value in headers if name != 'Status'])
        return [payload]

    return application


@pytest.fixture(scope='module')
def served_repository(tmp_path_factory) -> tuple[Path, str, str]:
    """Create the served repository; return its parent folder, master and build commit ids."""
    directory = tmp_path_factory.mktemp('repositories')
    master_sha, build_sha = _create_repository(directory / 'repo.git')
    return directory, master_sha, build_sha


@pytest.fixture(scope='module')
def git_server(served_repository, tmp_path_factory) -> Iterator[GitServer]:
    """Serve the repository through dulwich, which offers no partial fetch over HTTP."""
    directory, master_sha, build_sha = served_repository
    with Repo(str(directory / 'repo.git')) as repository:
        git_application = make_wsgi_chain(DictBackend({'/repo.git': repository}))
        with _serving(
            tmp_path_factory.mktemp('certificate'), git_application, master_sha, build_sha
        ) as server:
            yield server


@pytest.fixture(scope='module')
def partial_git_server(served_repository, tmp_path_factory) -> Iterator[GitServer]:
    """Serve the repository through git http-backend, with partial fetches allowed."""
    if shutil.which('git') is None:
        pytest.skip('git is not installed')
    directory, master_sha, build_sha = served_repository
    with Repo(str(directory / 'repo.git')) as repository:
        config = repository.get_config()
        config.set((b'uploadpack',), b'allowFilter', True)
        config.write_to_path()
    with _serving(
        tmp_path_factory.mktemp('certificate'),
        _git_http_backend(directory),
        master_sha,
        build_sha,
    ) as server:
        yield server


@pytest.fixture(scope='module')
def history_repository(tmp_path_factory) -> tuple[Path, str, str]:
    """Create a repository with a commit no ref reaches; return its folder, that commit, the tip."""
    directory = tmp_path_factory.mktemp('history')
    path = directory / 'repo.git'
    Repo.init(str(path), mkdir=True, default_branch=b'master').close()
    tip_sha = _commit(path, {'topology.yml': BUILD_TOPOLOGY_TEXT}, 'one')
    buried_sha = _commit(path, {'topology.yml': TOPOLOGY_TEXT}, 'two')
    with Repo(str(path)) as repository:
        repository.refs[Ref(b'refs/heads/master')] = ObjectID(tip_sha.encode())
    return directory, buried_sha, tip_sha


@pytest.fixture(scope='module')
def history_refusing_server(history_repository, tmp_path_factory) -> Iterator[GitServer]:
    """Serve the history repository through git http-backend speaking protocol v0."""
    if shutil.which('git') is None:
        pytest.skip('git is not installed')
    directory, buried_sha, tip_sha = history_repository
    with _serving(
        tmp_path_factory.mktemp('certificate'),
        _git_http_backend(directory, '0'),
        buried_sha,
        tip_sha,
    ) as server:
        yield server


@pytest.fixture(scope='module')
def history_v2_git_server(history_repository, tmp_path_factory) -> Iterator[GitServer]:
    """Serve the history repository through git http-backend speaking protocol v2."""
    if shutil.which('git') is None:
        pytest.skip('git is not installed')
    directory, buried_sha, tip_sha = history_repository
    with _serving(
        tmp_path_factory.mktemp('certificate'),
        _git_http_backend(directory, '2'),
        buried_sha,
        tip_sha,
    ) as server:
        yield server


def _configuration(server: GitServer, token: str = GIT_TOKEN) -> CrczpConfiguration:
    return CrczpConfiguration.model_construct(
        git_user=GIT_USER,
        git_providers={server.base_url: token},
        git_generic_servers=[server.base_url],
        git_skip_ssl_verification=True,
    )


@pytest.fixture
def provider(git_server) -> GenericGitProvider:
    """Return a provider of the repository served without partial fetch support."""
    return GenericGitProvider(git_server.repository_url, _configuration(git_server))


@pytest.fixture
def partial_provider(partial_git_server) -> GenericGitProvider:
    """Return a provider of the repository served with partial fetch support."""
    return GenericGitProvider(partial_git_server.repository_url, _configuration(partial_git_server))


@pytest.fixture
def fetched_repositories(monkeypatch) -> list[MemoryRepo]:
    """Record every in-memory repository the providers fetch, in fetch order."""
    repositories: list[MemoryRepo] = []
    fetch_object = GenericGitProvider._fetch_object  # pylint: disable=protected-access

    def recording(self, *args, **kwargs) -> MemoryRepo:
        repository = fetch_object(self, *args, **kwargs)
        repositories.append(repository)
        return repository

    monkeypatch.setattr(GenericGitProvider, '_fetch_object', recording)
    return repositories


class TestGenericGitProvider:
    """Tests for GenericGitProvider."""

    def test_resolves_branch_tag_and_commit_id(self, provider, git_server):
        """A branch, both tag kinds and a full commit id resolve to the commit id."""
        assert provider.get_rev_sha('master') == git_server.master_sha
        assert provider.get_rev_sha('light') == git_server.master_sha
        assert provider.get_rev_sha('annotated') == git_server.master_sha
        assert provider.get_rev_sha(git_server.build_sha) == git_server.build_sha

    def test_get_rev_sha_unknown_rev(self, provider):
        """An unknown rev raises GitError."""
        with pytest.raises(GitError):
            provider.get_rev_sha('missing')

    def test_get_refs(self, provider):
        """Branches and tags are listed by short name."""
        names = {ref.name for ref in provider.get_refs()}
        assert {'master', 'light', 'annotated'} <= names

    def test_get_file_by_branch_tag_and_nested_path(self, provider):
        """Files are read by branch, tag and from subdirectories."""
        assert provider.get_file('topology.yml', 'master') == TOPOLOGY_TEXT
        assert provider.get_file('topology.yml', 'annotated') == TOPOLOGY_TEXT
        assert provider.get_file('nested/file.txt', 'master') == 'nested\n'

    def test_get_file_of_commit_only_on_build_branch(self, provider, git_server):
        """A commit reachable only from a build branch is read by its commit id."""
        assert provider.get_file('topology.yml', git_server.build_sha) == BUILD_TOPOLOGY_TEXT
        assert provider.get_file('topology.yml', 'master') == TOPOLOGY_TEXT

    def test_get_file_missing_path_and_directory(self, provider):
        """A missing path and a directory raise GitError."""
        with pytest.raises(GitError):
            provider.get_file('nope.yml', 'master')
        with pytest.raises(GitError):
            provider.get_file('nested', 'master')

    def test_get_file_unknown_commit(self, provider):
        """A well-formed commit id absent from the server raises GitError."""
        with pytest.raises(GitError):
            provider.get_file('topology.yml', 'f' * 40)

    def test_get_file_through_a_file_path(self, provider):
        """A path that continues below a file raises GitNotFoundError."""
        with pytest.raises(GitNotFoundError):
            provider.get_file('topology.yml/inner', 'master')

    def test_server_without_partial_fetch_serves_file_in_one_fetch(self, provider, git_server):
        """A server ignoring the blob filter sends the whole commit, so no blob is fetched apart."""
        git_server.upload_pack_requests.clear()
        assert provider.get_file('nested/file.txt', git_server.master_sha) == 'nested\n'
        assert len(git_server.upload_pack_requests) == 1

    def test_each_read_fetches_again(self, provider, git_server):
        """Reads are not cached by the provider."""
        git_server.upload_pack_requests.clear()
        for _ in range(2):
            provider.get_file('topology.yml', git_server.build_sha)
        assert len(git_server.upload_pack_requests) == 2

    def test_wrong_token(self, git_server):
        """A wrong token raises GitError."""
        wrong = GenericGitProvider(git_server.repository_url, _configuration(git_server, 'wrong'))
        with pytest.raises(GitError):
            wrong.get_refs()

    def test_rejects_non_https_url(self, git_server):
        """An URL that is not an HTTPS git URL raises GitError."""
        with pytest.raises(GitError):
            GenericGitProvider('http://127.0.0.1/repo.git', _configuration(git_server))


class TestPartialFetch:
    """Tests for GenericGitProvider against a server supporting partial fetches."""

    def test_fetches_only_the_requested_blob(self, partial_provider, fetched_repositories):
        """The commit is fetched without blobs, then only the blob of the file."""
        assert partial_provider.get_file('nested/file.txt', 'master') == 'nested\n'

        trees, blob = fetched_repositories
        assert not any(isinstance(trees[sha], Blob) for sha in trees.object_store)
        assert [blob[sha].data for sha in blob.object_store] == [b'nested\n']

    def test_get_file_of_commit_only_on_build_branch(self, partial_provider, partial_git_server):
        """A commit reachable only from a build branch is read by its commit id."""
        assert (
            partial_provider.get_file('topology.yml', partial_git_server.build_sha)
            == BUILD_TOPOLOGY_TEXT
        )

    @pytest.mark.parametrize('path', ['nope.yml', 'topology.yml/inner'])
    def test_get_file_missing_path(self, partial_provider, path):
        """A missing path, also one continuing below a file, raises GitNotFoundError."""
        with pytest.raises(GitNotFoundError):
            partial_provider.get_file(path, 'master')

    def test_get_file_directory(self, partial_provider):
        """A directory raises GitError."""
        with pytest.raises(GitError, match='directory'):
            partial_provider.get_file('nested', 'master')


class TestCommitReachableOnlyFromHistory:
    """Tests for reading a commit that no branch or tag points at."""

    def test_refused_want_raises_plain_git_error(self, history_refusing_server):
        """A server that does not serve unadvertised commits raises GitError with a hint."""
        server = history_refusing_server
        provider = GenericGitProvider(server.repository_url, _configuration(server))
        with pytest.raises(GitError, match='no branch or tag points at') as raised:
            provider.get_file('topology.yml', server.master_sha)
        assert type(raised.value) is GitError
        assert server.master_sha in str(raised.value)
        assert server.repository_url in str(raised.value)

    def test_protocol_v2_serves_the_commit(self, history_v2_git_server):
        """A server speaking protocol v2 serves a commit that no ref points at."""
        provider = GenericGitProvider(
            history_v2_git_server.repository_url, _configuration(history_v2_git_server)
        )
        assert provider.get_file('topology.yml', history_v2_git_server.master_sha) == TOPOLOGY_TEXT


class TestProviderSelection:
    """Tests for the selection of a provider by server."""

    GENERIC_URL = 'https://git.example.org/team/repo.git'

    def _config(self, **overrides) -> CrczpConfiguration:
        return CrczpConfiguration.model_construct(
            git_providers={}, git_generic_servers=['https://git.example.org/'], **overrides
        )

    def test_listed_server_is_generic(self):
        """A server listed in git_generic_servers selects the generic provider."""
        config = self._config()
        assert git_config.get_git_type(self.GENERIC_URL, config) == GitType.GENERIC
        assert isinstance(
            definitions.get_def_provider(self.GENERIC_URL, config), GenericGitProvider
        )

    def test_other_servers_keep_their_type(self):
        """GitLab and GitHub servers are selected as before."""
        config = self._config()
        gitlab_url = 'https://gitlab.com/group/repo.git'
        assert git_config.get_git_type(gitlab_url, config) == GitType.GITLAB
        assert isinstance(definitions.get_def_provider(gitlab_url, config), GitlabProvider)
        assert (
            git_config.get_git_type('https://github.com/group/repo.git', config) == GitType.GITHUB
        )

    def test_server_prefix_does_not_match_longer_host(self):
        """A listed server does not capture another host that starts with the same text."""
        config = self._config()
        assert (
            git_config.get_git_type('https://git.example.org.evil.test/x.git', config)
            == GitType.GITLAB
        )

    def test_configuration_normalizes_trailing_slash(self):
        """A configured server without a trailing slash is stored with one."""
        with open(CONFIG_PATH, encoding='utf-8') as stream:
            text = stream.read()
        text = text.replace(
            '    git_providers:',
            '    git_generic_servers: ["https://git.example.org"]\n    git_providers:',
            1,
        )
        loaded = CrczpServiceConfig.load(text)
        assert loaded.app_config.git_generic_servers == ['https://git.example.org/']
