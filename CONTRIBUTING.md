# Contributing to Django Smart Ratelimit

Thank you for your interest in contributing to Django Smart Ratelimit. This library provides a high-performance rate limiting solution for the Django ecosystem.

> **Note on Architecture**: This repository contains the open-source core library. It works with cache/memory backends out of the box and also ships an optional Django ORM (database) backend, with the supporting models and migrations, for deployments that prefer SQL persistence over Redis.

## Code of Conduct

By participating in this project, you agree to follow its [Code of Conduct](CODE_OF_CONDUCT.md).

Accessibility problems are bugs here: see [ACCESSIBILITY.md](ACCESSIBILITY.md) for what is covered and how to report one.

## Development Setup

### Prerequisites

- Python 3.9 or higher
- Git
- Optional: Redis, MongoDB and Memcached for the live-backend (e2e) tests,
  which skip when a service is not reachable. A throwaway set in Docker:

  ```bash
  docker run -d --rm -p 6379:6379 redis:7-alpine
  docker run -d --rm -p 27017:27017 mongo:7
  docker run -d --rm -p 11211:11211 memcached:alpine
  ```

### Initial Setup

1. Clone the repository:

   ```bash
   git clone https://github.com/YasserShkeir/django-smart-ratelimit.git
   cd django-smart-ratelimit
   ```

2. Create and activate a virtual environment, then install (`make dev` does
   the install and the hooks):

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   make dev
   ```

   Or manually:

   ```bash
   pip install -e ".[all,dev]"
   pre-commit install
   pre-commit install --hook-type commit-msg
   ```

3. Verify installation:

   ```bash
   make test
   ```

## Command Reference

| Command | Description |
| --- | --- |
| `make dev` | Install the package with every extra and the dev tools, then the hooks |
| `make test` | Run the test suite exactly as CI does: `pytest -m "not benchmark"` |
| `make test-cov` | The same under coverage, with CI's 80% gate |
| `make tox` | The same command across the supported Python and Django versions |
| `make lint` | Run the pre-commit hooks (Black, isort, flake8, mypy, ...) |
| `make format` | Auto-format code using Black and isort |
| `make docs` | Build the documentation with `mkdocs build --strict` |
| `make ci-check` | Run lint, security checks and `test-cov` |
| `make clean` | Clean up build artifacts and cache |

## Testing

The test suite has about 1,500 tests. All contributions must pass tests.

### Test Structure

- `tests/e2e/` -- The main suite: the public API (decorator, middleware, DRF,
  keys, algorithms, observability) against live memory, Redis, MongoDB,
  Memcached and database backends. One file per feature.
- `tests/unit/` -- Pure logic and failure injection: `core/` (decorator,
  middleware, keys, circuit breaker, headers), `backends/`, `algorithms/`,
  `adaptive/`, `models/`, `commands/`, plus pipeline, policy lists, OTel and
  StatsD.
- `tests/integration/` -- Django integration: DRF throttles, analytics, tiers,
  quotas, dynamic rules, concurrency limits.
- `tests/performance/` -- `MetricsCollector` tests.

### Running Tests

There is one test command, and CI runs it on every supported Python and Django
pair:

```bash
pytest -m "not benchmark"      # or: make test
```

- The e2e tests reach Redis, MongoDB and Memcached at `localhost` (or at
  `REDIS_URL`, `MONGODB_URL`, `MEMCACHED_HOST` / `MEMCACHED_PORT`) and skip a
  service that is not reachable. Set `RATELIMIT_E2E_REQUIRE_SERVICES=1` to fail
  instead, as CI does.
- **The suite flushes the Redis database it uses after every test.** That is
  db 15 by default, or the database in `REDIS_URL` when it is set. Do not point
  it at a Redis holding data you want to keep.
- Set `DATABASE_URL=postgresql://...` (and install `psycopg2-binary`) to run
  the database tests on PostgreSQL, as the CI coverage job does; the default
  is in-memory SQLite.
- Pass any pytest selection after the command, for example
  `pytest -m "not benchmark" tests/unit` or `pytest -k memcached`.

### Test Markers

Applied by location: `unit` (`tests/unit/`), `integration`
(`tests/integration/`) and `e2e` (`tests/e2e/`), so `pytest -m unit` runs only
the unit tests. `benchmark` is excluded by the standard command.

## Coding Standards

### Style and Formatting

We enforce PEP 8 with Black and Isort. Run `make format` before committing to auto-fix style issues, and `make lint` to catch issues that auto-formatting cannot fix.

### Type Safety

We use mypy for static type checking. All new functions must have type hints. Do not use `Any` unless absolutely necessary.

## Pull Request Process

1. **Branching**: Create a branch off `main` using the format `type/description` (e.g., `feat/add-new-backend`, `fix/concurrency-bug`).

2. **Commit Messages**: Follow [Conventional Commits](https://www.conventionalcommits.org/) -- `feat:` for new features, `fix:` for bug fixes, `docs:` for documentation, `refactor:` for code restructuring.

3. **Changes**: Write tests for your changes, update documentation if needed, and ensure `make ci-check` passes locally.

4. **Submit**: Open a PR against `main`.

## Backend Contributions

- Keep the core lightweight: do not add dependencies that are not strictly necessary, and gate optional integrations (Redis, MongoDB, DRF, Prometheus, OpenTelemetry) behind optional extras.
- New storage backends must implement the standard `BaseBackend` interface so they are interchangeable with the existing Redis, memory, MongoDB, and database backends.
- The database backend ships its own Django models and migrations; if you change them, include a migration and keep PostgreSQL, MySQL, and SQLite working.

Thank you for contributing.
