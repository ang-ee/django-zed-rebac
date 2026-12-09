"""An exported backing must still read the same columns on benchmark stand-ins."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rebac.skeleton import export
from rebac.testing import install_schema

POLICY = """
use typechecking

definition auth/user {}
definition blog/folder {}
definition sample/audience {
    relation member: blog/folder // rebac:attribute={"field":"kind","resource":"member","value":"person","filters":{"is_active":true}}
    relation inherited: test/nativeparentlinkedchild // rebac:attribute={"field":"name","resource":"eligible","value":"eligible"}
}
definition blog/post {
    relation folder: blog/folder // rebac:field={"path":"folder","filters":{"title":"visible"}}
    relation audience: sample/audience // rebac:const={"target_id":"member","filters":{"body":"published"}}
    permission read = (folder + audience->member)
}
definition test/nativeparentlinkedchild {}
definition tree/node {
    relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","scope":["space","zone"],"width":6}
    relation owner: auth/user // rebac:field=owner
    permission base = owner
    permission read = lineage->base
}
definition test/attachment {
    relation folder: blog/folder // rebac:field=target
    permission read = folder
}
"""

# A fresh Django registry ensures reads cannot accidentally resolve the original
# models instead of the exported stand-ins. It uses the existing bench loader.
ROUND_TRIP = """
import json
import django
django.setup()
from django.core.management import call_command
from rebac import ObjectRef, PermissionResult, SubjectRef, backend, system_context
from rebac.testing import install_schema
from tests.benchapp.models import MODELS, POLICY

for app in ('contenttypes', 'auth', 'rebac'):
    call_command('migrate', app, verbosity=0)
call_command('migrate', run_syncdb=True, verbosity=0)
install_schema(POLICY)
Folder = MODELS['testapp.Folder']
Post = MODELS['testapp.Post']
with system_context(reason='skeleton round-trip fixture'):
    Folder._base_manager.create(pk=1, kind='person', is_active=True)
    Folder._base_manager.create(pk=2, kind='person', is_active=False)
    Folder._base_manager.create(pk=3, kind='outsider', is_active=True)
    Post._base_manager.create(pk=1, title='hidden', body='published')
    Post._base_manager.create(pk=2, title='visible', body='draft', folder_id=2)
    Post._base_manager.create(pk=3, title='hidden', body='draft', folder_id=1)

observed = {}
for actor_id, expected in ((1, [1]), (2, [2]), (3, [])):
    actor = SubjectRef.of('blog/folder', str(actor_id))
    actual = list(Post._base_manager.filter(
        backend().queryset_filter(model=Post, subject=actor, action='read', using='default')
    ).order_by('pk').values_list('pk', flat=True))
    assert actual == expected, (actor_id, actual, expected)
    for pk in (1, 2, 3):
        result = backend().check_access(subject=actor, action='read',
                                        resource=ObjectRef('blog/post', str(pk)))
        assert result.result == (PermissionResult.HAS_PERMISSION if pk in expected
                                 else PermissionResult.NO_PERMISSION)
    observed[str(actor_id)] = actual
print(json.dumps(observed, sort_keys=True))
"""


@pytest.mark.django_db
def test_export_backing_columns_round_trip(tmp_path: Path) -> None:
    install_schema(POLICY)
    first = export(tmp_path / "first")
    second = export(tmp_path / "second")
    assert first == second
    for filename in ("skeleton.json", "policy.zed"):
        assert (tmp_path / "first" / filename).read_bytes() == (
            tmp_path / "second" / filename
        ).read_bytes()
    assert first["notes"] == []
    described = first["models"]

    def names(label: str) -> set[str]:
        return {field["name"] for field in described[label]["fields"]}

    # The container is virtual. Its subject columns must nevertheless survive.
    assert {"kind", "is_active"} <= names("testapp.Folder")
    assert {"folder", "title", "body"} <= names("testapp.Post")
    # An inherited attribute belongs to the parent's exported table.
    assert "name" in names("testapp.NativeParentLinkedResource")
    assert "name" not in names("testapp.NativeParentLinkedChild")
    # Lineage's untyped scope model and the GFK's ContentType are dependencies.
    assert {"path", "parent", "space", "zone", "owner"} <= names("testapp.TreeNode")
    assert "testapp.TreeSpace" in described
    assert {"target", "content_type", "object_id"} <= names("testapp.Attachment")
    assert "contenttypes.ContentType" in described

    environment = os.environ | {
        "DJANGO_SETTINGS_MODULE": "tests.settings_bench",
        "REBAC_BENCH_POLICY": str(tmp_path / "first"),
        "REBAC_TEST_POSTGRES_URL": "",
    }
    environment.pop("REBAC_BENCH_PRIVATE_POLICY", None)
    result = subprocess.run(
        [sys.executable, "-c", ROUND_TRIP],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"1": [1], "2": [2], "3": []}
