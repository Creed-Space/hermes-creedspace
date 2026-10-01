# Releasing `creedspace-hermes`

**Maintainer-run.** Every step below needs a maintainer credential (a PyPI API token or
write access to the Creed-Space GitHub org), so a release is run by a maintainer, not
by automation.

One source tree publishes to two channels: this GitHub repo (for `hermes plugins
install`) and PyPI (for `pip install`).

## 1. Pre-flight

- `pip install .` in a clean venv exposes the `hermes_agent.plugins` entry point and
  `creedspace.register`.
- `python -m build` produces a clean sdist + wheel; `twine check` passes; the sdist ships
  `plugin.yaml`, the bundled constitution, and `LICENSE`.

## 2. PyPI (`pip install creedspace-hermes`)

```bash
python -m build                     # -> dist/creedspace_hermes-<version>{.tar.gz,-py3-none-any.whl}
twine check dist/*
twine upload dist/*                 # needs a PyPI API token
```

## 3. GitHub (`hermes plugins install creed-space/hermes-creedspace`)

Push the release commit to `main` of `Creed-Space/hermes-creedspace` (org write
required, 2FA on). The plugin lives at the repo root, so it resolves at the top level.

Then confirm, each in a clean environment, that
`hermes plugins install creed-space/hermes-creedspace --enable` and
`pip install creedspace-hermes` both resolve.

## Supply-chain notes

Publish from a clean checkout; 2FA on PyPI and the GitHub org; reserve the package name
before first release; sign the release (GitHub release + PyPI attestations) if the channel
supports it. The package is dependency-free (stdlib only), which minimizes the attack
surface an installer inherits.
