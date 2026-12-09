"""Keep case, accent and trailing-space identities distinct on MySQL."""

from typing import Any

from django.db import migrations, router


def binary_identities(apps: Any, schema_editor: Any) -> None:
    connection = schema_editor.connection
    if connection.vendor != "mysql" or not router.allow_migrate(connection.alias, "rebac"):
        return
    # Frozen here; runtime captures and check hints have their own shared owner.
    collation = "utf8mb4_nopad_bin" if connection.mysql_is_mariadb else "utf8mb4_0900_bin"
    qn = schema_editor.quote_name
    for model_name, columns in (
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
        model = apps.get_model("rebac", model_name)
        fields = [model._meta.get_field(column) for column in columns]
        # A collation change copies the table and blocks writes. Copy each
        # table only once, retaining the historical types and NOT NULL flags.
        clauses = ", ".join(
            f"MODIFY {qn(field.column)} {field.db_type(connection)} NOT NULL COLLATE {collation}"
            for field in fields
        )
        schema_editor.execute(f"ALTER TABLE {qn(model._meta.db_table)} {clauses}")


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("rebac", "0013_relationship_capture_indexes")]
    # Rolling back the release must not restore aliasing of existing identities.
    # This database-only operation leaves portable model/migration state intact.
    operations = [migrations.RunPython(binary_identities, migrations.RunPython.noop)]
