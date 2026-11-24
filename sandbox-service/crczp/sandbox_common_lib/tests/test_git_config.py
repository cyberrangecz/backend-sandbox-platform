"""Tests for the Git server resolution and the Git credentials of definition repositories."""

import datetime
import http.server
import ipaddress
import os
import shutil
import ssl
import subprocess  # noqa: S404  # runs git with an argument list, never through a shell
import threading
from pathlib import Path
from typing import NamedTuple

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from crczp.sandbox_common_lib import exceptions, git_config
from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration
from crczp.sandbox_definition_app.lib.definition_providers import GitlabProvider

UNPARSEABLE_URLS = ['abc', '', 'https://gitlab.com', 'https:///project.git']

PROVIDERS = {
    'https://github.com/': 'host-token',
    'https://github.com/org-a/': 'org-a-token',
    'https://github.com/org-b/team/': 'team-token',
    'https://github.com/org-b/': 'org-b-token',
    'https://gitlab.com/': 'gitlab-token',
}


def _config(
    providers: dict[str, str], git_user: str = 'git', skip_ssl_verification: bool = False
) -> CrczpConfiguration:
    return CrczpConfiguration.model_construct(
        git_user=git_user,
        git_providers=providers,
        git_skip_ssl_verification=skip_ssl_verification,
    )


def _git_settings(environment: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (environment[f'GIT_CONFIG_KEY_{index}'], environment[f'GIT_CONFIG_VALUE_{index}'])
        for index in range(int(environment['GIT_CONFIG_COUNT']))
    ]


class TestGetRestServer:
    """Extraction of the Git server base from a repository URL."""

    @pytest.mark.parametrize(
        ('url', 'expected_server'),
        [
            ('https://gitlab.com/crczp/project.git', 'https://gitlab.com/'),
            ('https://git.example.org:8443/project.git', 'https://git.example.org:8443/'),
        ],
    )
    def test_server_is_taken_from_url(self, url, expected_server):
        """The scheme and host (with port) up to the first slash form the server."""
        assert git_config.get_rest_server(url) == expected_server

    @pytest.mark.parametrize('url', UNPARSEABLE_URLS)
    def test_unparseable_url_raises_git_error(self, url):
        """A URL without a server followed by a path raises GitError, not ValueError."""
        with pytest.raises(exceptions.GitError, match='Cannot determine the Git server'):
            git_config.get_rest_server(url)

    @pytest.mark.parametrize('url', UNPARSEABLE_URLS)
    def test_provider_rejects_unparseable_url_with_git_error(self, url):
        """Creating a provider for an unparseable URL raises GitError."""
        with pytest.raises(exceptions.GitError):
            GitlabProvider(url, CrczpConfiguration.model_construct())


class TestGetGitToken:
    """Selection of the token for a repository URL."""

    @pytest.mark.parametrize(
        ('url', 'expected_token'),
        [
            ('https://github.com/org-a/repo.git', 'org-a-token'),
            ('https://github.com/org-b/team/repo.git', 'team-token'),
            ('https://github.com/org-b/other.git', 'org-b-token'),
            ('https://github.com/org-ab/repo.git', 'host-token'),
            ('https://gitlab.com/group/repo.git', 'gitlab-token'),
        ],
    )
    def test_longest_matching_prefix_wins(self, url, expected_token):
        """An organization or group token wins over the host-wide one, on whole path parts."""
        assert git_config.get_git_token(url, _config(PROVIDERS)) == expected_token

    def test_path_compares_case_sensitively(self):
        """Paths compare as git compares them, so the runner clones with the same token."""
        assert git_config.get_git_token('https://github.com/Org-A/r.git', _config(PROVIDERS)) == (
            'host-token'
        )

    @pytest.mark.parametrize(
        'url', ['https://example.org/group/repo.git', 'http://github.com/org-a/repo.git']
    )
    def test_no_token_for_unknown_server(self, url):
        """A server or scheme without a key has no token."""
        assert git_config.get_git_token(url, _config(PROVIDERS)) is None

    @pytest.mark.parametrize(
        'url', ['https://GitHub.com/org-a/repo.git', 'https://user@github.com/org-a/repo.git']
    )
    def test_no_token_for_a_url_git_does_not_match(self, url):
        """git matches neither another host case nor a URL with a username, so neither do we."""
        assert git_config.get_git_token(url, _config(PROVIDERS)) is None

    def test_organization_token_without_host_token(self):
        """Without a host-wide token, other organizations on the host get none."""
        config = _config({'https://github.com/org-a/': 'org-a-token'})

        assert git_config.get_git_token('https://github.com/org-a/r.git', config) == 'org-a-token'
        assert git_config.get_git_token('https://github.com/org-c/r.git', config) is None


