from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("spec_app", "0016_flagrow")]

    operations: ClassVar = [
        migrations.AddField(
            model_name="fieldlink",
            name="task",
            field=models.ForeignKey("spec_app.writetask", null=True, on_delete=models.SET_NULL),
        ),
        migrations.AddField(
            model_name="fieldlink",
            name="role",
            field=models.CharField(max_length=16, default="viewer"),
        ),
        migrations.AddField(
            model_name="fieldlink", name="confirmed", field=models.BooleanField(default=True)
        ),
        migrations.AddField(
            model_name="fieldlink", name="dismissed", field=models.BooleanField(default=False)
        ),
        migrations.AddField(model_name="fieldlink", name="data", field=models.JSONField(null=True)),
    ]
