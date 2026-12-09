from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("spec_app", "0009_codedfolder"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations: ClassVar = [
        migrations.AddField(
            model_name="doc",
            name="content_type",
            field=models.ForeignKey(
                null=True, on_delete=models.SET_NULL, to="contenttypes.contenttype"
            ),
        ),
        migrations.AddField(
            model_name="doc", name="object_id", field=models.PositiveBigIntegerField(null=True)
        ),
    ]
