"""Ansible runner utilities for executing playbooks inside Docker/Kubernetes containers."""

import os
import shutil
from dataclasses import dataclass

import structlog
from django.conf import settings
from jinja2 import Environment, FileSystemLoader

from crczp.sandbox_ansible_app.lib.container import (
    BaseContainer,
    DockerContainer,
    KubernetesContainer,
)
from crczp.sandbox_ansible_app.lib.inventory import (
    BaseInventory,
    DefaultAnsibleHostsGroups,
    Inventory,
)
from crczp.sandbox_ansible_app.models import AnsibleStage
from crczp.sandbox_common_lib import exceptions, git_config
from crczp.sandbox_common_lib.crczp_config import CrczpConfiguration
from crczp.sandbox_common_lib.netbird_client import get_client_management_url
from crczp.sandbox_definition_app.lib import definitions
from crczp.sandbox_instance_app.lib import sandboxes, sshconfig
from crczp.sandbox_instance_app.models import (
    Pool,
    Sandbox,
    SandboxAllocationUnit,
    SandboxNetbirdResources,
)
from crczp.topology_definition.models import DockerContainers

LOG = structlog.get_logger()


@dataclass
class DockerVolume:
    """Volume binding configuration for a Docker container."""

    name: str
    bind: str
    mode: str


ANSIBLE_INVENTORY_FILENAME = 'inventory.yml'
MGMT_PRIVATE_KEY_FILENAME = 'pool_mng_key'
MGMT_CERTIFICATE_FILENAME = 'pool_mng_cert'
MGMT_PUBLIC_KEY_FILENAME = 'pool_mng_key.pub'
USER_PUBLIC_KEY_FILENAME = 'user_key.pub'
ANSIBLE_DOCKER_CONTAINER_DIR = 'containers'
TEMPLATES_DIR_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'templates')
DOCKER_COMPOSE_TEMPLATE = 'docker-compose.j2'
DOCKERFILE_TEMPLATE = 'Dockerfile.j2'
GIT_CREDENTIALS_FILENAME = '.git-credentials'
GIT_CA_BUNDLE_FILENAME = 'git-ca-bundle.crt'


def _role_user_public_key_filename(role: str) -> str:
    """Filename of a declared role's public-key file alongside USER_PUBLIC_KEY_FILENAME."""
    return f'user_key_{role}.pub'


