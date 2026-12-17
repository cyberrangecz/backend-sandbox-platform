"""Git configuration utilities for the sandbox service."""

import shlex
from typing import NamedTuple
from urllib.parse import quote, urlsplit

from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration, GitType
from crczp.sandbox_common_lib.exceptions import GitError


class _RunnerCredential(NamedTuple):
    provider_url: str
    username: str
    token: str


def get_rest_server(url: str) -> str:
    """
    Takes a https url, for example sandbox definition clone url,
    and returns the base of the url, f.e. https://gitlab.com/.

    :raise: GitError if the url holds no server followed by a path
    """
    git_server = url.replace('https://', '')
    slash_index = git_server.find('/')
    if slash_index <= 0:
        raise GitError(
            f'Cannot determine the Git server from the URL: {url}. '
            'Expected a server followed by a repository path, '
            'f.e. https://example.gitlab.com/[url path].git'
        )
    return f'https://{git_server[:slash_index]}/'


def get_git_token(url: str, config: CrczpConfiguration) -> str | None:
    """
    Return the token of the longest git_providers key the repository URL starts with.

    The URL is compared as written, as git compares it when the Ansible runner picks its
    credential, so both use the same token.
    """
    parts = urlsplit(url)
    target = f'{parts.scheme}://{parts.netloc}{parts.path.rstrip("/")}/'
    matches = [prefix for prefix in config.git_providers if target.startswith(prefix)]
    return config.git_providers[max(matches, key=len)] if matches else None


def get_git_type(url: str, config: CrczpConfiguration) -> GitType:
    """
    Takes a git server url or a repository url on it.
    Returns the git type: GENERIC for a server listed in git_generic_servers, else
    GITHUB for a github host and GITLAB for any other.
    """
    if any(url.startswith(server) for server in config.git_generic_servers):
        return GitType.GENERIC
    if 'github.' in url:
        return GitType.GITHUB
    return GitType.GITLAB


def _is_host_wide(provider_url: str) -> bool:
    return not urlsplit(provider_url).path.strip('/')


def _runner_credentials(config: CrczpConfiguration) -> list[_RunnerCredential]:
    """
    The git_providers entries with the username the runner's git looks each token up by.

    Host-wide tokens use git_user. Each organization or group token gets a username of its
    own: that is how git tells several tokens for one host apart in one credentials file.
    """
    return [
        _RunnerCredential(
            provider_url,
            config.git_user if _is_host_wide(provider_url) else f'{config.git_user}-{index}',
            token,
        )
        for index, (provider_url, token) in enumerate(config.git_providers.items())
    ]


def runner_git_credentials(config: CrczpConfiguration) -> str:
    """The content of the Ansible runner's git credential-store file."""
    lines = []
    for credential in _runner_credentials(config):
        if not credential.token:
            continue
        parts = urlsplit(credential.provider_url)
        user = quote(credential.username, safe='')
        token = quote(credential.token, safe='')
        lines.append(f'{parts.scheme}://{user}:{token}@{parts.netloc}\n')
    return ''.join(lines)


def runner_git_environment(
    config: CrczpConfiguration, credentials_path: str, ca_bundle_path: str | None = None
) -> dict[str, str]:
    """
    Git settings for the Ansible runner, as GIT_CONFIG_* environment variables.

    The credential helper only reads credentials_path, as the mounted file cannot be rewritten.
    Each organization or group URL selects its token by username. http.sslVerify follows
    git_skip_ssl_verification; a given ca_bundle_path is trusted too.
    """
    read_only_helper = (
        '!f() { case "$1" in get) exec git credential-store '
        f'--file={shlex.quote(credentials_path)} get;; esac; }}; f'
    )
    entries = [('http.sslVerify', 'false' if config.git_skip_ssl_verification else 'true')]
    if ca_bundle_path:
        entries.append(('http.sslCAInfo', ca_bundle_path))
    entries += [('credential.helper', ''), ('credential.helper', read_only_helper)]

    # git applies every matching credential.<url>.username and the last one wins, so a group
    # goes before its subgroups and the longest key wins, as in get_git_token.
    org_credentials = sorted(
        (
            credential
            for credential in _runner_credentials(config)
            if not _is_host_wide(credential.provider_url)
        ),
        key=lambda credential: len(credential.provider_url),
    )
    # Unmatched paths on a host with organization tokens get only the host-wide token.
    hosts = dict.fromkeys(
        f'{parts.scheme}://{parts.netloc}'
        for parts in (urlsplit(credential.provider_url) for credential in org_credentials)
    )
    entries += [(f'credential.{host}.username', config.git_user) for host in hosts]
    entries += [
        (f'credential.{credential.provider_url.rstrip("/")}.username', credential.username)
        for credential in org_credentials
    ]

    environment = {'GIT_CONFIG_COUNT': str(len(entries))}
    for index, (key, value) in enumerate(entries):
        environment[f'GIT_CONFIG_KEY_{index}'] = key
        environment[f'GIT_CONFIG_VALUE_{index}'] = value
    return environment
