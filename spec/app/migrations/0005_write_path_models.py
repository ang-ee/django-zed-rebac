"""The models of the remaining write paths: Django's sentinel-user ``on_delete``
patterns, an M2M to the user model, and a GenericRelation over a
GenericForeignKey edge."""

from importlib import import_module
from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import spec.app.models

_write_gates = import_module("spec.app.migrations.0004_write_gate_models")
fk, key, mixin = _write_gates.fk, _write_gates.key, _write_gates.mixin


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [
        ("spec_app", "0004_write_gate_models"),
        ("contenttypes", "0002_remove_content_type_name"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations: ClassVar[list] = [
        migrations.CreateModel(
            name="WriteTicket",
            fields=[
                key(),
                (
                    "handler",
                    fk(
                        settings.AUTH_USER_MODEL,
                        django.db.models.deletion.SET_DEFAULT,
                        null=True,
                        default=spec.app.models.sentinel_user_pk,
                        related_name="+",
                    ),
                ),
                (
                    "reporter",
                    fk(
                        settings.AUTH_USER_MODEL,
                        models.SET(spec.app.models.sentinel_user),
                        null=True,
                        related_name="+",
                    ),
                ),
                (
                    "watchers",
                    models.ManyToManyField(related_name="+", to=settings.AUTH_USER_MODEL),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteAttachment",
            fields=[
                key(),
                ("object_id", models.PositiveBigIntegerField()),
                (
                    "content_type",
                    fk(
                        "contenttypes.contenttype",
                        django.db.models.deletion.CASCADE,
                        related_name="+",
                    ),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(name="WriteShelf", fields=[key()], **mixin()),
    ]
