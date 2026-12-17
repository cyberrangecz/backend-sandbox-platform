"""Django models for the sandbox definition app."""

from typing import TYPE_CHECKING, override

from django.contrib.auth.models import User
from django.db import models

if TYPE_CHECKING:
    # RelatedManager exists only in django-stubs, so the reverse-accessor annotation is quoted.
    from django.db.models.fields.related_descriptors import RelatedManager

    # Importing at runtime would be circular (sandbox_instance_app.models imports this module).
    from crczp.sandbox_instance_app.models import Pool


class Definition(models.Model):
    """Represents a sandbox definition consisting of a git URL and revision."""

    # Implicit primary key Django adds; a bare annotation is invisible to Django.
    id: int
    # Reverse relation of Pool.definition, likewise invisible to Django.
    pool_set: 'RelatedManager[Pool]'

    name = models.CharField(max_length=100, help_text='Name of the definition.')
    url = models.TextField(help_text='URL of the definition.')
    rev = models.TextField(default='master', help_text='Default revision.')
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        null=True,
        help_text='The user that created this definition.',
    )

    class Meta:  # pylint: disable=too-few-public-methods
        """Meta options for Definition."""

        ordering = ['id']

    @override
    def __str__(self) -> str:
        return f'ID: {self.id}, NAME: {self.name}, URL: {self.url}, REV: {self.rev}'

    @classmethod
    def with_pool_count(cls) -> 'models.QuerySet[Definition]':
        """Definitions annotated with the pools using each.

        `pool_count` counts every pool, hidden ones included; `hidden_pool_count` counts
        only the hidden pools.
        """
        return cls.objects.annotate(
            pool_count=models.Count('pool'),
            hidden_pool_count=models.Count('pool', filter=models.Q(pool__hidden=True)),
        )
