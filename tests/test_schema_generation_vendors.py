"""Opt in with REBAC_TEST_SCHEMA_VENDORS=1 pytest -m schema_vendors.

Exercise Django schema owners and upgrades on disposable PostgreSQL/MySQL containers;
Docker storage is ephemeral and containers are removed even after failure.
"""

from __future__ import annotations

import os
import subprocess
import time

import pytest

pytestmark = [
    pytest.mark.schema_vendors,
    pytest.mark.skipif(
        os.environ.get("REBAC_TEST_SCHEMA_VENDORS") != "1",
        reason="set REBAC_TEST_SCHEMA_VENDORS=1 to run disposable Docker database tests",
    ),
]


def _run(args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, timeout=120, **kwargs)


class VendorRouter:
    def __init__(self, alias):
        self.alias = alias

    def db_for_read(self, model, **hints):
        return self.alias

    def db_for_write(self, model, **hints):
        return self.alias


@pytest.fixture(params=["postgresql", "mysql"])
def vendor_database(request):
    vendor = request.param
    mysql = vendor == "mysql"
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    container = f"rebac-schema-test-{os.getpid()}-{worker}-{vendor}"
    image = "mysql:8.4" if mysql else "postgres:16"
    data = "/var/lib/mysql" if mysql else "/var/lib/postgresql/data"
    secret = "MYSQL_ROOT_PASSWORD=schema-test" if mysql else "POSTGRES_PASSWORD=schema-test"
    started = _run(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--name",
            container,
            "--tmpfs",
            data,
            *([] if mysql else ["--memory", "768m", "--memory-swap", "768m"]),
            "-p",
            "127.0.0.1::" + ("3306" if mysql else "5432"),
            "-e",
            secret,
            "-e",
            ("MYSQL_DATABASE" if mysql else "POSTGRES_DB") + "=rebac_schema",
            image,
        ]
    )
    assert started.returncode == 0, started.stderr
    try:
        ready = (
            ["mysql", "-h127.0.0.1", "-uroot", "-pschema-test", "-e", "SELECT 1"]
            if mysql
            # Over TCP: the image's init phase answers the socket with a
            # temporary server that it stops before the real one starts.
            else ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
        )
        for _ in range(60):
            if _run(["docker", "exec", container, *ready]).returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail(f"{vendor} did not become ready")

        port = _run(["docker", "port", container, "3306" if mysql else "5432"])
        assert port.returncode == 0, port.stderr
        yield vendor, container, port.stdout.strip().rsplit(":", 1)[-1]
    finally:
        _run(["docker", "rm", "-f", container])


@pytest.fixture
def vendor_connection(vendor_database, django_db_blocker):
    vendor, _container, port = vendor_database
    pytest.importorskip("MySQLdb" if vendor == "mysql" else "psycopg")

    from django.db import connections
    from django.db.utils import ConnectionHandler

    alias = f"schema_owner_{vendor}"
    handler = ConnectionHandler(
        {
            "default": {
                "ENGINE": "django.db.backends." + vendor,
                "NAME": "rebac_schema",
                "USER": "root" if vendor == "mysql" else "postgres",
                "PASSWORD": "schema-test",
                "HOST": "127.0.0.1",
                "PORT": port,
            }
        }
    )
    db = handler["default"]
    db.alias = alias
    connections[alias] = db
    try:
        with django_db_blocker.unblock():
            yield db
    finally:
        with django_db_blocker.unblock():
            db.close()
        del connections[alias]


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.django_db(transaction=True)
def test_vendor_django_schema_owners_and_upgrade(vendor_connection, settings, storage):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    # Schema owners and their transactional audit rows use the same store.
    settings.DATABASE_ROUTERS = [VendorRouter(vendor_connection.alias)]
    exercise_vendor_owners(vendor_connection)


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.django_db(transaction=True)
def test_vendor_additive_scope(vendor_connection, monkeypatch, storage):
    """Arrows, subject sets, unions, exclusions and closures, each id set a CTE."""
    from django.core.management import call_command
    from django.test import override_settings

    from .schema_vendor_support import exercise_binding_scope

    db = vendor_connection

    call_command("migrate", database=db.alias, verbosity=0)
    with db.cursor() as cursor:
        if db.vendor == "mysql":
            cursor.execute("SET SESSION max_execution_time = 5000")
        else:
            cursor.execute("SET jit = off")
            cursor.execute("SET statement_timeout = '5s'")
    with override_settings(DATABASE_ROUTERS=[VendorRouter(db.alias)]):
        exercise_binding_scope(db, monkeypatch, storage)


