# Release Guide for Django Smart Ratelimit

`main` is protected: it changes only through merged pull requests whose
required checks have passed. A release is therefore a pull request that bumps
the version, followed by a version tag on its merge commit. Pushing the tag
(`vX.Y.Z`) is what publishes the release.

## Version sources

The version lives in two places, kept equal:

- `pyproject.toml` (`version`)
- `django_smart_ratelimit/__init__.py` (`__version__`)

Tags use the format `vX.Y.Z` (e.g. `v4.12.2`).

## Releasing

### 1. Before you start

- [ ] Everything going into the release is merged to `main`.
- [ ] `CHANGELOG.md` has an `## [Unreleased]` section listing it.
- [ ] Your working tree is clean, and `make ci-check` passes.

### 2. Open the release pull request

```bash
make release VERSION=X.Y.Z
```

This creates a `release/vX.Y.Z` branch from `origin/main`, sets the version in
both files, dates the changelog (the `[Unreleased]` entries become
`## [X.Y.Z] - YYYY-MM-DD`, under a new empty `[Unreleased]`), commits
`release: vX.Y.Z`, pushes the branch and opens the pull request with `gh`. It
never pushes to `main` and never tags.

To do the same by hand: branch from `origin/main` as `release/vX.Y.Z`, make the
three edits, commit, push and open a pull request titled `release: vX.Y.Z`.

### 3. Merge it

Merge the pull request once its checks pass (squash merge, like every other
pull request).

### 4. Tag the merge commit

Check that the merge commit is on `main` and carries the new version, then tag
that commit and push the tag:

```bash
git fetch origin
git log -1 --format='%H %s' origin/main   # the "release: vX.Y.Z (#NNN)" commit
git show origin/main:pyproject.toml | grep '^version'   # version = "X.Y.Z"
git tag -a vX.Y.Z -m "Release vX.Y.Z" <merge commit>
git push origin vX.Y.Z
```

If other pull requests merged after the release pull request, tag the release
merge commit itself, not the tip of `main`.

### 5. What happens automatically

Pushing the `vX.Y.Z` tag runs the `Publish to PyPI` workflow
(`.github/workflows/publish.yml`):

1. Runs the test suite with live Redis, MongoDB and Memcached; nothing is
   published if it fails.
2. Builds the package and runs `twine check`.
3. Publishes to TestPyPI (advisory; failures do not block the release).
4. Publishes to PyPI using `PYPI_API_TOKEN` (with `skip-existing`, so re-running
   for an already-published version is a no-op).
5. Creates the GitHub Release with auto-generated release notes.

No manual PyPI interaction is needed.

### 6. Manual publishing (emergency only)

If the workflow fails and you need to publish by hand, from a checkout of the
tagged commit:

```bash
rm -rf dist/ build/
python3 -m build
python3 -m twine check dist/*
python3 -m twine upload dist/*
```

## Commit messages

Commits follow [Conventional Commits](https://www.conventionalcommits.org/)
(`fix:`, `feat:`, `docs:`, ...). The commitizen `commit-msg` hook installed by
`make dev` checks the format. Version bumps go through the release pull
request above, not `cz bump`, which commits and tags on `main` directly.

## PyPI Links

- **Package**: https://pypi.org/project/django-smart-ratelimit/
- **Test Package**: https://test.pypi.org/project/django-smart-ratelimit/

## GitHub Secrets Required

Make sure these secrets are set in your GitHub repository
(Settings > Secrets and variables > Actions):

1. **PYPI_API_TOKEN** — PyPI API token (starts with `pypi-`), used to publish to
   PyPI.
2. **TEST_PYPI_API_TOKEN** — TestPyPI API token, used for the advisory TestPyPI
   upload (optional; the step continues on error if it is missing).
3. **CODECOV_TOKEN** — used by CI to upload coverage (optional).

> The publish workflow also relies on the automatically provided
> `GITHUB_TOKEN` to create the GitHub Release.

## Installation Commands for Users

```bash
# Basic
pip install django-smart-ratelimit

# With Redis support
pip install django-smart-ratelimit[redis]

# With all optional backends/integrations
pip install django-smart-ratelimit[all]

# With development dependencies
pip install django-smart-ratelimit[dev]

# Upgrade to latest
pip install --upgrade django-smart-ratelimit
```

## Post-Release Tasks

After each release:

- [ ] Verify the package appears on PyPI
- [ ] Test installation: `pip install django-smart-ratelimit`
- [ ] Verify the GitHub Release was created with correct notes
- [ ] Update any documentation that references version numbers

## Troubleshooting

### Common Issues

1. **Upload Failed**: Check the `PYPI_API_TOKEN` secret is correct.
2. **Version Conflict**: Ensure the version number is unique. The publish job
   uses `skip-existing`, so an already-published version is silently skipped.
3. **Build Failed**: Check `pyproject.toml` syntax.
4. **Wrong or missing changelog**: the release pull request only dates the
   `[Unreleased]` section; check it lists everything before merging.
5. **Tag on the wrong commit**: cancel the `Publish to PyPI` run in GitHub
   Actions while its test job is still running, delete the tag
   (`git push --delete origin vX.Y.Z`), then tag the release merge commit.

### Getting Help

- Check the GitHub Actions logs for build/publish errors.
- Review the PyPI upload logs.
- Verify all required files are included in the build (`twine check dist/*`).
