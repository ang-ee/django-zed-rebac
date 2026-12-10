from typing import ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("spec_app", "0013_fieldcollection_fieldlink")]

    operations: ClassVar = [
        migrations.CreateModel(
            name="FolderProfile",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("label", models.CharField(default="", max_length=32)),
                (
                    "folder",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="profile",
                        to="spec_app.folder",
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