class AnsibleRunner:  # pylint: disable=too-many-instance-attributes
    """
    Represents Docker container environment for executing Ansible.
    """

    DOCKER_NETWORK = settings.CRCZP_CONFIG.ansible_docker_network
    ANSIBLE_DOCKER_SSH_DIR = DockerVolume(name='ansible-ssh-dir', bind='/root/.ssh', mode='rw')
    ANSIBLE_DOCKER_INVENTORY_PATH = DockerVolume(
        name='ansible-inventory-path', bind='/app/inventory.yml', mode='ro'
    )
    ANSIBLE_DOCKER_CONTAINER_PATH = DockerVolume(
        name='docker-containers-path', bind='/root/containers', mode='rw'
    )
    GIT_CREDENTIALS_PATH = DockerVolume(
        name='git-credentials-path', bind='/app/.git-credentials', mode='ro'
    )

    def __init__(self, directory_path: str):
        self.directory_path = directory_path
        self.ssh_directory = os.path.join(self.directory_path, 'ssh')
        self.inventory_path = os.path.join(self.directory_path, ANSIBLE_INVENTORY_FILENAME)
        self.containers_path = os.path.join(self.directory_path, ANSIBLE_DOCKER_CONTAINER_DIR)
        self.git_credentials = os.path.join(self.directory_path, GIT_CREDENTIALS_FILENAME)
        self.git_ca_bundle = os.path.join(self.directory_path, GIT_CA_BUNDLE_FILENAME)

        self.container_mgmt_private_key = self.container_ssh_path(MGMT_PRIVATE_KEY_FILENAME)
        self.container_proxy_private_key = self.container_ssh_path(
            settings.CRCZP_CONFIG.proxy_jump_to_man.IdentityFile
        )

        if settings.CRCZP_CONFIG.ansible_runner_settings.backend == 'kubernetes':
            self.container_manager: type[BaseContainer] = KubernetesContainer
        else:
            self.container_manager = DockerContainer
        # Renders a Dockerfile and a docker-compose file, not HTML.
        self.template_environment = Environment(  # noqa: S701
            loader=FileSystemLoader(TEMPLATES_DIR_PATH)
        )

    def run_ansible_playbook(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, url: str, rev: str, stage: AnsibleStage, container_name: str, cleanup: bool = False
    ) -> BaseContainer:
        """
        Run Ansible playbook in a container of the given name.
        """
        return self.container_manager(
            url,
            rev,
            stage,
            container_name,
            self.ssh_directory,
            self.inventory_path,
            self.containers_path,
            self.git_credentials,
            cleanup,
            ca_bundle_path=self.git_ca_bundle if os.path.isfile(self.git_ca_bundle) else None,
        )

    def delete_container(self, container_name: str) -> None:
        """
        Delete container with given container name.
        """
        self.container_manager.delete_container(container_name)

    def _prepare_ssh_dir(self) -> None:
        """
        Create SSH directory with private key for communication with Proxy Jump.
        """
        self.make_dir(self.ssh_directory)
        shutil.copy(settings.CRCZP_CONFIG.proxy_jump_to_man.IdentityFile, self.ssh_directory)

    def _prepare_container_directory(self) -> None:
        """Create the containers directory for Docker compose files."""
        self.make_dir(self.containers_path)

    @staticmethod
    def make_dir(dir_path: str) -> None:
        """
        Create directory with missing subdirectories or just make sure it exist.
        """
        os.makedirs(dir_path, exist_ok=True)

    @staticmethod
    def save_file(file_path: str, data: str) -> None:
        """
        Save data to the file.
        """
        with open(file_path, 'w', encoding='utf-8') as file:
            file.write(data)

    def host_ssh_path(self, filename: str) -> str:
        """
        Compose absolute path to file in SSH directory volume.
        """
        return os.path.join(self.ssh_directory, os.path.basename(filename))

    def container_ssh_path(self, filename: str) -> str:
        """
        Compose absolute path to file in SSH directory in the container.
        """
        return os.path.join(self.ANSIBLE_DOCKER_SSH_DIR.bind, os.path.basename(filename))

    def prepare_git_credentials(self, config: CrczpConfiguration) -> None:
        """Generate and save Git credentials file for private repository access."""
        return self.save_file(self.git_credentials, git_config.runner_git_credentials(config))

    def prepare_git_ca_bundle(self, config: CrczpConfiguration) -> None:
        """Copy the ssl_ca_certificate_verify file for the runner's git, if it is a file."""
        if os.path.isfile(config.ssl_ca_certificate_verify):
            shutil.copyfile(config.ssl_ca_certificate_verify, self.git_ca_bundle)


