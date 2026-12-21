"""Tests for the TLS trust handling of the generic git definition provider."""

import ssl
from types import SimpleNamespace

import pytest
import urllib3
import urllib3.connection

from crczp.sandbox_common_lib import exceptions
from crczp.sandbox_definition_app.lib.definition_providers import (
    GenericGitProvider,
    _transport_error,
)


def _config(skip_verification: bool = False, trust_location: str = ''):
    return SimpleNamespace(
        git_skip_ssl_verification=skip_verification, ssl_ca_certificate_verify=trust_location
    )


def test_skipping_verification_disables_certificate_checks(tmp_path):
    manager = GenericGitProvider._pool_manager(_config(True, str(tmp_path)))
    assert manager is not None

    assert manager.connection_pool_kw['cert_reqs'] == 'CERT_NONE'


def test_ca_file_replaces_the_system_store(tmp_path):
    bundle = tmp_path / 'ca.pem'
    bundle.write_text('')

    manager = GenericGitProvider._pool_manager(_config(trust_location=str(bundle)))
    assert manager is not None

    assert manager.connection_pool_kw['cert_reqs'] == 'CERT_REQUIRED'
    assert manager.connection_pool_kw['ca_certs'] == str(bundle)
    assert 'ca_cert_dir' not in manager.connection_pool_kw


def test_ca_directory_is_passed_as_certificate_directory(tmp_path):
    manager = GenericGitProvider._pool_manager(_config(trust_location=str(tmp_path)))
    assert manager is not None

    assert manager.connection_pool_kw['cert_reqs'] == 'CERT_REQUIRED'
    assert manager.connection_pool_kw['ca_cert_dir'] == str(tmp_path)
    assert 'ca_certs' not in manager.connection_pool_kw


def test_without_configured_ca_the_dulwich_default_applies():
    assert GenericGitProvider._pool_manager(_config()) is None


@pytest.mark.parametrize(
    'failure',
    [
        ssl.SSLError('CERTIFICATE_VERIFY_FAILED'),
        urllib3.exceptions.SSLError('handshake failed'),
        urllib3.exceptions.MaxRetryError(
            urllib3.HTTPConnectionPool('example.invalid'),
            'https://git.example',
            urllib3.exceptions.SSLError('bad certificate'),
        ),
        ssl.SSLCertVerificationError('self-signed certificate'),
    ],
)
def test_tls_failure_is_a_plain_git_error_with_a_hint(failure):
    error = _transport_error(failure, 'the refs of https://git.example')

    assert type(error) is exceptions.GitError
    assert 'TLS connection to the git server failed' in str(error)
    assert 'ssl_ca_certificate_verify' in str(error)
    assert 'git_skip_ssl_verification' in str(error)


def test_other_os_error_stays_unavailable():
    error = _transport_error(ConnectionRefusedError('refused'), 'the refs of https://git.example')

    assert type(error) is exceptions.GitUnavailableError


def test_non_tls_retry_failure_stays_unavailable():
    failure = urllib3.exceptions.MaxRetryError(
        urllib3.HTTPConnectionPool('example.invalid'),
        'https://git.example',
        urllib3.exceptions.NewConnectionError(
            urllib3.connection.HTTPConnection('example.invalid'), 'down'
        ),
    )

    assert type(_transport_error(failure, 'x')) is exceptions.GitUnavailableError
