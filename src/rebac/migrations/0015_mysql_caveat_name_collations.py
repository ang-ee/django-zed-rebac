"""Give exact tuple lookups the same caveat name comparison in both stores."""

from copy import copy
from typing import Any

from django.db import migrations, router


def binary_caveat_names(apps: Any, schema_editor: Any) -> None:
    connection = schema_editor.connection
    if connection.vendor != "mysql" or not router.allow_migrate(connection.alias, "rebac"):
        return
    # Frozen as in 0014. Keep the portable historical state unchanged.
    collation = "utf8mb4_nopad_bin" if connection.mysql_is_mariadb else "utf8mb4_0900_bin"
    for name in ("Relationship", "RelationshipRegistry"):
        model = apps.get_model("rebac", name)
        field = model._meta.get_field("caveat_name")
        binary = copy(field)
        binary.db_collation = collation
        schema_editor.alter_field(model, field, binary)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("rebac", "0014_mysql_identity_collations")]
    operations = [migrations.RunPython(binary_caveat_names, migrations.RunPython.noop)]