class AllocationAnsibleRunner(AnsibleRunner):
    """
    Represents Docker container environment for executing Ansible during allocation stage.
    """

    # Note: private keys are copied into the container for Ansible SSH access
    def prepare_ssh_dir(self, pool: Pool, sandbox: Sandbox) -> None:
        """
        Prepare files for SSH communication that will be bind to Docker container.
        """
        self._prepare_ssh_dir()
        self.save_file(self.host_ssh_path(USER_PUBLIC_KEY_FILENAME), sandbox.public_user_key)
        for role_keypair in sandbox.role_keypairs.all():
            self.save_file(
                self.host_ssh_path(_role_user_public_key_filename(role_keypair.role)),
                role_keypair.public_key,
            )
        self.save_file(self.host_ssh_path(MGMT_PUBLIC_KEY_FILENAME), pool.public_management_key)
        self.save_file(self.host_ssh_path(MGMT_PRIVATE_KEY_FILENAME), pool.private_management_key)
        self.save_file(self.host_ssh_path(MGMT_CERTIFICATE_FILENAME), pool.management_certificate)

        ans_ssh_config = sandboxes.get_ansible_sshconfig(
            sandbox, self.container_mgmt_private_key, self.container_proxy_private_key
        )
        self.save_file(self.host_ssh_path('config'), str(ans_ssh_config))

    def prepare_inventory_file(self, sandbox: Sandbox) -> None:
        """
        Prepare and save Ansible inventory file that will be bind to Docker container.
        """
        inventory_object = self.create_inventory(sandbox)
        self.save_file(self.inventory_path, inventory_object.serialize())

    def _container_path(self, *segments: str) -> str:
        """Join segments of a containers.yml onto the containers directory.

        The segments come from the definition repository, so a `..` or an absolute path
        in them must not lead outside the containers directory.

        :raises ValidationError: The resulting path is outside the containers directory.
        """
        base = os.path.realpath(self.containers_path)
        path = os.path.realpath(os.path.join(base, *segments))
        if path != base and not path.startswith(base + os.sep):
            raise exceptions.ValidationError(
                f'Container path {os.path.join(*segments)!r} leads outside the containers '
                'directory.'
            )
        return path

    def _generate_docker_composes(self, containers: DockerContainers) -> None:
        """Generate docker-compose files for each host in the topology."""
        parsed_docker_hosts = []
        for container_mapping in containers.container_mappings:
            if container_mapping.host not in parsed_docker_hosts:
                containers_host_path = self._container_path(container_mapping.host)
                self.make_dir(containers_host_path)
                current_container_mappings = [
                    mapping
                    for mapping in containers.container_mappings
                    if mapping.host == container_mapping.host
                ]
                try:
                    template = self.template_environment.get_template(DOCKER_COMPOSE_TEMPLATE)
                    docker_compose = template.render(
                        container_mappings=current_container_mappings,
                        containers=containers.containers,
                    )
                    docker_compose_path = os.path.join(containers_host_path, 'docker-compose.yml')
                    self.save_file(docker_compose_path, docker_compose)
                except Exception as e:
                    raise exceptions.ApiException(
                        'Error while generating docker-compose template: ', e
                    ) from e
                parsed_docker_hosts.append(container_mapping.host)

    def _generate_dockerfiles(self, sandbox: Sandbox) -> None:
        """Generate Dockerfiles for each container in the topology."""
        top_ins = sandboxes.get_topology_instance(sandbox)
        containers = top_ins.containers
        if not containers:
            return
        for container_mapping in containers.container_mappings:
            host_container_path = self._container_path(
                container_mapping.host, container_mapping.container
            )
            self.make_dir(host_container_path)
            container_definition = [
                cont for cont in containers.containers if cont.name == container_mapping.container
            ][0]
            if container_definition.image:
                try:
                    template = self.template_environment.get_template(DOCKERFILE_TEMPLATE)
                    dockerfile = template.render(container_definition=container_definition)
                except Exception as e:
                    raise exceptions.ApiException(
                        'Error while generating dockerfile from template: ', e
                    ) from e
            else:
                dockerfile_path = container_definition.dockerfile
                url = sandbox.allocation_unit.pool.definition.url
                rev = sandbox.allocation_unit.pool.rev_sha
                dockerfile = definitions.get_dockerfile(
                    url, rev, settings.CRCZP_CONFIG, dockerfile_path
                )
            self.save_file(os.path.join(host_container_path, 'Dockerfile'), dockerfile)

    def prepare_containers_directory(self, sandbox: Sandbox) -> None:
        """Create and populate the containers directory if the topology has containers."""
        top_ins = sandboxes.get_topology_instance(sandbox)
        containers = top_ins.containers
        if containers:
            self._prepare_container_directory()
            self._generate_docker_composes(containers)
            self._generate_dockerfiles(sandbox)

    def create_inventory(self, sandbox: Sandbox) -> Inventory:
        """
        Return Ansible inventory file.
        """
        mgmt_public_certificate = self.container_ssh_path(MGMT_CERTIFICATE_FILENAME)
        mgmt_public_key = self.container_ssh_path(MGMT_PUBLIC_KEY_FILENAME)
        user_public_key = self.container_ssh_path(USER_PUBLIC_KEY_FILENAME)
        user_public_keys_by_role = {
            role_keypair.role: self.container_ssh_path(
                _role_user_public_key_filename(role_keypair.role)
            )
            for role_keypair in sandbox.role_keypairs.all()
        }
        top_ins = sandboxes.get_topology_instance(sandbox)
        sau = sandbox.allocation_unit
        sas = sau.allocation_request.stackallocationstage
        if not hasattr(sas, 'terraformstack'):
            raise exceptions.ApiException(
                f'The SandboxAllocationUnit ID={sas.id} does not have any TerraformStack instance.'
            )
        terraformstack = sas.terraformstack
        extra_vars = {
            'global_sandbox_allocation_unit_id': sau.id,
            'global_sandbox_id': sau.sandbox.id,
            'global_openstack_stack_id': terraformstack.stack_id,
            'global_pool_id': sau.pool.id,
            'global_head_ip': settings.CRCZP_CONFIG.head_host,
            'global_syslog_destination_port': settings.CRCZP_CONFIG.syslog_destination_port,
        }
        extra_vars['global_netbird_management_url'] = get_client_management_url()

        inventory = Inventory(
            sau.pool.get_pool_prefix(),
            sau.get_stack_name(),
            top_ins,
            self.container_mgmt_private_key,
            mgmt_public_certificate,
            mgmt_public_key,
            user_public_key,
            extra_vars,
            user_public_keys_by_role,
        )

        # Attach each entrypoint's NetBird setup key as a host variable on the
        # vpn_entrypoints group. Group membership itself is built from the
        # topology definition by the inventory group builder; the setup key is
        # runtime state that only exists once the entrypoint has been provisioned.
        vpn_group = inventory.get_group(DefaultAnsibleHostsGroups.VPN_ENTRYPOINTS.value)
        if vpn_group:
            for nbr in SandboxNetbirdResources.objects.filter(sandbox=sau.sandbox):
                if nbr.host_setup_key_value and nbr.entrypoint_host_name in vpn_group.hosts:
                    vpn_group.hosts_vars[nbr.entrypoint_host_name] = {
                        'netbird_setup_key': nbr.host_setup_key_value,
                    }

        return inventory