def exercise_vendor_owners(db):
    """Also callable by a disposable runner with the vendor's native driver."""
    from django.core.management import call_command
    from django.db import transaction

    from rebac import LocalBackend
    from rebac.models.generation import SchemaGeneration

    from .schema_vendor_support import (
        installed_database_objects,
        policy_row,
        upgrade_schema_owners,
    )

    local = LocalBackend()
    call_command("migrate", database=db.alias, verbosity=0)
    upgrade_schema_owners(db)
    for kind in ("definition", "relation", "permission", "caveat", "override"):
        # Roll back fixtures too, keeping each model scenario independent.
        with transaction.atomic(using=db.alias):
            row, changes = policy_row(kind, using=db.alias)
            manager = type(row).objects.using(db.alias)
            revisions = [local._read_schema_revision(db)]
            manager.bulk_create([row])
            if row.pk is None:  # MySQL does not return IDs from bulk inserts.
                row = manager.latest("pk")
            revisions.append(local._read_schema_revision(db))
            manager.filter(pk=row.pk).update(**changes)
            revisions.append(local._read_schema_revision(db))
            for field, value in changes.items():
                setattr(row, field, value)
            manager.bulk_update([row], list(changes))
            revisions.append(local._read_schema_revision(db))
            row.save(using=db.alias)
            revisions.append(local._read_schema_revision(db))
            with transaction.atomic(using=db.alias):
                manager.filter(pk=row.pk).delete()
                assert local._read_schema_revision(db) not in revisions
                transaction.set_rollback(True, using=db.alias)
            assert local._read_schema_revision(db) == revisions[-1]
            row.delete(using=db.alias)
            revisions.append(local._read_schema_revision(db))
            assert len(set(revisions)) == len(revisions)
            transaction.set_rollback(True, using=db.alias)
    assert installed_database_objects(db) == set()
    SchemaGeneration.objects.using(db.alias).all().delete()
    assert local._read_schema_revision(db) is None
    SchemaGeneration.objects.advance(using=db.alias)
    assert local._read_schema_revision(db) is not None


