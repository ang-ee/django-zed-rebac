"""A scalar field for the public readable() projection contract."""

from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [("spec_app", "0002_key")]
    operations: ClassVar[list] = [
        migrations.AddField(
            model_name="doc", name="label", field=models.CharField(default="", max_length=32)
        )
    ]