class TestRunnerGitCredentials:
    """The credential-store file and GIT_CONFIG_* variables of the Ansible runner."""

    def test_one_line_per_token_with_its_username(self):
        """Host-wide tokens use git_user, each organization token a username of its own."""
        assert git_config.runner_git_credentials(_config(PROVIDERS)) == (
            'https://git:host-token@github.com\n'
            'https://git-1:org-a-token@github.com\n'
            'https://git-2:team-token@github.com\n'
            'https://git-3:org-b-token@github.com\n'
            'https://git:gitlab-token@gitlab.com\n'
        )

    def test_line_keeps_scheme_and_port_and_quotes_the_token(self):
        """The URL scheme and port are kept, and the token is percent-encoded."""
        config = _config({'http://git.example.org:3000/': 'a/b@c:d'})

        assert git_config.runner_git_credentials(config) == (
            'http://git:a%2Fb%40c%3Ad@git.example.org:3000\n'
        )

    def test_empty_token_has_no_line(self):
        """A key with an empty token gives no credential."""
        assert git_config.runner_git_credentials(_config({'https://github.com/': ''})) == ''

    def test_environment_without_organizations_sets_tls_and_the_helper(self):
        """Host-wide tokens need no usernames: only TLS verification and the read-only helper."""
        environment = git_config.runner_git_environment(
            _config({'https://github.com/': 'token'}), '/app/.git-credentials'
        )

        assert environment == {
            'GIT_CONFIG_COUNT': '3',
            'GIT_CONFIG_KEY_0': 'http.sslVerify',
            'GIT_CONFIG_VALUE_0': 'true',
            'GIT_CONFIG_KEY_1': 'credential.helper',
            'GIT_CONFIG_VALUE_1': '',
            'GIT_CONFIG_KEY_2': 'credential.helper',
            'GIT_CONFIG_VALUE_2': (
                '!f() { case "$1" in get) exec git credential-store '
                '--file=/app/.git-credentials get;; esac; }; f'
            ),
        }

    @pytest.mark.parametrize(('skip', 'ssl_verify'), [(False, 'true'), (True, 'false')])
    def test_environment_sets_tls_verification_through_git_config(self, skip, ssl_verify):
        """http.sslVerify follows git_skip_ssl_verification."""
        environment = git_config.runner_git_environment(
            _config(PROVIDERS, skip_ssl_verification=skip), '/creds'
        )

        assert ('http.sslVerify', ssl_verify) in _git_settings(environment)

    def test_environment_points_git_at_the_ca_bundle_only_when_given(self):
        """http.sslCAInfo is set for a mounted CA bundle; without one git keeps its own CAs."""
        with_bundle = git_config.runner_git_environment(_config(PROVIDERS), '/creds', '/ca.crt')
        without_bundle = git_config.runner_git_environment(_config(PROVIDERS), '/creds')

        assert ('http.sslCAInfo', '/ca.crt') in _git_settings(with_bundle)
        assert 'http.sslCAInfo' not in [key for key, _value in _git_settings(without_bundle)]

    def test_environment_sets_a_username_per_organization_and_host(self):
        """Each host with organizations and each organization URL, groups before subgroups."""
        environment = git_config.runner_git_environment(_config(PROVIDERS), '/creds')

        entries = [entry for entry in _git_settings(environment) if entry[0].endswith('.username')]
        assert entries == [
            ('credential.https://github.com.username', 'git'),
            ('credential.https://github.com/org-a.username', 'git-1'),
            ('credential.https://github.com/org-b.username', 'git-3'),
            ('credential.https://github.com/org-b/team.username', 'git-2'),
        ]


