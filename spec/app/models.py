from django.db import models

from rebac import RebacMixin, rebac_subject


class Folder(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "spec/folder"


class Doc(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    folder = models.ForeignKey(Folder, null=True, on_delete=models.SET_NULL)
    label = models.CharField(max_length=32, default="")

    class Meta:
        rebac_resource_type = "spec/doc"


@rebac_subject(type="spec/key", id_attr="pk")
class Key(models.Model):
    """A consumer-owned subject, registered once with the fixed model universe."""
