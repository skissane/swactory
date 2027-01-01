# AGENTS.md

This file gives guidance to AI coding assistants that work on this repository.

`CLAUDE.md` is a symbolic link to this file, so edit `AGENTS.md` itself.
Where `CLAUDE.md` is a copy instead, as on Windows without Developer Mode, copy `AGENTS.md` over it after each change.

This file and `README.md` are written one sentence per line, which `just sentence-per-line-check` checks.

## What this is

A software factory: a web controller and workers that run coding agents on GitHub issues and pull requests.

## Layout

- `src/swactory/` is the package.
  It's a Django project, with its settings in `settings.py`, its URLs in `urls.py` and its APIs, made with django-ninja, in `api/`.
  `api/__init__.py` there is the API under `/api/`, which holds the workers' API, and `api/v1.py` the read-only REST API under `/api/v1/`, as netrecon has.
  `api/registry.py` there decides what the REST API shows of each model, so a new model or field needs an entry there, and credentials never go in a schema.
- `src/swactory/core/` is its first Django app, which holds the portfolios of repositories, the queue of jobs and the workers that run them.
  Only `jobs.py` there may make a job or change its status, so that every change is checked.
  `github.py` there calls the GitHub API, which must never happen in a transaction, as that stops every other write.
  `worker_api.py` there is the API that workers call, with the tokens of `worker_tokens.py`.
  `admin_site.py` there is the admin site, which `src/swactory/apps.py` installs in place of Django's.
  `views.py` there has the pages, which poll for changes with htmx, a copy of which is in `static/core/vendor/`.
  Log lines and results come from agents and GitHub, so never mark them as safe in a template.
- `src/swactory/worker/` is the `swactory worker` command, which uses nothing from Django or from `core`.
  `runner.py` there sees one job through, `process.py` runs repoutils, and `store.py` keeps what the controller hasn't confirmed.
  Stop repoutils only with SIGINT, as SIGTERM leaves its agent running.
  `install.py` there is `swactory worker-install`.
  It installs a worker from a read-only release of one commit in `~/.local/share/swactory-worker/releases/`, as a systemd user unit or a launchd agent.
  It also holds `swactory worker-service`, which the launchd agent runs.
- `src/swactory/protocol.py` holds what the controller and its workers share, and uses nothing from Django.
- `manage.py` runs Django's management commands, as does the `swactory` command, which also runs and installs the worker.
- `tests/` holds the tests, which `just test` runs.
- `scripts/screenshots.py` takes the screenshots of each page that CI posts to a pull request, so add new pages to it.
- `install/` holds the scripts that install and upgrade the controller.
  They run on the host's own Python, with only the standard library, so keep them working on Python 3.12.
  The image carries `install/` and `compose/compose.yaml`.
  `install.py` copies them out to `/opt/swactory/releases/<commit>` and runs from there, so the host never runs a checkout's scripts.
  `install_worker.py` there only moves a worker installed from a checkout to `swactory worker-install`.
  `tests/fixtures/upgrade_before_releases.py.txt` is `upgrade.py` as it was before releases, which the test of the switch from a checkout runs.
  `docs/deployment.md` describes them.
- `compose/` holds the Compose file that `install.py` installs, and an example of the settings that it writes.
- `Dockerfile` builds the controller's image, which CI tests and, on `main`, publishes.
  Workers don't use it.
- `justfile` holds the recipes that CI runs, which `just --list` lists.
- `.github/workflows/` holds the GitHub Actions workflows.

## Following netrecon

Swactory follows [netrecon](https://github.com/skissane/netrecon) in how it's installed, configured and run.
Before you add something like that, see how netrecon does it.
Do it differently only where swactory's requirements or architecture need it, and say why in the pull request.
Workers have no equivalent in netrecon, and don't run in Docker.

## Commands

`just run` starts the development server, and `just run-worker` starts a worker for it.
Run `just ci` before you open a pull request.
It runs `just check`, the tests and the coverage report, as CI does.
`just fix` reformats the code and fixes what it can of what `just check` finds.

The code is type-checked with mypy in strict mode, with the django-stubs plugin, so new code needs full type annotations.
`just check` doesn't run pyright, as pyright doesn't understand Django's model and manager types.
A warning in a test fails it.

The settings come from the `SWACTORY_*` environment variables that `settings.py` reads, so never commit a secret.
The tests set their own values in `tests/conftest.py`.

Most of the checks come from [repoutils](https://github.com/sjktools/repoutils), whose settings are in `[tool.repoutils]` in `pyproject.toml`.
