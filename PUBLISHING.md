# Publishing `creedspace-hermes` (staged for the operator)

**Human-gated.** Every step below needs a credential only the operator has (PyPI token,
GitHub org write). An agent must not run these autonomously. This file is the "one
command each" hand-off; the in-repo copy stays the source of truth.

Per decision **D1** (both): a standalone GitHub repo (for `hermes plugins install`) **and**
a PyPI package (for `pip install`), from the same source (this directory).

## 0. Pre-flight (already verified in-repo)

- `pip install .` in a clean venv exposes the `hermes_agent.plugins` entry point and
  `creedspace.register` (see commit "feat(hermes-plugin): pip/entry-point packaging").
- `python -m build` produces a clean sdist + wheel; `twine check` passes; the sdist ships
  `plugin.yaml`, the bundled constitution, and `LICENSE`.

## 1. PyPI (`pip install creedspace-hermes`)

```bash
cd integrations/hermes/creedspace
python -m build                     # -> dist/creedspace_hermes-0.1.0{.tar.gz,-py3-none-any.whl}
twine check dist/*
# Reserve the name early to prevent squatting; enable 2FA on the PyPI account first.
twine upload dist/*                 # needs a PyPI API token
```

## 2. GitHub repo (`hermes plugins install creed-space/hermes-creedspace`)

Create `Creed-Space/hermes-creedspace` (org write required, 2FA on). The plugin dir
contents become the **repo root** so the plugin resolves at the top level:

```bash
# from a clean checkout of this repo:
rsync -a --exclude __pycache__ --exclude '*.egg-info' --exclude dist \
  integrations/hermes/creedspace/ /tmp/hermes-creedspace/
cd /tmp/hermes-creedspace && git init && git add -A \
  && git commit -m "creedspace hermes plugin 0.1.0" \
  && git remote add origin git@github.com:Creed-Space/hermes-creedspace.git \
  && git push -u origin main
```

Then confirm `hermes plugins install creed-space/hermes-creedspace --enable` resolves in a
clean environment.

## 3. After it resolves

- Edit `README.md`: remove the "NOT YET PUBLISHED" markers from the registry/PyPI lines.
- Flip the "coming" rows for the install in `integrations/README.md` and
  `docs-site/guides/agent-framework-integrations.md` to shipped.
- Submit the agentskills.io / ClawHub listings (Phase A3/A4 drafts) once the install
  string is live.

## Supply-chain notes

Publish from a clean checkout; 2FA on PyPI and the GitHub org; reserve the package name
before first release; sign the release (GitHub release + PyPI attestations) if the channel
supports it. The package is dependency-free (stdlib only), which minimises the attack
surface an installer inherits.
