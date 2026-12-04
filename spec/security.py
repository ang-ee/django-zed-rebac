"""Committed security worlds, using documented consumer entry points only."""

from contextlib import contextmanager

from django.core.management import call_command

from rebac.backends import reset_backend
from rebac.testing import install_schema


@contextmanager
def security_world(zed):
    try:
        install_schema(zed)
        yield
    finally:
        reset_backend()
        call_command("flush", interactive=False, verbosity=0)
