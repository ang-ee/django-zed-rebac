.PHONY: install-dev lint format-check typecheck quality check ci spec spec-ci spec-mysql \
	test test-fast test-pg test-release test-pg-scale bench-smoke bench-scope bench-cost \
	test-schema-vendors test-typing spicedb-up pg-up pg-down \
	require-postgres require-mysql require-docker require-vendor-drivers

# The specification suite's root, in one place.
SPEC_ROOT ?= spec/
export SPEC_ROOT
SPEC_WORKERS ?= 3
export SPEC_WORKERS
SPEC_CONFIG ?= sqlite
SPEC_SHARD ?= 1
SPEC_PROFILE ?= pr
SPEC_SEED ?= 137
export SPEC_SEED
ARGS ?=
PYTEST := uv run --no-sync pytest
# A node ID in ARGS replaces the implicit whole-suite selection.
SPEC_PATH_ARGS = $(filter $(SPEC_ROOT)%,$(subst ',,$(subst ",,$(ARGS))))
SPEC_PYTEST = $(PYTEST) -c $(SPEC_ROOT)pytest.ini $(if $(SPEC_PATH_ARGS),,$(SPEC_ROOT))
PG_CONTAINER := rebac-test-pg
PG_IMAGE := postgres:16
SPICEDB_CONTAINER := rebac-test-spicedb

install-dev:
	uv sync --extra caveats --extra drf --extra strawberry --group postgres

lint:
	uv run --no-sync ruff check src/ tests/ $(SPEC_ROOT) .github/workflows/run-spec.py

format-check:
	uv run --no-sync ruff format --check src/ tests/ $(SPEC_ROOT) .github/workflows/run-spec.py

typecheck:
	uv run --no-sync mypy --strict src/ tests/typing/
	uv run --no-sync pyright src/ tests/typing/

test-typing:
	$(PYTEST) -c pyproject.toml tests/test_manager_typing.py

quality: lint format-check typecheck test-typing

# All specification tests, including SpiceDB, under the run's dimensions.
spec:
	@case "$(SPEC_WORKERS)" in 1|2|3|4) ;; *) echo "SPEC_WORKERS must be 1..4" >&2; exit 1;; esac
	$(SPEC_PYTEST) -n $(SPEC_WORKERS) --dist worksteal --randomly-seed=$(SPEC_SEED) $(ARGS)

spec-mysql: require-mysql
	REBAC_SPEC_VENDOR=mysql $(MAKE) spec ARGS="$(ARGS)"

# Reproduce one CI shard. Split input stays fixed across all shards.
spec-ci:
	uv run --no-sync python .github/workflows/run-spec.py run --config $(SPEC_CONFIG) --shard $(SPEC_SHARD) --profile $(SPEC_PROFILE) $(ARGS)

# Fix loops select node ids via ARGS or only the last failures.
test-fast:
	$(MAKE) spec ARGS="--lf --ff -x $(ARGS)"

test:
	$(SPEC_PYTEST) --randomly-seed=$(SPEC_SEED) $(ARGS)

# Local tier 1: quality and the complete SQLite dev profile, with two stores.
check: quality
	REBAC_SPEC_VENDOR=sqlite REBAC_SPEC_PROFILE=dev REBAC_SPEC_SCOPE=request REBAC_SPEC_SECOND_DATABASE=same $(MAKE) spec ARGS="$(ARGS)"

# Local tier 2: the whole suite, not a hand-picked PostgreSQL delta.
test-pg: require-postgres
	REBAC_SPEC_VENDOR=postgresql REBAC_SPEC_PROFILE=dev REBAC_SPEC_SECOND_DATABASE=same $(MAKE) spec ARGS="$(ARGS)"

# Exactly the nightly configurations and retained suites, sequentially.
# Requires an installed Python 3.14.10 (or SPEC_SQLITE354_PYTHON) for SQLite 3.54.
test-release: require-postgres require-mysql
	uv run --no-sync python .github/workflows/run-spec.py release $(ARGS)

# Scale includes the small plan cases and the limitation-manifest checks too.
test-pg-scale: require-postgres
	REBAC_TEST_POSTGRES_BINDING=client $(PYTEST) -c pyproject.toml --ds=tests.settings_postgres -m 'not schema_vendors' --timeout=900 -s tests/test_capture_plans.py tests/test_scope_plans.py tests/test_scope_scale_limits.py $(ARGS)

bench-smoke:
	REBAC_TEST_POSTGRES_URL= $(PYTEST) -c pyproject.toml tests/bench/test_skeleton.py
	DJANGO_SETTINGS_MODULE=tests.settings_bench REBAC_TEST_POSTGRES_URL= uv run --no-sync python -m tests.bench.run smoke

bench-cost:
	DJANGO_SETTINGS_MODULE=tests.settings_bench uv run --no-sync python -m tests.bench.run cost $(ARGS)

bench-scope:
	$(PYTEST) -c pyproject.toml -s tests/benchmark_scope.py $(ARGS)

