"""Synthetic models for testing the mixin."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models

from rebac import RebacMixin, RebacTrackedMixin, TrackedQuerySet, current_actor

from .fields import (
    ColumnlessIdentityField,
    EncodedIntegerField,
    LowercaseCharField,
    MissingLookupIdentityField,
    NonExpressionIdentityField,
    VirtualEncodedIdentityField,
)


class Folder(RebacMixin, models.Model):
    virtual_id = VirtualEncodedIdentityField()
    columnless_id = ColumnlessIdentityField()
    nonexpression_id = NonExpressionIdentityField()
    missing_lookup_id = MissingLookupIdentityField()
    name = models.CharField(max_length=100)
    kind = LowercaseCharField(max_length=32, blank=True, default="")
    is_active = models.BooleanField(default=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/folder"


class RoleAnchor(RebacMixin, models.Model):
    """A resource type whose objects exist only in relationships: it has no table."""

    class Meta:
        app_label = "testapp"
        managed = False
        rebac_resource_type = "test/roleanchor"


class Post(RebacMixin, models.Model):
    virtual_id = VirtualEncodedIdentityField()
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, default="")
    folder = models.ForeignKey(
        Folder, null=True, blank=True, on_delete=models.SET_NULL, related_name="posts"
    )
    collections = models.ManyToManyField(Folder, blank=True, related_name="collected_posts")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/post"


class DatabaseNulledFolder(RebacMixin, models.Model):
    """A target with no Python-level foreign keys, as ``fields.E323`` requires."""

    name = models.CharField(max_length=100)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/databasenulledfolder"


class DatabaseNulledPost(RebacMixin, models.Model):
    """A watched column that Django 6.1's ``DB_SET_NULL`` changes inside the database."""

    title = models.CharField(max_length=200)
    folder = models.ForeignKey(
        DatabaseNulledFolder,
        null=True,
        blank=True,
        on_delete=models.DB_SET_NULL,
        related_name="database_nulled_posts",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/databasenulledpost"


class PinnedPost(RebacMixin, models.Model):
    """A many-to-many relation through a declared model."""

    title = models.CharField(max_length=200)
    folders = models.ManyToManyField(Folder, through="PostPin", related_name="pinned_posts")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/pinnedpost"


class PostPin(models.Model):
    post = models.ForeignKey(PinnedPost, on_delete=models.CASCADE)
    folder = models.ForeignKey(Folder, on_delete=models.CASCADE)
    note = models.CharField(max_length=100, blank=True, default="")

    class Meta:
        app_label = "testapp"


class LinkedPost(RebacMixin, models.Model):
    """Symmetrical M2M fixture: one mutation creates two backed edges."""

    title = models.CharField(max_length=100)
    peers = models.ManyToManyField("self", blank=True)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/linkedpost"


class DirectedPost(RebacMixin, models.Model):
    """Non-symmetrical self-M2M fixture for reverse clear/remove gates."""

    title = models.CharField(max_length=100)
    follows = models.ManyToManyField("self", symmetrical=False, related_name="followers")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/directedpost"


class SluggedPost(RebacMixin, models.Model):
    """Exercises ``Meta.rebac_id_attr`` — REBAC keys on ``slug``, not ``pk``.

    An auto-PK Django row has a stable public string id used as the REBAC
    resource id. Tests round-trip relationship rows and manager scoping through
    the slug column.
    """

    slug = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/sluggedpost"
        rebac_id_attr = "slug"


class SubjectContainer(SluggedPost):
    """Proxy exercising model-owned subject-set identity without another table."""

    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "blog/subjectcontainer"
        rebac_id_attr = "slug"
        rebac_subject_relation = "member"


class AuthoredPost(RebacMixin, models.Model):
    title = models.CharField(max_length=200)
    folder = models.ForeignKey(
        Folder, null=True, blank=True, on_delete=models.SET_NULL, related_name="authored_posts"
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="authored_test_posts",
    )
    role = models.CharField(max_length=32, blank=True, default="")
    confirmed = models.BooleanField(default=False)
    dismissed = models.BooleanField(default=False)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/authoredpost"


class EncodedFolder(RebacMixin, models.Model):
    public_id = EncodedIntegerField(unique=True)
    name = models.CharField(max_length=100)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/encodedfolder"
        rebac_id_attr = "public_id"


class EncodedPost(RebacMixin, models.Model):
    public_id = EncodedIntegerField(unique=True)
    title = models.CharField(max_length=200)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    folder = models.ForeignKey(EncodedFolder, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/encodedpost"
        rebac_id_attr = "public_id"


class EncodedPrimaryPost(RebacMixin, models.Model):
    id = EncodedIntegerField(primary_key=True)
    title = models.CharField(max_length=200)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    folder = models.ForeignKey(EncodedFolder, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/encodedprimarypost"


class VirtualFolder(Folder):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/virtualfolder"
        rebac_id_attr = "virtual_id"


class VirtualPost(Post):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/virtualpost"
        rebac_id_attr = "virtual_id"


class PropertyIdentityFolder(Folder):
    @property
    def public_identity(self) -> str:
        return f"property-{self.pk}"

    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/propertyfolder"
        rebac_id_attr = "public_identity"


class ColumnlessIdentityFolder(Folder):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/columnlessfolder"
        rebac_id_attr = "columnless_id"


class NonExpressionIdentityFolder(Folder):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/nonexpressionfolder"
        rebac_id_attr = "nonexpression_id"


class MissingLookupIdentityFolder(Folder):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/missinglookupfolder"
        rebac_id_attr = "missing_lookup_id"


class PrimarySluggedPost(SluggedPost):
    class Meta:
        proxy = True
        app_label = "testapp"
        rebac_resource_type = "test/primarysluggedpost"
        rebac_id_attr = "pk"


class SlugReference(RebacMixin, models.Model):
    virtual_id = VirtualEncodedIdentityField()
    target = models.ForeignKey(
        SluggedPost,
        to_field="slug",
        on_delete=models.CASCADE,
        related_name="references",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/slugreference"
        rebac_id_attr = "virtual_id"


class ParentLinkedResource(RebacMixin, models.Model):
    id = EncodedIntegerField(primary_key=True)
    name = models.CharField(max_length=100)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/parentlinkedresource"


class ParentLinkedChild(ParentLinkedResource):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/parentlinkedchild"
        rebac_id_attr = "pk"


class ParentLinkedRecord(RebacMixin, models.Model):
    child = models.ForeignKey(
        ParentLinkedChild,
        on_delete=models.CASCADE,
        related_name="records",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/parentlinkedrecord"


class NativeParentLinkedResource(RebacMixin, models.Model):
    name = models.CharField(max_length=100)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/nativeparentlinkedresource"


class NativeParentLinkedChild(NativeParentLinkedResource):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/nativeparentlinkedchild"
        rebac_id_attr = "pk"


class NativeParentLinkedRecord(RebacMixin, models.Model):
    child = models.ForeignKey(
        NativeParentLinkedChild,
        on_delete=models.CASCADE,
        related_name="records",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/nativeparentlinkedrecord"


class NativeParentLinkedBranch(NativeParentLinkedResource):
    """A multi-table child whose key is its parent link, in a hierarchy of its own."""

    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/nativeparentlinkedbranch"
        rebac_id_attr = "pk"


class NativeParentLinkedNote(RebacMixin, models.Model):
    branch = models.ForeignKey(
        NativeParentLinkedBranch, on_delete=models.CASCADE, related_name="notes"
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/nativeparentlinkednote"


class BackingDocument(RebacMixin, models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    bindings = GenericRelation("BackingBinding", related_query_name="document")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backingdocument"


class BackingOtherDocument(RebacMixin, models.Model):
    bindings = GenericRelation("BackingBinding", related_query_name="other_document")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backingotherdocument"


class BackingBinding(RebacMixin, models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey()
    reader = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backingbinding"


class Attachment(RebacMixin, models.Model):
    """A polymorphic edge: its permissions follow the row its GenericForeignKey names."""

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")
    label = models.CharField(max_length=50, blank=True, default="")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/attachment"


class Shelf(RebacMixin, models.Model):
    """A target whose GenericRelation manages the attachments that name it."""

    name = models.CharField(max_length=50, blank=True, default="")
    attachments = GenericRelation(Attachment)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/shelf"


class BackingQueue(RebacMixin, models.Model):
    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backingqueue"


class BackingStage(models.Model):
    hidden = models.BooleanField(null=True)


class BackingTask(RebacMixin, models.Model):
    queue = models.ForeignKey(BackingQueue, on_delete=models.CASCADE, related_name="tasks")
    stage = models.ForeignKey(BackingStage, null=True, on_delete=models.SET_NULL)
    visibility = models.CharField(max_length=16, default="inherited")
    asker = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    surrendered = models.BooleanField(default=False)
    shared_round = models.ForeignKey("BackingRound", null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backingtask"


class BackingProject(RebacTrackedMixin):
    task = models.ForeignKey(BackingTask, on_delete=models.CASCADE, related_name="promoted")


class BackingRound(RebacMixin, models.Model):
    project = models.ForeignKey(
        BackingProject, null=True, on_delete=models.SET_NULL, related_name="rounds"
    )
    listing = models.CharField(max_length=16, default="hidden")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/backinground"


class BackingEntry(RebacTrackedMixin):
    round = models.ForeignKey(BackingRound, on_delete=models.CASCADE, related_name="entries")
    responder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    retired_at = models.DateTimeField(null=True)


class TextIdentityFolder(RebacMixin, models.Model):
    public_id = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=100)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/textidentityfolder"
        rebac_id_attr = "public_id"


class CodedFolder(RebacMixin, models.Model):
    """A hierarchy whose parent column names a row by a nullable unique column."""

    code = models.CharField(max_length=20, null=True, unique=True)
    parent = models.ForeignKey(
        "self",
        to_field="code",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="children",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/codedfolder"


class TextIdentityPost(RebacMixin, models.Model):
    public_id = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=200)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    folder = models.ForeignKey(TextIdentityFolder, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/textidentitypost"
        rebac_id_attr = "public_id"


class TextIdentityPrimaryPost(RebacMixin, models.Model):
    id = models.CharField(max_length=64, primary_key=True)
    title = models.CharField(max_length=200)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    folder = models.ForeignKey(TextIdentityFolder, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "blog/textidentityprimarypost"


class OwnerQuerySet(TrackedQuerySet["DeclaredBasePost"]):
    """A consumer base queryset: the library's tracking plus its own method and policy."""

    def owner_bulk_create(self, rows):
        return self.bulk_create(rows)

    def delete(self):
        raise TypeError("rows of this model are never deleted in bulk")


class DeclaredBaseParent(models.Model):
    """A plain abstract parent that declares the base manager of its children."""

    system_objects = models.Manager.from_queryset(OwnerQuerySet)()

    class Meta:
        abstract = True
        base_manager_name = "system_objects"


class DeclaredBasePost(RebacMixin, DeclaredBaseParent):
    title = models.CharField(max_length=100)
    folder = models.ForeignKey(
        Folder, null=True, on_delete=models.SET_NULL, related_name="declared_posts"
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "test/declaredbasepost"


class GuardedUniqueRow(RebacMixin):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    email = models.CharField(max_length=80, unique=True)
    code = models.CharField(max_length=40, unique=True, null=True, blank=True)
    title = models.CharField(max_length=40, default="row")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "validation/unique_row"


class OwnerDefaultUniqueRow(RebacMixin):
    """A consumer model owns its insert default; the engine must evaluate that save."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    code = models.CharField(max_length=40, unique=True)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "validation/default_row"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.owner_id is None and (actor := current_actor()) is not None:
            self.owner_id = actor.subject_id
        super().save(*args, **kwargs)


class GuardedConstraintRow(RebacMixin):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    code = models.CharField(max_length=40)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "validation/constraint_row"
        constraints = (models.UniqueConstraint(fields=("code",), name="validation_code_unique"),)


class PlainValidationRow(RebacMixin):
    title = models.CharField(max_length=40)

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "validation/plain_row"


class MetadataIdentityUser(RebacMixin, AbstractBaseUser):
    """A swappable user model whose resource type is its own metadata."""

    username = models.CharField(max_length=40, unique=True)
    USERNAME_FIELD = "username"

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "members/person"


class ScopeThread(RebacMixin):
    """Parent/child permission plan fixtures, also used by the opt-in PG benchmark."""

    label = models.CharField(max_length=32, default="thread")

    class Meta:
        rebac_resource_type = "scope/thread"


class ScopeMessage(RebacMixin):
    thread = models.ForeignKey(ScopeThread, on_delete=models.CASCADE)

    class Meta:
        rebac_resource_type = "scope/message"


class ScopePart(RebacMixin):
    message = models.ForeignKey(ScopeMessage, on_delete=models.CASCADE)
    fragment_id = models.BigIntegerField(db_index=True)

    class Meta:
        rebac_resource_type = "scope/part"


class ScopeProfile(RebacMixin):
    """One per message, reached from it through a reverse one-to-one."""

    owner = models.OneToOneField(ScopeMessage, on_delete=models.CASCADE, related_name="profile")
    nick = models.CharField(max_length=32, default="")

    class Meta:
        rebac_resource_type = "scope/profile"


class MutableDoc(RebacMixin):
    """A row whose columns hold values that can change in place (the field write gates)."""

    title = models.CharField(max_length=100, default="")
    data = models.JSONField(default=dict)
    tags = models.JSONField(default=list)

    class Meta:
        rebac_resource_type = "blog/mutabledoc"


class PublishedDoc(RebacMixin):
    """A row with a database-generated column, which no policy filter may name."""

    title = models.CharField(max_length=100, default="")
    kind = models.CharField(max_length=20, default="note")
    published_at = models.DateTimeField(null=True, blank=True)
    is_published = models.GeneratedField(
        expression=models.Case(
            models.When(published_at__isnull=False, then=models.Value(True)),
            default=models.Value(False),
        ),
        output_field=models.BooleanField(),
        db_persist=True,
    )
    folder = models.ForeignKey(
        "Folder", null=True, blank=True, on_delete=models.CASCADE, related_name="published_docs"
    )

    class Meta:
        rebac_resource_type = "blog/publisheddoc"


class TreeSpace(models.Model):
    """The scope a subtree never leaves: the drive or vault of a lineage tree."""

    name = models.CharField(max_length=100, default="")

    class Meta:
        app_label = "testapp"


class TreeNode(RebacMixin):
    """A tree with a maintained materialized path, for lineage-backed relations.

    ``path`` holds delimiter-terminated, zero-padded primary keys from the root
    to the row (``/000012/000045/``); the tests maintain it as a hierarchy does.
    """

    name = models.CharField(max_length=100, default="")
    space = models.ForeignKey(
        TreeSpace, null=True, blank=True, on_delete=models.PROTECT, related_name="nodes"
    )
    zone = models.IntegerField(null=True, blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )
    path = models.CharField(max_length=255, default="", blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_tree_nodes",
    )

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "tree/node"
        indexes = (
            models.Index(fields=["space", "path"], name="tree_scope_path"),
            models.Index(fields=["path"], name="tree_path"),
            models.Index(fields=["space", "zone", "path"], name="tree_two_scope_path"),
        )


class TreeLeaf(RebacMixin):
    """A row of another type that reads its node's permission through an arrow."""

    title = models.CharField(max_length=100, default="")
    node = models.ForeignKey(TreeNode, on_delete=models.CASCADE, related_name="leaves")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "tree/leaf"


class TreeChild(TreeNode):
    """A multi-table child of a lineage model, with a resource type of its own."""

    body = models.TextField(blank=True, default="")

    class Meta:
        app_label = "testapp"
        rebac_resource_type = "tree/child"


class TreeProxy(TreeNode):
    """A proxy of a lineage model: its rows are the node's own."""

    class Meta:
        app_label = "testapp"
        proxy = True
