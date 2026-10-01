# `creedspace-hermes` release status

No protected public release workflow exists for this package. The repository
therefore provides local build and verification only. Direct PyPI upload,
repository creation, remote push, or visibility mutation is unsupported.

Future publication requires a separately reviewed workflow that builds once
from an exact commit on `main`, verifies the immutable wheel and source
distribution, uses a dedicated protected environment with least privilege, and
records registry and repository provenance.

## Pre-flight

- `pip install .` in a clean venv exposes the `hermes_agent.plugins` entry point and
  `creedspace.register`.
- `python -m build` produces a clean sdist + wheel; `twine check` passes; the sdist ships
  `plugin.yaml`, the bundled constitution, and `LICENSE`.

## Local package verification

```bash
python -m build
twine check dist/*
```

## Activation evidence

Do not mark the package or installer as shipped until exact package hashes,
protected workflow and environment identities, public registry receipts, and a
clean-install behavioral test have been recorded.
