"""Tests that building sandbox topologies for trainees makes no GitHub call once cached."""

import base64

import pytest
from django.conf import settings
from django.core.cache import caches
from github import UnknownObjectException

from crczp.cloud_commons import UNIVERSAL_ROLES
from crczp.sandbox_common_lib.crczp_config import TopologyCacheMode
from crczp.sandbox_instance_app.lib import sandboxes
from crczp.sandbox_instance_app.models import Sandbox, SandboxAllocationUnit
from crczp.sandbox_instance_app.tests.conftest import data_path_join

pytestmark = pytest.mark.django_db

GITHUB_URL = 'https://github.com/org/repo.git'
FULL_COMMIT_ID = 'a' * 40


class TestTopologyBuildGitCalls:
    """Opening a sandbox of a cached definition does not touch the GitHub API."""

    @pytest.fixture(autouse=True)
    def isolated_caches(self):
        """Empty the process-global caches around each test."""
        caches['topology_cache'].clear()
        caches['default'].clear()
        yield
        caches['topology_cache'].clear()
        caches['default'].clear()

    @pytest.fixture
    def github_client(self, mocker):
        """The patched PyGithub client serving the definition and no containers file."""
        github = mocker.patch('crczp.sandbox_definition_app.lib.definition_providers.Github')
        with open(data_path_join('definition.yml'), 'rb') as definition_file:
            definition_content = base64.b64encode(definition_file.read()).decode()

        def get_contents(path, ref):
            if path != 'topology.yml':
                raise UnknownObjectException(404, {})
            return mocker.MagicMock(content=definition_content)

        repository = github.return_value.get_repo.return_value
        repository.get_contents.side_effect = get_contents
        repository.get_commit.return_value.sha = FULL_COMMIT_ID
        return github

    @pytest.fixture
    def terraform_client(self, mocker, get_terraform_client, image, top_ins):
        """The patched terraform client, knowing the flavors and images of the definition."""
        get_terraform_client.get_enriched_topology_instance.return_value = top_ins
        mocker.patch(
            'crczp.sandbox_definition_app.lib.definitions.list_images', return_value=[image]
        )
        return get_terraform_client

    @pytest.fixture
    def other_sandbox(self, sandbox, created_by):
        """A second sandbox of the pool of the sandbox fixture."""
        unit = SandboxAllocationUnit.objects.create(
            pool=sandbox.allocation_unit.pool, created_by=created_by
        )
        return Sandbox.objects.create(
            id=unit.id,
            allocation_unit=unit,
            private_user_key='private-key',
            public_user_key='public-key',
            ready=True,
        )

    @staticmethod
    def count_github_calls(github) -> int:
        """Count every call made on the client instance and on the objects it returned."""
        return len(github.return_value.mock_calls)

    @pytest.mark.parametrize(
        ('mode', 'revision'),
        [(TopologyCacheMode.AGGRESSIVE, 'main'), (TopologyCacheMode.FRESH, FULL_COMMIT_ID)],
    )
    def test_second_sandbox_of_pool_makes_no_github_call(
        self,
        mocker,
        github_client,
        terraform_client,
        sandbox,
        other_sandbox,
        mode,
        revision,
    ):
        pool = sandbox.allocation_unit.pool
        pool.definition.url = GITHUB_URL
        pool.definition.save()
        pool.rev_sha = revision
        pool.save()
        mocker.patch.object(settings.CRCZP_CONFIG, 'topology_cache_mode', mode)

        sandboxes.get_sandbox_topology(sandbox, UNIVERSAL_ROLES)
        calls_after_first_build = self.count_github_calls(github_client)
        assert calls_after_first_build > 0
        sandboxes.get_sandbox_topology(other_sandbox, UNIVERSAL_ROLES)

        assert terraform_client.get_enriched_topology_instance.call_count == 2
        assert self.count_github_calls(github_client) == calls_after_first_build
