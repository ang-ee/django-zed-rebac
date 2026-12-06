from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('testapp', '0030_lineage_tree_child'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='treenode',
            name='zone',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name='treenode',
            index=models.Index(fields=['path'], name='tree_path'),
        ),
        migrations.AddIndex(
            model_name='treenode',
            index=models.Index(fields=['space', 'zone', 'path'], name='tree_two_scope_path'),
        ),
    ]
