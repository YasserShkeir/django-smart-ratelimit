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

# Release workflow - Automated version bump and tag creation
# Usage: make release VERSION=0.8.9
# Prerequisites:
#   1. Update CHANGELOG.md manually before running
#   2. Ensure working tree is clean
#   3. Ensure you're on main branch
# This will:
#   1. Update version in all files
#   2. Commit the version bump
#   3. Push commit to origin/main
#   4. Create and push tag (triggers PyPI publish via GitHub Actions)
release:
	@if [ -z "$(VERSION)" ]; then \
		echo "❌ Error: VERSION not specified."; \
		echo "Usage: make release VERSION=0.8.9"; \
		exit 1; \
	fi
	@echo "🔍 Pre-flight checks..."
	@if [ "$$(git branch --show-current)" != "main" ]; then \
		echo "❌ Error: Not on main branch. Switch to main first."; \
		exit 1; \
	fi
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "❌ Error: Working tree is not clean. Commit or stash changes first."; \
		git status --short; \
		exit 1; \
	fi
	@echo "✅ On main branch and working tree is clean"
	@echo ""
	@echo "📝 Updating version to $(VERSION)..."
	@sed -i '' 's/__version__ = ".*"/__version__ = "$(VERSION)"/' django_smart_ratelimit/__init__.py
	@sed -i '' 's/^version = ".*"/version = "$(VERSION)"/' pyproject.toml
	@echo "✅ Version updated in all files"
	@echo ""
	@echo "📦 Committing version bump..."
	@git add django_smart_ratelimit/__init__.py pyproject.toml
	@git commit -m "bump: version $(VERSION)"
	@echo "✅ Version bump committed"
	@echo ""
	@echo "⬆️  Pushing commit to origin/main..."
	@git push origin main
	@echo "✅ Commit pushed"
	@echo ""
	@echo "🏷️  Creating and pushing tag v$(VERSION)..."
	@git tag -a v$(VERSION) -m "Release v$(VERSION)"
	@git push origin v$(VERSION)
	@echo "✅ Tag v$(VERSION) pushed"
	@echo ""
	@echo "=========================================="
	@echo "🎉 Release $(VERSION) completed successfully!"
	@echo "=========================================="
	@echo ""
	@echo "📋 Next steps:"
	@echo "  1. Monitor GitHub Actions: https://github.com/YasserShkeir/django-smart-ratelimit/actions"
	@echo "  2. The tag push will trigger automatic PyPI publication"
	@echo "  3. Verify on PyPI: https://pypi.org/project/django-smart-ratelimit/"
	@echo "  4. (Optional) Create GitHub Release: https://github.com/YasserShkeir/django-smart-ratelimit/releases/new?tag=v$(VERSION)"