test-schema-vendors: require-docker require-vendor-drivers
	REBAC_TEST_SCHEMA_VENDORS=1 $(PYTEST) -c pyproject.toml tests/test_schema_generation_vendors.py -m schema_vendors --timeout=300 $(ARGS)

# The fixture and provisioning read the same digest from the oracle module.
# Only the export line goes to stdout, for eval "$$(make -s spicedb-up)".
spicedb-up: require-docker
	@image=$$(uv run --no-sync python -c 'import runpy; print(runpy.run_path("$(SPEC_ROOT)surfaces/spicedb.py")["SPICEDB_IMAGE"])'); \
	running=$$(docker container inspect -f '{{.State.Running}}' $(SPICEDB_CONTAINER) 2>/dev/null); \
	if [ -z "$$running" ]; then \
		docker run -d --name $(SPICEDB_CONTAINER) -p 127.0.0.1:50051:50051 "$$image" serve-testing >/dev/null || exit 1; \
	else \
		actual=$$(docker container inspect -f '{{.Config.Image}}' $(SPICEDB_CONTAINER)); \
		[ "$$actual" = "$$image" ] || { echo "$(SPICEDB_CONTAINER) has a different image: $$actual" >&2; exit 1; }; \
		[ "$$running" = true ] || docker start $(SPICEDB_CONTAINER) >/dev/null || exit 1; \
	fi
	@uv run --no-sync python -c 'import grpc; channel=grpc.insecure_channel("127.0.0.1:50051"); grpc.channel_ready_future(channel).result(timeout=30); channel.close()'
	@echo "export REBAC_TEST_SPICEDB_ENDPOINT=127.0.0.1:50051"

# Data lives in memory (tmpfs) and is gone once the container stops. Status goes
# to stderr and only the export line to stdout, so `eval "$(make -s pg-up)"`
# sets the variable in the calling shell. Re-running pg-up reuses the container
# and prints the same line.
pg-up: require-docker
	@running=$$(docker container inspect -f '{{.State.Running}}' $(PG_CONTAINER) 2>/dev/null); \
	if [ -z "$$running" ]; then \
		docker run -d --name $(PG_CONTAINER) \
			-e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=rebac-test -e POSTGRES_DB=rebac_test \
			-p 127.0.0.1::5432 --tmpfs /var/lib/postgresql/data \
			$(PG_IMAGE) >/dev/null || exit 1; \
	elif [ "$$running" != true ]; then \
		docker start $(PG_CONTAINER) >/dev/null || exit 1; \
	fi; \
	echo "Waiting for $(PG_CONTAINER) to accept connections." >&2; \
	ready=0; \
	for _ in $$(seq 1 60); do \
		if docker exec $(PG_CONTAINER) pg_isready -q -h 127.0.0.1 -U postgres -d rebac_test; then \
			ready=1; break; \
		fi; \
		sleep 1; \
	done; \
	if [ $$ready -ne 1 ]; then \
		echo "$(PG_CONTAINER) did not accept connections within 60 s; see docker logs $(PG_CONTAINER)." >&2; \
		exit 1; \
	fi; \
	hostport=$$(docker port $(PG_CONTAINER) 5432/tcp | head -n 1); \
	echo "export REBAC_TEST_POSTGRES_URL=postgresql://postgres:rebac-test@127.0.0.1:$${hostport##*:}/rebac_test"

pg-down:
	@if docker container inspect $(PG_CONTAINER) >/dev/null 2>&1; then \
		docker rm -f $(PG_CONTAINER) >/dev/null && echo "Removed $(PG_CONTAINER)." >&2; \
	else \
		echo "$(PG_CONTAINER) is not running." >&2; \
	fi

# Prerequisite checks. A target that needs PostgreSQL or Docker fails here with
# what is missing; it never skips or falls back to SQLite.
require-postgres:
	@if [ -z "$$REBAC_TEST_POSTGRES_URL" ]; then \
		echo "REBAC_TEST_POSTGRES_URL is not set. Run 'make pg-up' and export the URL it prints." >&2; \
		exit 1; \
	fi
	@uv run --no-sync python -c 'import psycopg' 2>/dev/null || { \
		echo "psycopg is not installed: uv sync --group postgres (keeps the dev group and extras)" >&2; \
		exit 1; \
	}

require-mysql:
	@if [ -z "$$REBAC_TEST_MYSQL_URL" ]; then \
		echo "REBAC_TEST_MYSQL_URL is not set. Export the URL of a running MySQL 8.4 server." >&2; \
		exit 1; \
	fi
	@uv run --no-sync python -c 'import MySQLdb' 2>/dev/null || { \
		echo "mysqlclient is not installed: install libmysqlclient and pkg-config, then uv sync --group mysql" >&2; \
		exit 1; \
	}

require-docker:
	@docker info >/dev/null 2>&1 || { \
		echo "Docker is not available. Start the Docker daemon and retry." >&2; \
		exit 1; \
	}

require-vendor-drivers:
	@uv run --no-sync python -c 'import MySQLdb, psycopg' 2>/dev/null || { \
		echo "The vendor contracts need both drivers: uv sync --group postgres --group mysql" >&2; \
		exit 1; \
	}


ci: check
