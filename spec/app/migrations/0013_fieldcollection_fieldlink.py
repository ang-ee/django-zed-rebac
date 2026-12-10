from typing import ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("spec_app", "0012_genericedge")]

    operations: ClassVar = [
        migrations.CreateModel(
            name="FieldCollection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("label", models.CharField(default="collection", max_length=32)),
            ],
            options={"base_manager_name": "_rebac_base", "default_manager_name": "objects"},
            managers=[
                ("_rebac_base", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="FieldLink",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="spec_app.fieldcollection",
                    ),
                ),
                (
                    "folder",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="spec_app.folder"
                    ),
                ),
            ],
            options={"base_manager_name": "_rebac_base", "default_manager_name": "objects"},
            managers=[
                ("_rebac_base", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddField(
            model_name="fieldcollection",
            name="folders",
            field=models.ManyToManyField(
                related_name="field_collections", through="spec_app.FieldLink", to="spec_app.folder"
            ),
        ),
    ]
