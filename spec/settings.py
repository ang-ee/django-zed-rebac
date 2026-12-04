"""Run-level dimensions; never import the legacy test project's settings."""

import os
from copy import deepcopy
from urllib.parse import parse_qsl, unquote, urlsplit


def choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = os.environ.get(name, default)
    if value not in choices:
        raise ValueError(f"{name} must be one of {choices}, got {value!r}")
    return value


SPEC_LAYOUT = choice("REBAC_SPEC_LAYOUT", "denormalized", ("denormalized", "registry"))
SPEC_READ_SWITCHES = (
    "REBAC_ACTOR_PROFILES",
    "REBAC_CONSTANT_ARM_REACH",
    "REBAC_EVEN_EXCLUSION_FACTS",
    "REBAC_CHECK_ROW_SCOPE",
    "REBAC_STRUCTURAL_PREFETCH",
    "REBAC_ROW_SCOPE",
    "REBAC_BOUNDED_WALK",
)
SPEC_READ_SETTINGS = (
    *SPEC_READ_SWITCHES,
    "REBAC_DISPLAY_FIELDS",
    "REBAC_TRUSTED_IDS",
    "REBAC_EVALUATOR_CACHE_SIZE",
    "REBAC_FIELD_READ_MODE",
    "REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL",
    "REBAC_ENABLED",
    "REBAC_STRICT_MODE",
    "REBAC_DEPTH_LIMIT",
)
SPEC_MECHANISMS = choice(
    "REBAC_SPEC_MECHANISMS", "default", ("default", "off", "on", *SPEC_READ_SWITCHES)
)
SPEC_SCOPE = choice("REBAC_SPEC_SCOPE", "none", ("none", "request"))
SPEC_PROFILE = choice("REBAC_SPEC_PROFILE", "dev", ("dev", "pr", "nightly"))
SPEC_BINDING = choice("REBAC_TEST_POSTGRES_BINDING", "client", ("client", "server"))
SPEC_SECOND_DATABASE = choice("REBAC_SPEC_SECOND_DATABASE", "none", ("none", "same", "other"))
SPEC_SPICEDB_ENDPOINT = os.environ.get("REBAC_TEST_SPICEDB_ENDPOINT", "127.0.0.1:50051")

SECRET_KEY = "spec-only-not-a-deployment"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.messages",
    "django.contrib.sessions",
    "rest_framework.authtoken",
    "rebac",
    "spec.app.apps.SpecConfig",
]
AUTHENTICATION_BACKENDS = ["rebac.backends.RebacBackend"]
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "rebac.middleware.ActorMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
DATABASE_ROUTERS = ["spec.databases.ScenarioRouter"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}

database_url = os.environ.get("REBAC_TEST_POSTGRES_URL")
SPEC_VENDOR = choice(
    "REBAC_SPEC_VENDOR", "postgresql" if database_url else "sqlite", ("sqlite", "postgresql")
)
postgres_database = None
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
    postgres_database = {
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

if SPEC_VENDOR == "postgresql":
    if postgres_database is None:
        raise ValueError("PostgreSQL requires REBAC_TEST_POSTGRES_URL")
    DATABASES["default"] = deepcopy(postgres_database)

if SPEC_SECOND_DATABASE != "none":
    second_vendor = (
        SPEC_VENDOR
        if SPEC_SECOND_DATABASE == "same"
        else "sqlite"
        if SPEC_VENDOR == "postgresql"
        else "postgresql"
    )
    if second_vendor == "sqlite":
        DATABASES["second"] = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    else:
        if postgres_database is None:
            raise ValueError("A PostgreSQL second database requires REBAC_TEST_POSTGRES_URL")
        DATABASES["second"] = deepcopy(postgres_database)
        second_name = os.environ.get(
            "REBAC_SPEC_SECOND_POSTGRES_NAME", f"{postgres_database['NAME']}_two"
        )
        if second_name == postgres_database["NAME"]:
            raise ValueError("The second database must have a different name")
        DATABASES["second"]["NAME"] = second_name
        DATABASES["second"]["TEST"] = {"NAME": f"test_rebac_spec_{second_name}"}

REBAC_LOCAL_BACKEND_STORAGE = SPEC_LAYOUT
REBAC_STRICT_MODE = True
REBAC_ENABLED = True
REBAC_USER_TYPE = "auth/user"

# ARCHITECTURE.md, Settings catalog / Switchable read mechanisms. Display
# fields intentionally changes delivery, and trusted IDs changes malformed-ID
# behavior, so neither belongs to the answer-neutral mechanisms dimension.
if SPEC_MECHANISMS != "default":
    for setting_name in SPEC_READ_SWITCHES:
        globals()[setting_name] = SPEC_MECHANISMS in {"on", setting_name}

SPEC_DIMENSIONS = (
    f"vendor={SPEC_VENDOR}, binding={SPEC_BINDING if database_url else 'n/a'}, "
    f"layout={SPEC_LAYOUT}, mechanisms={SPEC_MECHANISMS}, scope={SPEC_SCOPE}, "
    f"profile={SPEC_PROFILE}, second={SPEC_SECOND_DATABASE}"
)
