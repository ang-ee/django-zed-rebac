from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("rebac", "0011_relationship_identity")]
    operations = [
        migrations.AddField(
            model_name="permissionauditevent",
            name=name,
            field=models.CharField(blank=True, default="", max_length=64),
        )
        for name in (
            "actor_subject_relation",
            "origin_subject_type",
            "origin_subject_id",
            "origin_subject_relation",
        )
    ] + [
        migrations.AlterField(
            model_name="permissionauditevent",
            name="kind",
            field=models.CharField(
                choices=[
                    ("rel.grant", "Relationship grant"),
                    ("rel.revoke", "Relationship revoke"),
                    ("override.create", "Override create"),
                    ("override.update", "Override update"),
                    ("override.delete", "Override delete"),
                    ("schema.sync", "Schema sync"),
                    ("sudo.bypass", "Sudo bypass"),
                ],
                max_length=32,
            ),
        ),
    ]
