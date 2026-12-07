from typing import ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("spec_app", "0007_treenode_treechild_treeproxy_treeleaf_treenullable_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar = [
        migrations.CreateModel(
            name="TreeScope",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
            ],
            options={
                "base_manager_name": "_rebac_base",
                "default_manager_name": "objects",
            },
            managers=[
                ("_rebac_base", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddField(
            model_name="treenode",
            name="partition",
            # Add the FK separately: PostgreSQL's inline AddField emits two
            # commands, which its server-binding cursor cannot prepare.
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                to="spec_app.treescope",
                db_constraint=False,
            ),
        ),
        migrations.AlterField(
            model_name="treenode",
            name="partition",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, to="spec_app.treescope"
            ),
        ),
        migrations.AddIndex(
            model_name="treenode",
            index=models.Index(fields=["path"], name="spec_tree_path"),
        ),
    ]
