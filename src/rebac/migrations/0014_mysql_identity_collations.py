"""Keep wire identities case/accent-sensitive without vendor-specific state."""

from copy import copy
from typing import Any

from django.db import migrations, router


def binary_identities(apps: Any, schema_editor: Any) -> None:
    if schema_editor.connection.vendor != "mysql":
        return
    for name, columns in (
        (
            "Relationship",
            (
                "resource_type",
                "resource_id",
                "relation",
                "subject_type",
                "subject_id",
                "optional_subject_relation",
            ),
        ),
        ("RelationshipRegistry", ("relation", "optional_subject_relation")),
        ("RebacResource", ("resource_type", "resource_id")),
    ):
        model = apps.get_model("rebac", name)
        if not router.allow_migrate_model(schema_editor.connection.alias, model):
            continue
        for name in columns:
            before = model._meta.get_field(name)
            after = copy(before)
            after.db_collation = "utf8mb4_bin"
            schema_editor.alter_field(model, before, after)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("rebac", "0013_relationship_capture_indexes")]
    # Rolling back the release must not restore aliasing of existing identities.
    # This database-only operation leaves portable model/migration state intact.
    operations = [migrations.RunPython(binary_identities, migrations.RunPython.noop)]