class CleanupAnsibleRunner(AnsibleRunner):
    """
    Represents Docker container environment for executing Ansible during allocation stage.
    """

    def prepare_inventory_file(self, allocation_unit: SandboxAllocationUnit) -> None:
        """
        Prepare and save Ansible inventory file that will be bind to Docker container.
        """
        inventory_object = BaseInventory(
            allocation_unit.pool.get_pool_prefix(), allocation_unit.get_stack_name()
        )
        inventory_object.add_variables(
            global_sandbox_allocation_unit_id=allocation_unit.id,
            global_pool_id=allocation_unit.pool.id,
        )

        self.save_file(self.inventory_path, inventory_object.serialize())

    def prepare_ssh_dir(self, pool: Pool) -> None:
        """
        Prepare files for SSH communication that will be bind to Docker container.
        """
        self._prepare_ssh_dir()
        self.save_file(self.host_ssh_path(MGMT_PRIVATE_KEY_FILENAME), pool.private_management_key)

        proxy_jump = settings.CRCZP_CONFIG.proxy_jump_to_man
        ans_ssh_config = sshconfig.CrczpAnsibleCleanupSSHConfig(
            proxy_jump.Host, proxy_jump.User, self.container_proxy_private_key
        )
        self.save_file(self.host_ssh_path('config'), str(ans_ssh_config))
