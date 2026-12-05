from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models

from rebac import RebacMixin, RebacTrackedMixin, rebac_subject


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


class WriteFolder(RebacMixin, models.Model):
    active = models.BooleanField(default=False)

    class Meta:
        rebac_resource_type = "writes/folder"


class WritePost(RebacMixin, models.Model):
    title = models.CharField(max_length=100, default="public")
    body = models.TextField(default="secret")
    folder = models.ForeignKey(
        WriteFolder, null=True, on_delete=models.SET_NULL, related_name="posts"
    )
    collections = models.ManyToManyField(WriteFolder, related_name="collected_posts")

    class Meta:
        rebac_resource_type = "writes/post"


class WriteChild(WritePost):
    extra = models.CharField(max_length=20, default="")

    class Meta:
        rebac_resource_type = "writes/child"


class WriteTask(RebacMixin, models.Model):
    asker = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "writes/task"


class WriteProject(RebacTrackedMixin):
    task = models.ForeignKey(WriteTask, on_delete=models.CASCADE)


class WriteRound(RebacMixin, models.Model):
    project = models.ForeignKey(WriteProject, null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "writes/round"


class WriteEntry(RebacTrackedMixin):
    round = models.ForeignKey(WriteRound, on_delete=models.CASCADE, related_name="entries")
    responder = models.ForeignKey("auth.User", on_delete=models.CASCADE)


class WriteDBFolder(RebacMixin, models.Model):
    class Meta:
        rebac_resource_type = "writes/dbfolder"


class WriteDBPost(RebacMixin, models.Model):
    folder = models.ForeignKey(WriteDBFolder, null=True, on_delete=models.DB_SET_NULL)
    defaulted = models.ForeignKey(
        WriteDBFolder,
        null=True,
        db_default=None,
        on_delete=models.DB_SET_DEFAULT,
        related_name="defaulted_posts",
    )
    reviewer = models.ForeignKey(
        "auth.User", null=True, on_delete=models.DB_SET_NULL, related_name="+"
    )

    class Meta:
        rebac_resource_type = "writes/dbpost"


class WriteDBNote(RebacMixin, models.Model):
    author = models.ForeignKey("auth.User", on_delete=models.DB_CASCADE, related_name="+")

    class Meta:
        rebac_resource_type = "writes/dbnote"


def sentinel_user():
    """The user a deleted user's rows pass to: Django's documented ``SET()`` pattern."""
    return get_user_model().objects.get_or_create(username="sentinel")[0]


def sentinel_user_pk():
    return sentinel_user().pk


class WriteTicket(RebacMixin, models.Model):
    handler = models.ForeignKey(
        "auth.User",
        null=True,
        default=sentinel_user_pk,
        on_delete=models.SET_DEFAULT,
        related_name="+",
    )
    reporter = models.ForeignKey(
        "auth.User", null=True, on_delete=models.SET(sentinel_user), related_name="+"
    )
    watchers = models.ManyToManyField("auth.User", related_name="+")

    class Meta:
        rebac_resource_type = "writes/ticket"


class WriteAttachment(RebacMixin, models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    class Meta:
        rebac_resource_type = "writes/attachment"


class WriteShelf(RebacMixin, models.Model):
    attachments = GenericRelation(WriteAttachment)

    class Meta:
        rebac_resource_type = "writes/shelf"
