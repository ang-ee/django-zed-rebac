"""Committed security worlds, using documented consumer entry points only."""

from contextlib import contextmanager

from django.core.management import call_command

from rebac.backends import reset_backend
from rebac.testing import install_schema
from spec.databases import route_to


@contextmanager
def security_world(zed, *, using="default"):
    try:
        with route_to(using):
            install_schema(zed, using=using)
            yield
    finally:
        reset_backend()
        call_command("flush", database=using, interactive=False, verbosity=0)
