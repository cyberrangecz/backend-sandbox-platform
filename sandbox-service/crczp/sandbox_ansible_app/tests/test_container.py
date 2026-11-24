"""Tests for the Ansible container wrappers."""

import pytest
import urllib3

from crczp.cloud_commons import CrczpException
from crczp.sandbox_ansible_app.lib.container import DockerContainer, KubernetesContainer
from crczp.sandbox_common_lib import git_config


def test_docker_outputs_rejoin_lines_split_across_chunks(mocker):
    """Test that lines and UTF-8 characters split across log chunks are stored whole."""
    docker_container = mocker.MagicMock()
    docker_container.logs.return_value = [b'line one\n\xc4', b'\x8daj\npart', b'ial']
    mocker.patch.object(DockerContainer, '_run_container', return_value=docker_container)
    store_line = mocker.patch.object(DockerContainer, '_store_line')
    container = DockerContainer(
        'url',
        'rev',
        mocker.MagicMock(),
        'container-name',
        'ssh',
        'inventory',
        'containers',
        'credentials',
    )

    container.get_container_outputs()

    assert [call.args[0] for call in store_line.call_args_list] == ['line one', 'čaj', 'partial']


def test_docker_container_runs_under_the_given_name(mocker):
    """Test that the Docker container is created under the name it is given."""
    docker_client = mocker.MagicMock()
    mocker.patch.object(DockerContainer, 'CLIENT', return_value=docker_client)

    container = DockerContainer(
        'url',
        'rev',
        mocker.MagicMock(),
        'ansible-allocation-7-0fb3160d',
        'ssh',
        'inventory',
        'containers',
        'credentials',
    )

    assert docker_client.containers.run.call_args.kwargs['name'] == 'ansible-allocation-7-0fb3160d'
    assert container.get_container_name() == 'ansible-allocation-7-0fb3160d'


def test_docker_container_gets_the_git_environment(mocker, settings):
    """Test that the Docker container reads Git credentials as git_config sets them up."""
    docker_client = mocker.MagicMock()
    mocker.patch.object(DockerContainer, 'CLIENT', return_value=docker_client)

    DockerContainer(
        'url', 'rev', mocker.MagicMock(), 'name', 'ssh', 'inventory', 'containers', 'credentials'
    )

    run_kwargs = docker_client.containers.run.call_args.kwargs
    assert run_kwargs['environment'] == git_config.runner_git_environment(
        settings.CRCZP_CONFIG, '/app/.git-credentials'
    )
    assert '/app/git-ca-bundle.crt' not in [
        volume['bind'] for volume in run_kwargs['volumes'].values()
    ]


def test_kubernetes_container_gets_the_git_environment(mocker, settings):
    """Test that the Kubernetes container gets exactly the Git environment."""
    mocker.patch.object(KubernetesContainer, '_initialize_kube_config')
    mocker.patch.object(KubernetesContainer, '_run_container')
    container = KubernetesContainer(
        'url', 'rev', mocker.MagicMock(), 'name', 'ssh', 'inventory', 'containers', 'credentials'
    )

    environment = {
        env.name: env.value
        for env in container._create_container().env  # pylint: disable=protected-access
    }

    assert environment == git_config.runner_git_environment(
        settings.CRCZP_CONFIG, '/app/.git-credentials'
    )
    assert all(
        mount.mount_path != '/app/git-ca-bundle.crt'
        for mount in container._create_container().volume_mounts  # pylint: disable=protected-access
    )


def test_docker_container_mounts_the_ca_bundle(mocker, settings):
    """Test that the Docker container mounts the CA bundle and points git at it."""
    docker_client = mocker.MagicMock()
    mocker.patch.object(DockerContainer, 'CLIENT', return_value=docker_client)

    DockerContainer(
        'url',
        'rev',
        mocker.MagicMock(),
        'name',
        'ssh',
        'inventory',
        'containers',
        'credentials',
        ca_bundle_path='/tmp/crczp/run/git-ca-bundle.crt',
    )

    run_kwargs = docker_client.containers.run.call_args.kwargs
    assert run_kwargs['volumes']['/tmp/crczp/run/git-ca-bundle.crt'] == {
        'name': 'git-ca-bundle-path',
        'bind': '/app/git-ca-bundle.crt',
        'mode': 'ro',
    }
    assert run_kwargs['environment'] == git_config.runner_git_environment(
        settings.CRCZP_CONFIG, '/app/.git-credentials', '/app/git-ca-bundle.crt'
    )


def test_kubernetes_container_mounts_the_ca_bundle(mocker, settings):
    """Test that the Kubernetes container mounts the CA bundle from the volume, read-only."""
    mocker.patch.object(KubernetesContainer, '_initialize_kube_config')
    mocker.patch.object(KubernetesContainer, '_run_container')
    volumes_path = settings.CRCZP_CONFIG.ansible_runner_settings.volumes_path
    container = KubernetesContainer(
        'url',
        'rev',
        mocker.MagicMock(),
        'name',
        'ssh',
        'inventory',
        'containers',
        'credentials',
        ca_bundle_path=f'{volumes_path}/run/git-ca-bundle.crt',
    )

    kuber_container = container._create_container()  # pylint: disable=protected-access

    bundle_mounts = [
        mount
        for mount in kuber_container.volume_mounts
        if mount.mount_path == '/app/git-ca-bundle.crt'
    ]
    assert [(mount.sub_path, mount.read_only) for mount in bundle_mounts] == [
        ('run/git-ca-bundle.crt', True)
    ]
    assert {env.name: env.value for env in kuber_container.env} == (
        git_config.runner_git_environment(
            settings.CRCZP_CONFIG, '/app/.git-credentials', '/app/git-ca-bundle.crt'
        )
    )


@pytest.mark.parametrize(
    'transport_error',
    [
        urllib3.exceptions.MaxRetryError(urllib3.connectionpool.ConnectionPool('host'), '/job'),
        urllib3.exceptions.ProtocolError('connection aborted'),
    ],
)
def test_kubernetes_job_deletion_reports_an_unreachable_cluster_as_a_platform_error(
    mocker, transport_error
):
    """A cluster that does not answer surfaces as CrczpException, which cancellation tolerates."""
    mocker.patch.object(KubernetesContainer, '_initialize_kube_config')
    batch_api = mocker.patch.object(KubernetesContainer, 'BATCH_API', create=True)
    batch_api.delete_namespaced_job.side_effect = transport_error

    with pytest.raises(CrczpException):
        KubernetesContainer.delete_container('job-name')
