from collections import Counter

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models

from rebac import RebacMixin, RebacTrackedMixin, rebac_subject


class TreeScope(RebacMixin):
    class Meta:
        rebac_resource_type = "tree/scope"


class TreeNode(RebacMixin):
    """Consumer-maintained paths; writes never derive them in the engine."""

    name = models.CharField(max_length=100, default="")
    space = models.IntegerField(null=True, blank=True)
    zone = models.IntegerField(null=True, blank=True)
    partition = models.ForeignKey(TreeScope, null=True, on_delete=models.SET_NULL)
    serial = models.BigIntegerField(default=0)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )
    path = models.CharField(max_length=255, default="", blank=True)
    owner = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        rebac_resource_type = "tree/node"
        indexes = (
            models.Index(fields=["space", "zone", "path"], name="spec_tree_scope_path"),
            models.Index(fields=["path"], name="spec_tree_path"),
        )


class TreeChild(TreeNode):
    body = models.TextField(default="")

    class Meta:
        rebac_resource_type = "tree/child"


class TreeProxy(TreeNode):
    class Meta:
        proxy = True


class TreeLeaf(RebacMixin):
    node = models.ForeignKey(TreeNode, on_delete=models.CASCADE)

    class Meta:
        rebac_resource_type = "tree/leaf"


class TreeNullable(RebacMixin):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    path = models.CharField(max_length=255, default="", blank=True)

    class Meta:
        rebac_resource_type = "tree/nullable"


class Folder(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)

    class Meta:
        rebac_resource_type = "spec/folder"


class FolderProfile(RebacMixin):
    label = models.CharField(max_length=32, default="")
    folder = models.OneToOneField(
        Folder, null=True, on_delete=models.SET_NULL, related_name="profile"
    )

    class Meta:
        rebac_resource_type = "spec/folderprofile"


class CodedFolder(RebacMixin, models.Model):
    """The nullable parent target is independent of the resource's identity."""

    code = models.CharField(max_length=20, null=True, unique=True)
    parent = models.ForeignKey("self", to_field="code", null=True, on_delete=models.CASCADE)

    class Meta:
        rebac_resource_type = "spec/codedfolder"


class CodeRef(RebacMixin):
    code = models.CharField(max_length=20, default="")
    coded = models.ForeignObject(
        CodedFolder,
        on_delete=models.DO_NOTHING,
        from_fields=["code"],
        to_fields=["code"],
        related_name="+",
    )

    class Meta:
        rebac_resource_type = "spec/coderef"


class LooseRef(RebacMixin):
    folder = models.ForeignKey(
        Folder, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )

    class Meta:
        rebac_resource_type = "spec/looseref"


class FlagRow(RebacMixin):
    """The same columns can be scoped by pk or by a shared integer identity."""

    rid = models.IntegerField()
    hidden = models.BooleanField(default=False)
    flag = models.IntegerField(null=True, unique=True)
    data = models.JSONField(null=True)

    class Meta:
        rebac_resource_type = "spec/flag_row"


class Doc(RebacMixin, models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    folder = models.ForeignKey(Folder, null=True, on_delete=models.SET_NULL)
    label = models.CharField(max_length=32, default="")
    content_type = models.ForeignKey(ContentType, null=True, on_delete=models.SET_NULL)
    object_id = models.PositiveBigIntegerField(null=True)
    generic_parent = GenericForeignKey("content_type", "object_id")

    class Meta:
        rebac_resource_type = "spec/doc"


class FieldCollection(RebacMixin):
    label = models.CharField(max_length=32, default="collection")
    folders = models.ManyToManyField(Folder, through="FieldLink", related_name="field_collections")

    class Meta:
        rebac_resource_type = "spec/fieldcollection"


class FieldLink(RebacMixin):
    collection = models.ForeignKey(FieldCollection, on_delete=models.CASCADE)
    folder = models.ForeignKey(Folder, on_delete=models.CASCADE)
    task = models.ForeignKey("WriteTask", null=True, on_delete=models.SET_NULL)
    role = models.CharField(max_length=16, default="viewer")
    confirmed = models.BooleanField(default=True)
    dismissed = models.BooleanField(default=False)
    data = models.JSONField(null=True)

    class Meta:
        rebac_resource_type = "spec/fieldlink"


@rebac_subject(type="alias/generic_target", id_attr="pk")
class GenericAliasTarget(RebacMixin):
    """Only the generic model-fit case needs two namespaces for one model."""

    class Meta:
        rebac_resource_type = "generic/target"


class GenericEdge(RebacMixin):
    """Two independent polymorphic columns and a same-type traversal."""

    content_type = models.ForeignKey(
        ContentType, null=True, on_delete=models.CASCADE, related_name="+"
    )
    object_id = models.PositiveBigIntegerField(null=True)
    target = GenericForeignKey("content_type", "object_id")
    other_content_type = models.ForeignKey(
        ContentType, null=True, on_delete=models.CASCADE, related_name="+"
    )
    other_object_id = models.PositiveBigIntegerField(null=True)
    other = GenericForeignKey("other_content_type", "other_object_id")
    previous = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="+")
    label = models.CharField(max_length=32, default="")

    class Meta:
        rebac_resource_type = "spec/genericedge"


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


# How often each sentinel callable below ran, so that a test can count the runs of a delete.
on_delete_calls: Counter[str] = Counter()


def sentinel_user():
    """The user a deleted user's rows pass to: Django's documented ``SET()`` pattern."""
    on_delete_calls["sentinel_user"] += 1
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


SENTINEL_KEY = 999


def sentinel_key():
    """The key a deleted key's rows pass to, as ``sentinel_user`` is for a user."""
    on_delete_calls["sentinel_key"] += 1
    return Key.objects.get_or_create(pk=SENTINEL_KEY)[0]


def sentinel_key_pk():
    return sentinel_key().pk


class WriteKeyed(RebacMixin, models.Model):
    """Foreign keys to ``Key``, a subject model no setting tracks, one for each ``on_delete``."""

    set_null = models.ForeignKey(Key, null=True, on_delete=models.SET_NULL, related_name="+")
    set_default = models.ForeignKey(
        Key, null=True, default=SENTINEL_KEY, on_delete=models.SET_DEFAULT, related_name="+"
    )
    set_callable = models.ForeignKey(
        Key, null=True, on_delete=models.SET(sentinel_key), related_name="+"
    )
    set_default_callable = models.ForeignKey(
        Key, null=True, default=sentinel_key_pk, on_delete=models.SET_DEFAULT, related_name="+"
    )

    class Meta:
        rebac_resource_type = "writes/keyed"


class WriteDBKeyed(RebacMixin, models.Model):
    """``WriteKeyed``'s database-level ``on_delete``, which Django keeps on a model of its own."""

    db_set_null = models.ForeignKey(Key, null=True, on_delete=models.DB_SET_NULL, related_name="+")

    class Meta:
        rebac_resource_type = "writes/dbkeyed"
