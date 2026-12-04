"""Run-level dimensions; never import the legacy test project's settings."""

import os
from urllib.parse import parse_qsl, unquote, urlsplit


def choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = os.environ.get(name, default)
    if value not in choices:
        raise ValueError(f"{name} must be one of {choices}, got {value!r}")
    return value


SPEC_LAYOUT = choice("REBAC_SPEC_LAYOUT", "denormalized", ("denormalized", "registry"))
SPEC_MECHANISMS = choice("REBAC_SPEC_MECHANISMS", "off", ("off", "on"))
SPEC_SCOPE = choice("REBAC_SPEC_SCOPE", "none", ("none", "request"))
SPEC_PROFILE = choice("REBAC_SPEC_PROFILE", "dev", ("dev", "pr", "nightly"))
SPEC_BINDING = choice("REBAC_TEST_POSTGRES_BINDING", "client", ("client", "server"))
SPEC_SPICEDB_ENDPOINT = os.environ.get("REBAC_TEST_SPICEDB_ENDPOINT", "127.0.0.1:50051")

SECRET_KEY = "spec-only-not-a-deployment"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "rebac",
    "spec.app.apps.SpecConfig",
]
AUTHENTICATION_BACKENDS = ["rebac.backends.RebacBackend"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}

database_url = os.environ.get("REBAC_TEST_POSTGRES_URL")
if database_url:
    parsed_url = urlsplit(database_url)
    if parsed_url.scheme not in {"postgres", "postgresql"}:
        raise ValueError("REBAC_TEST_POSTGRES_URL must be a PostgreSQL URL")
    options = dict(parse_qsl(parsed_url.query))
    if {"prepare_threshold", "server_side_binding"} & options.keys():
        raise ValueError("Use REBAC_TEST_POSTGRES_BINDING, not binding options in the URL")
    # The row-scope mechanism documents JIT off as a prerequisite. This is a
    # connection option, not test-issued SQL, and applies to both bindings.
    options["options"] = f"{options.get('options', '')} -c jit=off".strip()
    if SPEC_BINDING == "server":
        options.update(server_side_binding=True, prepare_threshold=0)
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed_url.path.lstrip("/")),
        "USER": unquote(parsed_url.username or ""),
        "PASSWORD": unquote(parsed_url.password or ""),
        "HOST": parsed_url.hostname or "",
        "PORT": str(parsed_url.port or 5432),
        "OPTIONS": options,
        # Keep this suite's disposable test databases separate from tests/.
        "TEST": {"NAME": f"test_rebac_spec_{unquote(parsed_url.path.lstrip('/'))}"},
    }

SPEC_VENDOR = "postgresql" if database_url else "sqlite"
REBAC_LOCAL_BACKEND_STORAGE = SPEC_LAYOUT
REBAC_STRICT_MODE = True
REBAC_ENABLED = True
REBAC_USER_TYPE = "auth/user"

# ARCHITECTURE.md, Settings catalog / Switchable read mechanisms. Display
# fields intentionally changes delivery, and trusted IDs changes malformed-ID
# behavior, so neither belongs to the answer-neutral mechanisms dimension.
REBAC_ACTOR_PROFILES = SPEC_MECHANISMS == "on"
REBAC_CONSTANT_ARM_REACH = SPEC_MECHANISMS == "on"
REBAC_EVEN_EXCLUSION_FACTS = SPEC_MECHANISMS == "on"
REBAC_CHECK_ROW_SCOPE = SPEC_MECHANISMS == "on"
REBAC_STRUCTURAL_PREFETCH = SPEC_MECHANISMS == "on"
REBAC_ROW_SCOPE = SPEC_MECHANISMS == "on"
REBAC_BOUNDED_WALK = SPEC_MECHANISMS == "on"

SPEC_DIMENSIONS = (
    f"vendor={SPEC_VENDOR}, binding={SPEC_BINDING if database_url else 'n/a'}, "
    f"layout={SPEC_LAYOUT}, mechanisms={SPEC_MECHANISMS}, scope={SPEC_SCOPE}, "
    f"profile={SPEC_PROFILE}"
)