@pytest.mark.skipif(shutil.which('git') is None, reason='needs the git executable')
class TestRunnerGitCredentialsWithGit:
    """The runner's credentials, read by git as configured in the runner's entrypoint."""

    @pytest.fixture
    def git_credential(self, tmp_path):
        """Return a function running `git credential <action>` like the runner's git."""
        config = _config(PROVIDERS)
        credentials = tmp_path / '.git-credentials'
        credentials.write_text(git_config.runner_git_credentials(config), encoding='utf-8')
        global_config = tmp_path / 'gitconfig'
        global_config.write_text(
            f'[credential]\n\thelper = store --file={credentials}\n', encoding='utf-8'
        )
        environment = {
            'PATH': os.environ.get('PATH', ''),
            'HOME': str(tmp_path),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': str(global_config),
            'GIT_TERMINAL_PROMPT': '0',
            **git_config.runner_git_environment(config, str(credentials)),
        }

        def run(action: str, description: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(  # noqa: S603  # fixed git command on test input
                [shutil.which('git') or 'git', 'credential', action],
                input=f'{description}\n\n',
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

        return run

    @pytest.mark.parametrize(
        ('url', 'expected_token'),
        [
            ('https://github.com/org-a/repo.git', 'org-a-token'),
            ('https://github.com/org-b/team/repo.git', 'team-token'),
            ('https://github.com/org-b/other.git', 'org-b-token'),
            ('https://github.com/org-ab/repo.git', 'host-token'),
            ('https://gitlab.com/group/repo.git', 'gitlab-token'),
        ],
    )
    def test_git_picks_the_token_get_git_token_picks(self, git_credential, url, expected_token):
        """git and get_git_token agree on the token of every repository."""
        filled = git_credential('fill', f'url={url}')

        assert f'password={expected_token}\n' in filled.stdout, filled.stderr
        assert git_config.get_git_token(url, _config(PROVIDERS)) == expected_token

    @pytest.mark.parametrize('action', ['approve', 'reject'])
    def test_git_leaves_the_credentials_file_alone(self, git_credential, tmp_path, action):
        """After a login git does not rewrite the file, which fails on the runner's mount."""
        credentials = tmp_path / '.git-credentials'
        before = credentials.read_text(encoding='utf-8')
        inode = credentials.stat().st_ino

        result = git_credential(
            action, 'url=https://github.com/org-a/repo.git\nusername=git-1\npassword=org-a-token'
        )

        assert (result.returncode, result.stderr) == (0, '')
        assert credentials.read_text(encoding='utf-8') == before
        assert credentials.stat().st_ino == inode


class _GitServer(NamedTuple):
    url: str
    requested: list[str]
    certificate: Path


def _self_signed_certificate(directory: Path) -> tuple[Path, Path]:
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
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),
            critical=False,
        )
        # Not a CA: a bundle trusts it directly, as it trusts a self-signed head certificate.
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_path = directory / 'certificate.pem'
    key_path = directory / 'key.pem'
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certificate_path, key_path


def _git_ls_remote(
    url: str, config: CrczpConfiguration, home: Path, ca_bundle: Path | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {
        'PATH': os.environ.get('PATH', ''),
        'HOME': str(home),
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0',
        **git_config.runner_git_environment(
            config, str(home / '.git-credentials'), str(ca_bundle) if ca_bundle else None
        ),
    }
    return subprocess.run(  # noqa: S603  # fixed git command on test input
        [shutil.which('git') or 'git', 'ls-remote', url],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.skipif(shutil.which('git') is None, reason='needs the git executable')
class TestRunnerTlsVerificationWithGit:
    """The runner's git against a Git server with a self-signed certificate."""

    @pytest.fixture
    def git_server(self, tmp_path):
        """Serve HTTPS with a self-signed certificate, recording the paths requested."""
        certificate_path, key_path = _self_signed_certificate(tmp_path)
        requested: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # pylint: disable=invalid-name
                """Record the request and answer that there is no such repository."""
                requested.append(self.path)
                self.send_error(404)

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate_path, key_path)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield _GitServer(f'https://127.0.0.1:{server.server_port}', requested, certificate_path)
        server.shutdown()
        server.server_close()

    def test_git_verifies_the_certificate_by_default(self, git_server, tmp_path):
        """The TLS handshake fails, so git sends the server no request."""
        result = _git_ls_remote(f'{git_server.url}/org/repo.git', _config({}), tmp_path)

        assert result.returncode != 0
        assert git_server.requested == []

    def test_git_skips_verification_when_configured(self, git_server, tmp_path):
        """With git_skip_ssl_verification, git accepts the certificate and asks for the repo."""
        result = _git_ls_remote(
            f'{git_server.url}/org/repo.git', _config({}, skip_ssl_verification=True), tmp_path
        )

        assert git_server.requested, result.stderr
        assert git_server.requested[0].partition('?')[0] == '/org/repo.git/info/refs'

    def test_git_trusts_the_certificate_in_the_ca_bundle(self, git_server, tmp_path):
        """With the server's certificate in the bundle, git verifies it and asks for the repo."""
        result = _git_ls_remote(
            f'{git_server.url}/org/repo.git',
            _config({}),
            tmp_path,
            ca_bundle=git_server.certificate,
        )

        assert git_server.requested, result.stderr
        assert git_server.requested[0].partition('?')[0] == '/org/repo.git/info/refs'
