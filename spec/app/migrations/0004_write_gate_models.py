"""The write-gate models, and the managers the mixins install on Folder and Doc.

Every foreign key is created with its table: an added foreign key column is
two statements on PostgreSQL, which a server-side prepared statement refuses.
"""

from typing import Any, ClassVar

import django.db.models.deletion
import django.db.models.manager
from django.conf import settings
from django.db import migrations, models


def mixin() -> dict[str, Any]:
    """The options and managers RebacMixin and RebacTrackedMixin install, as Django records them."""
    return {
        "options": {"base_manager_name": "_rebac_base", "default_manager_name": "objects"},
        "managers": [
            ("_rebac_base", django.db.models.manager.Manager()),
            ("objects", django.db.models.manager.Manager()),
        ],
    }


def key() -> tuple[str, models.BigAutoField]:
    return (
        "id",
        models.BigAutoField(
            auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
        ),
    )


def fk(to: str, on_delete: Any, **options: Any) -> models.ForeignKey:
    return models.ForeignKey(on_delete=on_delete, to=to, **options)


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [
        ("spec_app", "0003_doc_label"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations: ClassVar[list] = [
        *(
            operation
            for name in ("folder", "doc")
            for operation in (
                migrations.AlterModelOptions(name=name, options=mixin()["options"]),
                migrations.AlterModelManagers(name=name, managers=mixin()["managers"]),
                migrations.AlterField(model_name=name, name="id", field=key()[1]),
            )
        ),
        migrations.CreateModel(
            name="WriteFolder",
            fields=[key(), ("active", models.BooleanField(default=False))],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WritePost",
            fields=[
                key(),
                ("title", models.CharField(default="public", max_length=100)),
                ("body", models.TextField(default="secret")),
                (
                    "folder",
                    fk(
                        "spec_app.writefolder",
                        django.db.models.deletion.SET_NULL,
                        null=True,
                        related_name="posts",
                    ),
                ),
                (
                    "collections",
                    models.ManyToManyField(
                        related_name="collected_posts", to="spec_app.writefolder"
                    ),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteChild",
            fields=[
                (
                    "writepost_ptr",
                    models.OneToOneField(
                        auto_created=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        parent_link=True,
                        primary_key=True,
                        serialize=False,
                        to="spec_app.writepost",
                    ),
                ),
                ("extra", models.CharField(default="", max_length=20)),
            ],
            bases=("spec_app.writepost",),
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteTask",
            fields=[
                key(),
                (
                    "asker",
                    fk(settings.AUTH_USER_MODEL, django.db.models.deletion.SET_NULL, null=True),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteProject",
            fields=[
                key(),
                ("task", fk("spec_app.writetask", django.db.models.deletion.CASCADE)),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteRound",
            fields=[
                key(),
                (
                    "project",
                    fk("spec_app.writeproject", django.db.models.deletion.SET_NULL, null=True),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteEntry",
            fields=[
                key(),
                ("responder", fk(settings.AUTH_USER_MODEL, django.db.models.deletion.CASCADE)),
                (
                    "round",
                    fk(
                        "spec_app.writeround",
                        django.db.models.deletion.CASCADE,
                        related_name="entries",
                    ),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(name="WriteDBFolder", fields=[key()], **mixin()),
        migrations.CreateModel(
            name="WriteDBPost",
            fields=[
                key(),
                (
                    "folder",
                    fk(
                        "spec_app.writedbfolder",
                        django.db.models.deletion.DB_SET_NULL,
                        null=True,
                    ),
                ),
                (
                    "defaulted",
                    fk(
                        "spec_app.writedbfolder",
                        django.db.models.deletion.DB_SET_DEFAULT,
                        null=True,
                        db_default=None,
                        related_name="defaulted_posts",
                    ),
                ),
                (
                    "reviewer",
                    fk(
                        settings.AUTH_USER_MODEL,
                        django.db.models.deletion.DB_SET_NULL,
                        null=True,
                        related_name="+",
                    ),
                ),
            ],
            **mixin(),
        ),
        migrations.CreateModel(
            name="WriteDBNote",
            fields=[
                key(),
                (
                    "author",
                    fk(
                        settings.AUTH_USER_MODEL,
                        django.db.models.deletion.DB_CASCADE,
                        related_name="+",
                    ),
                ),
            ],
            **mixin(),
        ),
    ]