@pytest.mark.parametrize("vendor_database", ["mysql"], indirect=True)
@pytest.mark.parametrize(
    "field_name,high",
    [
        ("PositiveSmallIntegerField", 2**16 - 1),
        ("PositiveIntegerField", 2**32 - 1),
        ("PositiveBigIntegerField", 2**64 - 1),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_mysql_unsigned_identity_ranges(vendor_connection, field_name, high):
    from django.db import models
    from django.db.models import Value
    from django.test.utils import isolate_apps

    from rebac._id import model_identity_filter
    from rebac.codec import identity_codec

    db = vendor_connection
    with isolate_apps():

        class UnsignedIdentity(models.Model):
            identity = getattr(models, field_name)(unique=True)

            class Meta:
                app_label = "codec_vendor"

        codec = identity_codec(UnsignedIdentity, "identity")
        assert db.ops.integer_field_range(field_name) == (0, high)
        assert codec.is_canonical(str(high), using=db.alias)
        assert codec.wire(high, using=db.alias) == str(high)
        assert not codec.is_canonical(str(high + 1), using=db.alias)
        assert not codec.is_canonical("-1", using=db.alias)
        assert not codec.is_canonical("01", using=db.alias)
        with db.schema_editor() as editor:
            editor.create_model(UnsignedIdentity)
        try:
            UnsignedIdentity.objects.using(db.alias).bulk_create([UnsignedIdentity(identity=high)])
            rows = UnsignedIdentity.objects.using(db.alias)
            assert list(
                rows.annotate(wire=codec.to_wire("identity")).values_list("wire", flat=True)
            ) == [str(high)]
            for wire, expected in [
                (str(high), high),
                (str(high + 1), None),
                ("-1", None),
                ("01", None),
            ]:
                assert (
                    rows.annotate(decoded=codec.to_column(Value(wire)))
                    .values_list("decoded", flat=True)
                    .get()
                    == expected
                )
            assert (
                rows.filter(
                    model_identity_filter(UnsignedIdentity, "identity", str(high), using=db.alias)
                ).count()
                == 1
            )
            assert not rows.filter(
                model_identity_filter(UnsignedIdentity, "identity", "01", using=db.alias)
            ).exists()
        finally:
            with db.schema_editor() as editor:
                editor.delete_model(UnsignedIdentity)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("encoding", [None, "default", "unicode"])
def test_vendor_lineage_equals_parent_recursion(vendor_connection, encoding):
    """A lineage arrow's prefix test (``LIKE`` over an escaped column) on each vendor."""
    from django.core.management import call_command
    from django.test import override_settings

    from rebac.backends import backend, reset_backend
    from rebac.schema import parse_zed
    from rebac.testing import install_schema

    from .test_lineage_backing import (
        DEPTH,
        SCHEMA,
        assert_equal_forms,
        assert_exact_unencoded_prefixes,
        build_forest,
    )
    from .test_lineage_encoding import HIERARCHY_SCHEMA, assert_encoded_forest, path_collation

    db = vendor_connection

    class Router:
        def db_for_read(self, model, **hints):
            return db.alias

        def db_for_write(self, model, **hints):
            return db.alias

    call_command("migrate", database=db.alias, verbosity=0)
    with override_settings(DATABASE_ROUTERS=[Router()], REBAC_DEPTH_LIMIT=DEPTH):
        reset_backend()
        try:
            active = backend()
            install_schema(
                parse_zed(HIERARCHY_SCHEMA if encoding else SCHEMA), backend=active, using=db.alias
            )
            if encoding:
                collation = (
                    ("utf8mb4_0900_ai_ci" if db.vendor == "mysql" else "und-x-icu")
                    if encoding == "unicode"
                    else ("utf8mb4_bin" if db.vendor == "mysql" else "C")
                )
                with path_collation(db, collation):
                    assert_encoded_forest(active, depth=19, extra=24)
            else:
                forest = build_forest(active, seed=19, extra=24)
                assert_equal_forms(active, forest, sample=10)
                assert_exact_unencoded_prefixes(active)
        finally:
            reset_backend()


@pytest.mark.django_db(transaction=True)
def test_vendor_lineage_encoding_boundaries(vendor_connection):
    """The decimal range on PostgreSQL and MySQL's ordinary Unicode collation."""
    from django.core.management import call_command
    from django.test import override_settings

    from rebac.backends import backend, reset_backend
    from rebac.schema import parse_zed
    from rebac.testing import install_schema

    from .test_lineage_encoding import ENCODED_SCHEMA, assert_encoded_boundaries, path_collation

    db = vendor_connection

    class Router:
        def db_for_read(self, model, **hints):
            return db.alias

        def db_for_write(self, model, **hints):
            return db.alias

    call_command("migrate", database=db.alias, verbosity=0)
    collation = "utf8mb4_0900_ai_ci" if db.vendor == "mysql" else "und-x-icu"
    with override_settings(DATABASE_ROUTERS=[Router()]), path_collation(db, collation):
        reset_backend()
        try:
            active = backend()
            install_schema(parse_zed(ENCODED_SCHEMA), backend=active, using=db.alias)
            assert_encoded_boundaries(active)
        finally:
            reset_backend()
