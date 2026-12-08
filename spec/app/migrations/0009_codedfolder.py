from typing import ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("spec_app", "0008_treescope_treenode_partition_treenode_spec_tree_path")
    ]

    operations: ClassVar = [
        migrations.CreateModel(
            name="CodedFolder",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("code", models.CharField(max_length=20, null=True, unique=True)),
                (
                    "parent",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        to="spec_app.codedfolder",
                        to_field="code",
                    ),
                ),
            ],
            options={"base_manager_name": "_rebac_base", "default_manager_name": "objects"},
            managers=[
                ("_rebac_base", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
    ]
