.PHONY: help install dev test test-cov lint format security ci-check tox docs build clean upload upload-test current-version check-versions release

# Commands run in whatever environment is active (a virtualenv with
# `make install` done). The test commands are the ones CI runs.
PYTHON ?= python
TEST_ARGS ?= -m "not benchmark"

CYAN := \033[0;36m
NC := \033[0m

help:
	@echo "Available commands:"
	@echo ""
	@echo "  $(CYAN)Setup:$(NC)"
	@echo "    install         Install the package with every extra and the dev tools"
	@echo "    dev             install, then the pre-commit hooks"
	@echo ""
	@echo "  $(CYAN)Testing:$(NC)"
	@echo "    test            Run the suite as CI does: pytest -m \"not benchmark\""
	@echo "    test-cov        The same, under coverage, with CI's 80% gate"
	@echo "    tox             The same command across the tox Python/Django envs"
	@echo ""
	@echo "  $(CYAN)Quality:$(NC)"
	@echo "    lint            pre-commit run --all-files (black, isort, flake8, mypy, ...)"
	@echo "    format          black + isort"
	@echo "    security        bandit and pip-audit"
	@echo "    ci-check        lint, security and test-cov"
	@echo "    docs            mkdocs build --strict"
	@echo ""
	@echo "  $(CYAN)Build & release:$(NC)"
	@echo "    build           Build the sdist and wheel and run twine check"
	@echo "    release         Release a new version (see RELEASE_GUIDE.md)"
	@echo "    clean           Remove build artifacts"
	@echo ""
	@echo "  The e2e tests use live Redis, MongoDB and Memcached when they are"
	@echo "  reachable and skip them otherwise. They flush the Redis database they"
	@echo "  use (db 15 unless REDIS_URL says otherwise): see CONTRIBUTING.md."

install:
	$(PYTHON) -m pip install -e ".[all,dev]"

dev: install
	pre-commit install
	pre-commit install --hook-type commit-msg

test:
	$(PYTHON) -m pytest $(TEST_ARGS)

test-cov:
	$(PYTHON) -m coverage run --branch -m pytest $(TEST_ARGS)
	$(PYTHON) -m coverage report --fail-under=80

tox:
	tox

lint:
	pre-commit run --all-files

format:
	$(PYTHON) -m black .
	$(PYTHON) -m isort .

security:
	bandit -r django_smart_ratelimit/
	pip-audit

ci-check: lint security test-cov

docs:
	mkdocs build --strict

build: clean
	$(PYTHON) -m build
	$(PYTHON) -m twine check dist/*

clean:
	rm -rf build/ dist/ site/ *.egg-info/ htmlcov/ .coverage .pytest_cache/ .mypy_cache/
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete

upload: build
	twine upload dist/*

upload-test: build
	twine upload --repository testpypi dist/*

# Get current version
current-version:
	@$(PYTHON) -c "import django_smart_ratelimit; print(f'Current version: {django_smart_ratelimit.__version__}')"

# Check all version references in the project
check-versions:
	@echo "Checking version references across all files:"
	@echo "django_smart_ratelimit/__init__.py:"
	@grep "__version__" django_smart_ratelimit/__init__.py
	@echo "pyproject.toml (version):"
	@grep "^version = " pyproject.toml
	@echo "CHANGELOG.md (latest):"
	@head -15 CHANGELOG.md | grep -E "^\## \[" | head -2

# Release, step 1 of 2: open the release PR.
# Usage: make release VERSION=X.Y.Z
# From origin/main this creates release/vX.Y.Z, sets the version in
# pyproject.toml and django_smart_ratelimit/__init__.py, dates the CHANGELOG's
# [Unreleased] section as [X.Y.Z], commits, pushes the branch and opens a PR.
# It never pushes to main and never tags: main only changes through a merged
# PR, and the tag comes after the merge (step 2, see RELEASE_GUIDE.md).
release:
	@echo "$(VERSION)" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$$' || \
		{ echo "Usage: make release VERSION=X.Y.Z"; exit 1; }
	@test -z "$$(git status --porcelain)" || \
		{ echo "Working tree is not clean:"; git status --short; exit 1; }
	@grep -q '^## \[Unreleased\]' CHANGELOG.md || \
		{ echo "CHANGELOG.md has no '## [Unreleased]' section"; exit 1; }
	git fetch origin main
	git switch -c release/v$(VERSION) origin/main
	perl -pi -e 's/^version = ".*"/version = "$(VERSION)"/' pyproject.toml
	perl -pi -e 's/^__version__ = ".*"/__version__ = "$(VERSION)"/' django_smart_ratelimit/__init__.py
	perl -pi -e 's/^## \[Unreleased\]$$/## [Unreleased]\n\n## [$(VERSION)] - '"$$(date +%Y-%m-%d)"'/' CHANGELOG.md
	@grep -q '^version = "$(VERSION)"' pyproject.toml && \
		grep -q '^__version__ = "$(VERSION)"' django_smart_ratelimit/__init__.py && \
		grep -q '^## \[$(VERSION)\] - ' CHANGELOG.md || \
		{ echo "Version update failed; inspect the diff"; exit 1; }
	git commit -am "release: v$(VERSION)"
	git push -u origin release/v$(VERSION)
	gh pr create --base main --title "release: v$(VERSION)" \
		--body "Bumps the version to $(VERSION) and dates the changelog. Merge once the checks pass, then tag the merge commit (RELEASE_GUIDE.md, step 2)."
	@echo ""
	@echo "Next: merge the PR once its checks pass, then tag the merge commit:"
	@echo "  git fetch origin && git log -1 --format='%H %s' origin/main"
	@echo "  git tag -a v$(VERSION) -m 'Release v$(VERSION)' <merge commit>"
	@echo "  git push origin v$(VERSION)"
