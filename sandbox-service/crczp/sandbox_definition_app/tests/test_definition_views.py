"""Tests for the sandbox definition list and detail endpoints."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from github import UnknownObjectException
from rest_framework import status
from rest_framework.test import APIClient

from crczp.sandbox_common_lib.exceptions import GitNotFoundError, GitUnavailableError
from crczp.sandbox_definition_app.models import Definition
from crczp.sandbox_instance_app.models import Pool

pytestmark = pytest.mark.django_db


def make_pool(definition, created_by, uuid, hidden=False):
    """Create a pool using the given definition."""
    return Pool.objects.create(
        definition=definition,
        max_size=1,
        private_management_key='-----RSA PRIVATE KEY-----',
        public_management_key='ssh-rsa',
        uuid=uuid,
        created_by=created_by,
        hidden=hidden,
    )


@pytest.fixture
def definition(created_by):
    """A definition no pool uses."""
    return Definition.objects.create(name='def', url='url', rev='rev', created_by=created_by)


class TestPoolCount:
    """The definition answers carry the number of pools using the definition."""

    def test_detail_counts_zero_one_and_several_pools(self, definition, created_by):
        url = reverse('definition-detail', kwargs={'definition_id': definition.id})
        counts = []
        for index in range(3):
            counts.append(APIClient().get(url).data['pool_count'])
            make_pool(definition, created_by, f'uuid-{index}')

        assert counts == [0, 1, 2]
        assert APIClient().get(url).data['pool_count'] == 3

    def test_list_counts_each_definition_separately(self, definition, created_by):
        other = Definition.objects.create(name='o', url='u2', rev='r', created_by=created_by)
        idle = Definition.objects.create(name='idle', url='u3', rev='r', created_by=created_by)
        make_pool(other, created_by, 'a')
        make_pool(other, created_by, 'b')
        make_pool(definition, created_by, 'c')

        results = APIClient().get(reverse('definition-list')).data['results']

        counts = {item['id']: item['pool_count'] for item in results}
        assert [counts[definition.id], counts[other.id], counts[idle.id]] == [1, 2, 0]

    def test_hidden_pools_are_counted_apart_and_stay_in_the_pool_count(
        self, definition, created_by
    ):
        other = Definition.objects.create(name='o', url='u2', rev='r', created_by=created_by)
        make_pool(definition, created_by, 'a', hidden=True)
        make_pool(definition, created_by, 'b', hidden=True)
        make_pool(definition, created_by, 'c')
        make_pool(other, created_by, 'd')
        detail_url = reverse('definition-detail', kwargs={'definition_id': definition.id})

        detail = APIClient().get(detail_url).data
        results = APIClient().get(reverse('definition-list')).data['results']

        hidden_counts = {item['id']: item['hidden_pool_count'] for item in results}
        assert (detail['pool_count'], detail['hidden_pool_count']) == (3, 2)
        assert [hidden_counts[definition.id], hidden_counts[other.id]] == [2, 0]

    def test_list_reads_the_pool_table_in_a_constant_number_of_queries(
        self, definition, created_by
    ):
        def pool_queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                APIClient().get(reverse('definition-list'))
            return sum(f'"{Pool._meta.db_table}"' in q['sql'] for q in captured)

        make_pool(definition, created_by, 'uuid-first')
        with_one = pool_queries()
        for index in range(4):
            other = Definition.objects.create(
                name='d', url=f'u{index}', rev='r', created_by=created_by
            )
            make_pool(other, created_by, f'uuid-{index}')

        assert pool_queries() == with_one


class TestDeleteDefinition:
    """Deleting a definition a pool still uses is refused."""

    def test_in_use_definition_answers_409_naming_the_pools(self, definition, created_by):
        first, second = (make_pool(definition, created_by, uuid) for uuid in ('uuid', 'uuid-2'))

        response = APIClient().delete(
            reverse('definition-detail', kwargs={'definition_id': definition.id})
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data == {
            'detail': f'Cannot delete definition (ID="{definition.id}"): '
            f'2 pool(s) still use it (IDs: {first.id}, {second.id}). Delete those pools first.'
        }
        assert Definition.objects.filter(pk=definition.pk).exists()

    def test_unused_definition_is_deleted(self, definition):
        response = APIClient().delete(
            reverse('definition-detail', kwargs={'definition_id': definition.id})
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Definition.objects.filter(pk=definition.pk).exists()


class TestDefinitionVariables:
    """Only a missing variables.yml answers an empty variable list."""

    def get(self, definition):
        return APIClient().get(
            reverse('definition-variables', kwargs={'definition_id': definition.id})
        )

    def test_missing_file_answers_no_variables(self, mocker, definition):
        mocker.patch(
            'crczp.sandbox_definition_app.lib.definitions.get_variables',
            side_effect=GitNotFoundError('missing'),
        )
        response = self.get(definition)

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {'variables': []}

    def test_unreadable_repository_answers_the_git_error(self, mocker, definition):
        mocker.patch(
            'crczp.sandbox_definition_app.lib.definitions.get_variables',
            side_effect=GitUnavailableError('GitHub API rate limit exceeded'),
        )
        response = self.get(definition)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.data == {'detail': 'GitHub API rate limit exceeded'}

    def test_missing_repository_answers_the_git_error(self, mocker, definition):
        """GitHub answers 404 also to a token that cannot read the repository."""
        definition.url = 'https://github.com/crczp/sandbox-service.git'
        definition.save()
        github = mocker.patch('crczp.sandbox_definition_app.lib.definition_providers.Github')
        github.return_value.get_repo.side_effect = UnknownObjectException(404, {})
        response = self.get(definition)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert 'Cannot find the GitHub repository' in response.data['detail']
