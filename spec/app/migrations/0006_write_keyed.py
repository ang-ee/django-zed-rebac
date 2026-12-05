"""Foreign keys from a resource to ``Key``, a subject model no setting tracks."""

from importlib import import_module
from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models

import spec.app.models

_write_gates = import_module("spec.app.migrations.0004_write_gate_models")
fk, key, mixin = _write_gates.fk, _write_gates.key, _write_gates.mixin


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [("spec_app", "0005_write_path_models")]
    operations: ClassVar[list] = [
        migrations.CreateModel(
            name="WriteKeyed",
            fields=[
                key(),
                (
                    "set_null",
                    fk(
                        "spec_app.key",
                        django.db.models.deletion.SET_NULL,
                        null=True,
                        related_name="+",
                    ),
                ),
                (
                    "set_default",
                    fk(
                        "spec_app.key",
                        django.db.models.deletion.SET_DEFAULT,
                        null=True,
                        default=999,
                        related_name="+",
                    ),
                ),
                (
                    "set_callable",
                    fk(
                        "spec_app.key",
                        models.SET(spec.app.models.sentinel_key),
                        null=True,
                        related_name="+",
                    ),
                ),
                (
                    "set_default_callable",
                    fk(
                        "spec_app.key",
                        django.db.models.deletion.SET_DEFAULT,
                        null=True,
                        default=spec.app.models.sentinel_key_pk,
                        related_name="+",
                    ),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteDBKeyed",
            fields=[
                key(),
                (
                    "db_set_null",
                    fk(
                        "spec_app.key",
                        django.db.models.deletion.DB_SET_NULL,
                        null=True,
                        related_name="+",
                    ),
                ),
            ],
            **mixin(),
        ),
    ]
