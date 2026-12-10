from typing import ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("spec_app", "0014_folderprofile")]

    operations: ClassVar = [
        migrations.CreateModel(
            name="CodeRef",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("code", models.CharField(default="", max_length=20)),
                (
                    "coded",
                    models.ForeignObject(
                        from_fields=["code"],
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
                        to="spec_app.codedfolder",
                        to_fields=["code"],
                    ),
                ),
            ],
            options={"base_manager_name": "_rebac_base", "default_manager_name": "objects"},
            managers=[
                ("_rebac_base", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="LooseRef",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "folder",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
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
