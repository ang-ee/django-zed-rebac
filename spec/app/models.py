from django.db import models

from rebac import RebacMixin


class Folder(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "spec/folder"


class Doc(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    folder = models.ForeignKey(Folder, null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "spec/doc"
