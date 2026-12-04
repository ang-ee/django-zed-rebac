"""Caveats are mutable metadata, not part of a relationship's identity."""

import logging
from typing import Any

from django.db import migrations, models
from django.db.models import Count, F

logger = logging.getLogger(__name__)


def collapse_duplicates(apps: Any, schema_editor: Any) -> None:
    using = schema_editor.connection.alias
    for name, fields in (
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
        (
            "RelationshipRegistry",
            ("resource_fk_id", "relation", "subject_fk_id", "optional_subject_relation"),
        ),
    ):
        rows = apps.get_model("rebac", name).objects.using(using)
        # Schema changes run offline; process duplicate groups in bounded pages.
        while True:
            duplicates = list(
                rows.values(*fields)
                .annotate(n=Count("pk"))
                .filter(n__gt=1)
                .order_by(*fields)[:1000]
            )
            if not duplicates:
                break
            for group in duplicates:
                identity = {field: group[field] for field in fields}
                copies = rows.filter(**identity).order_by("-written_at_xid", "-pk")
                keep = copies.values_list("pk", flat=True).first()
                logged = copies.exclude(pk=keep)
                if name == "RelationshipRegistry":
                    logged = logged.annotate(
                        resource_type=F("resource_fk__resource_type"),
                        resource_id=F("resource_fk__resource_id"),
                        subject_type=F("subject_fk__resource_type"),
                        subject_id=F("subject_fk__resource_id"),
                    )
                while True:
                    removed = list(logged.values()[:1000])
                    if not removed:
                        break
                    rows.filter(pk__in=[row["id"] for row in removed]).delete()
                    logger.warning(
                        "Collapsed %s identity %s: retained row %s; deleted rows %s",
                        name,
                        identity,
                        keep,
                        [row["id"] for row in removed],
                    )
                    logger.debug(
                        "Removed %s duplicate records: %s",
                        name,
                        removed,
                    )


class Migration(migrations.Migration):
    dependencies = [("rebac", "0010_caveat_key_database_default")]
    operations = [
        migrations.RunPython(collapse_duplicates, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="relationship", name="rebac_relationship_uniq"),
        migrations.RemoveConstraint(
            model_name="relationshipregistry", name="rebac_relationship_reg_uniq"
        ),
        migrations.AddConstraint(
            model_name="relationship",
            constraint=models.UniqueConstraint(
                fields=(
                    "resource_type",
                    "resource_id",
                    "relation",
                    "subject_type",
                    "subject_id",
                    "optional_subject_relation",
                ),
                name="rebac_relationship_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="relationshipregistry",
            constraint=models.UniqueConstraint(
                fields=("resource_fk", "relation", "subject_fk", "optional_subject_relation"),
                name="rebac_relationship_reg_uniq",
            ),
        ),
    ]
