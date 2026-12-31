set minimum-version := '1.58.0'

# The development server's port, which is SW in ASCII, and avoids the clashes of Django's 8000.
# `just port=9000 run` changes it, and so does SWACTORY_WEB_PORT, for `run-worker` too.
port := env('SWACTORY_WEB_PORT', '8387')

# Runs repoutils from the repoutils dependency group alone, without the project
# or its dev group, which the standard recipes that run repoutils don't need.
repoutils := "uv run --project " + quote(justfile_directory()) + " --only-group repoutils repoutils"

# Dummy assignment, so every recipe run sets up the repo's local Git config
# (see `repoutils git-config-setup`). `eager` makes just evaluate it even though
# nothing uses it, whether or not `set lazy` is on (casey/just#3759). It runs
# before any recipe, so its `uv run` must not update a stale uv.lock (`--frozen`
# and `--no-project` stop it), which `just lock-check` would then miss.
eager _ := shell('uv run --frozen --only-group repoutils repoutils git-config-setup')

# List available recipes
default:
    @just --list

# Check that uv.lock is up to date with pyproject.toml
lock-check:
    uv lock --check

# Sync dependencies (including dev group)
sync:
    uv sync --group dev

# Run the development server (DEBUG on, database and secret key in the repo root, GitHub token from `gh`), making an admin user the first time
run *args:
    uv run python manage.py migrate --noinput
    uv run python manage.py ensure_superuser
    SWACTORY_GITHUB_TOKEN="${SWACTORY_GITHUB_TOKEN:-$(gh auth token 2>/dev/null)}" uv run python manage.py runserver {{ quote(port) }} {{ args }}

# Run a worker for the development server, which `just run` starts (add --on-host to run agents on this machine, not in microVMs)
[positional-arguments]
run-worker *args='--isolate':
    #!/usr/bin/env bash
    set -euo pipefail
    SWACTORY_WORKER_TOKEN="$(uv run python manage.py worker_token development --verbosity 0)"
    export SWACTORY_WORKER_TOKEN
    exec uv run swactory worker --controller http://127.0.0.1:{{ quote(port) }} --directory .worker "${@:---isolate}"

# Check that compose/compose.yaml is valid with compose/example.env's values
compose-check:
    docker compose --env-file compose/example.env -f compose/compose.yaml config --quiet

# Build the controller's container image
docker-build:
    docker build --build-arg SWACTORY_COMMIT_ID="$(git rev-parse HEAD)" -t swactory .

# Start the image from docker-build as the web service, and check /healthz/ and a hashed static file answer through the published port
docker-smoke:
    #!/usr/bin/env sh
    set -eu
    name=swactory-smoke
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker run -d --name "$name" -p 127.0.0.1::8387 --read-only --tmpfs /tmp --cap-drop ALL swactory \
      sh -c 'python manage.py migrate_with_backup && exec gunicorn swactory.wsgi --config python:swactory.gunicorn_conf --bind 0.0.0.0:8387 --worker-tmp-dir /dev/shm --no-control-socket' >/dev/null
    trap 'status=$?; [ "$status" -eq 0 ] || { docker logs "$name"; docker inspect -f "{{{{json .State}}" "$name"; }; docker rm -f "$name" >/dev/null' EXIT
    url="http://$(docker port "$name" 8387/tcp | head -n 1)"
    i=0
    until curl -fs -o /dev/null "$url/healthz/"; do
      if [ "$(docker inspect -f '{{{{.State.Running}}' "$name")" != true ]; then
        echo "docker-smoke: the container exited" >&2
        exit 1
      fi
      i=$((i + 1))
      if [ "$i" -ge 60 ]; then
        echo "docker-smoke: no healthy response from $url" >&2
        exit 1
      fi
      sleep 1
    done
    # The page names its stylesheet by its contents' hash, so a browser never keeps an old one.
    css="$(curl -fsS "$url/login/" | grep -o '/static/core/app\.[0-9a-f]\{12\}\.css' | head -n 1)"
    if [ -z "$css" ]; then
      echo "docker-smoke: the login page doesn't name a hashed stylesheet" >&2
      exit 1
    fi
    curl -fsS -o /dev/null "$url$css"
    echo "docker-smoke: OK"

# Run the test suite
test:
    uv run --group dev pytest -q

# Run the test suite with coverage, printing a report and writing coverage.xml
coverage *args:
    uv run --group dev pytest -q --cov --cov-report=term-missing --cov-report=xml {{ args }}

# Run coverage, then report coverage of the lines changed since base
patch-coverage base='': coverage (diff-cover base)

# Report coverage of the lines changed since base (default: origin/$GITHUB_BASE_REF if set, else the default branch) from an existing coverage.xml (extra args go to diff-cover)
diff-cover base='' *args:
    uv run --group dev diff-cover coverage.xml --compare-branch={{ quote(if base != '' { base } else if env('GITHUB_BASE_REF', '') != '' { 'origin/' + env('GITHUB_BASE_REF') } else { 'origin/main' }) }} --branch-coverage {{ args }}

# Post a patch coverage report (default patch-coverage.md) to a PR as a comment, or update the existing one (--output <file> writes it there instead)
[positional-arguments]
patch-coverage-post *args:
    {{ repoutils }} post-patch-coverage "$@"

# Post the coverage in coverage.xml (and --patch-report) as commit statuses on a commit (argument: its SHA)
[positional-arguments]
coverage-status-post *args:
    {{ repoutils }} post-coverage-status "$@"

# Wait (up to 10 minutes) for a PR base commit's coverage/project status: arguments are owner/repo and the base SHA
[positional-arguments]
wait-for-base-coverage *args:
    {{ repoutils }} wait-for-base-coverage "$@"

# List files over the line limit as Markdown, or post that to a PR (--post <PR>)
[positional-arguments]
long-files *args:
    {{ repoutils }} long-files "$@"

# List the configured strings the lines added since a base have, or post that to a PR (--post <PR>)
[positional-arguments]
added-strings *args:
    {{ repoutils }} added-strings "$@"

# The header shows SWACTORY_COMMIT_ID, so it's set to SCREENSHOTS_COMMIT_ID, or
# HEAD if that's unset; CI's take-screenshots action sets that to a PR's head
# commit, because on a PR actions/checkout checks out a merge commit.
# Take the screenshots that `screenshots-post` posts, into the screenshots directory
screenshots:
    SWACTORY_COMMIT_ID="${SCREENSHOTS_COMMIT_ID:-$(git rev-parse HEAD)}" uv run --group screenshots python scripts/screenshots.py

# Check that the screenshots directory has nothing tracked but a .gitignore that ignores everything else in it
screenshots-dir-check:
    {{ repoutils }} check-screenshots-dir

# Post the screenshots directory's PNGs to a PR as a comment, or update the existing one
[positional-arguments]
screenshots-post *args:
    {{ repoutils }} post-screenshots "$@"

# Lint the templates with djlint (see pyproject.toml's [tool.djlint])
templates-lint:
    uv run --group dev djlint --lint .

# djlint --reformat exits 1 when it changes a file, so then check the result
# instead, which fails only if something is still wrong.
# Format the templates with djlint
templates-fmt:
    uv run --group dev djlint --reformat . || uv run --group dev djlint --check .

# Check the templates are formatted with djlint, without changing them
templates-fmt-check:
    uv run --group dev djlint --check .

# Lint with ruff, failing on any warning too, as ruff only warns about such
# things as an invalid noqa directive (see `repoutils ruff-check --help`)
lint:
    uv run --group dev repoutils ruff-check .

# Lint with ruff, applying its autofixes and carrying on past the findings it can't fix, which `just lint` reports
lint-fix:
    uv run --group dev ruff check --fix --exit-zero .

# Format code with ruff
fmt:
    uv run --group dev ruff format .

# Check code is formatted, without changing it
fmt-check:
    uv run --group dev ruff format --check .

# Format justfile using just's built-in formatter
just-fmt:
    {{ quote(just_executable()) }} --justfile {{ quote(justfile()) }} --fmt

# Check that the justfile is formatted according to just's built-in formatter
just-fmt-check:
    {{ quote(just_executable()) }} --justfile {{ quote(justfile()) }} --fmt --check

# Type-check src, install and tests with mypy (strict; see pyproject.toml's [tool.mypy])
mypy:
    uv run --group dev mypy

# Type-check src and tests with pyright (strict; see pyproject.toml's [tool.pyright])
pyright:
    uv run --group dev pyright

# Check the code for copy-pasted blocks with pylint (see pyproject.toml's [tool.repoutils.duplicate-code])
duplicate-code-check:
    uv run --group dev repoutils check-duplicate-code

# Lint the GitHub Actions workflows with jactionlint
lint-workflows:
    uv run --group dev jactionlint

# Check Git-tracked text files for trailing whitespace and bad line endings
whitespace-check:
    {{ repoutils }} check-whitespace

# Check AGENTS.md, README.md and docs/**/*.md stay one sentence per line
sentence-per-line-check:
    {{ repoutils }} check-sentence-per-line

# Check relative links in AGENTS.md, README.md and docs/**/*.md point at files and headings that exist
links-check:
    {{ repoutils }} check-links

# Check AGENTS.md, README.md and docs/**/*.md prose for doubled spaces between words
doubled-spaces-check:
    {{ repoutils }} check-doubled-spaces

# Collapse doubled spaces between words in AGENTS.md, README.md and docs/**/*.md prose to one space
doubled-spaces-fix:
    {{ repoutils }} check-doubled-spaces --fix

# Check AGENTS.md, README.md and docs/**/*.md prose for long, clause-heavy sentences, or too many short ones
prose-check:
    {{ repoutils }} check-prose

# Check that .git-blame-ignore-revs lists only full hashes of commits in the target's history (default: $BLAME_IGNORE_REVS_TARGET, else a PR's base, as a PR's own commits are lost when it's squash-merged, else HEAD)
blame-ignore-revs-check target="":
    {{ repoutils }} check-blame-ignore-revs {{ if target == "" { "" } else { quote(target) } }}

# Check uv and just pins, action-ref consistency across workflows and local actions, and action versions against uv.lock (including Markdown files)
check-pins:
    {{ repoutils }} check-pins

# Update outdated action version references in Markdown files and local composite actions
pins-fix:
    {{ repoutils }} check-pins --fix

# Check that every actions/checkout step sets persist-credentials, so none keeps its token by default
check-checkout-credentials:
    {{ repoutils }} check-checkout-credentials

# Check that the workflows use exactly the secrets pyproject.toml lists
secrets-workflows-check:
    {{ repoutils }} secrets check-workflows

# Check that the workflows use exactly the variables pyproject.toml lists
variables-workflows-check:
    {{ repoutils }} variables check-workflows

# Check that the justfile has the standard recipes, and that check, fix, ci and patch-coverage reach the standard ones
check-justfile:
    {{ repoutils }} check-justfile --just {{ quote(just_executable()) }} --justfile {{ quote(justfile()) }}

# Check that the project has the standard GitHub Actions workflows, with their names and the repoutils actions they use
check-workflows:
    {{ repoutils }} check-workflows

# Check that .github/dependabot.yml has the standard updates, with their labels and ignores
check-dependabot:
    {{ repoutils }} check-dependabot

# Check that pyproject.toml enables and configures repoutils' hatchling build hooks
check-build-hooks:
    {{ repoutils }} check-build-hooks

# Check that pyproject.toml has a repoutils dependency group, holding only repoutils, that dev includes
check-repoutils-group:
    {{ repoutils }} check-repoutils-group

# Check that pyproject.toml defines the labels that a repoutils project needs
check-labels:
    {{ repoutils }} check-labels

# Check that AGENTS.md is no larger than the 32 KiB that Codex reads
check-agents-md:
    {{ repoutils }} check-agents-md

# Check `secrets export` round-trips made-up secrets through age (on the PATH), also encrypting to the GitHub key given as USER/SHA256:FINGERPRINT
secrets-export-test $SECRETS_EXPORT_KEY='':
    {{ repoutils }} secrets export --self-test ${SECRETS_EXPORT_KEY:+--github-key "$SECRETS_EXPORT_KEY"}

# Check the GitHub settings that pyproject.toml declares (labels, rulesets, environments, ...); needs an admin token, so CI doesn't run it
[positional-arguments]
github-settings-check *args:
    {{ repoutils }} github-settings check "$@"

# Apply the GitHub settings that pyproject.toml declares, creating what's missing; needs an admin token
[positional-arguments]
github-settings-ensure *args:
    {{ repoutils }} github-settings ensure "$@"

# Run the Inspect Secrets workflow on the default branch and print what it found about each secret (token types, owners, expiry); needs a token with Actions write access
[positional-arguments]
inspect-secrets *args:
    {{ repoutils }} secrets inspect-remote "$@"

# Run the Export Secrets workflow on the default branch, decrypt its export with your SSH key, print it and delete the artifacts; needs a token with Actions write access
[positional-arguments]
export-secrets *args:
    {{ repoutils }} secrets export-remote "$@"

# Check that uv.lock only has wheels for supported OS/CPU combinations
lock-platforms-check:
    {{ repoutils }} check-lock-platforms

# Check that dependency minimums in pyproject.toml match uv.lock
requirements-check:
    {{ repoutils }} requirements-min-versions check

# Rewrite dependency minimums in pyproject.toml to the versions in uv.lock, and re-lock, as uv.lock records them
requirements-fix:
    {{ repoutils }} requirements-min-versions fix
    uv lock

# Run all checks, without fixing anything or running tests
check: lint fmt-check just-fmt-check mypy duplicate-code-check lint-workflows actions-lock-check whitespace-check sentence-per-line-check links-check doubled-spaces-check prose-check blame-ignore-revs-check check-pins check-checkout-credentials secrets-workflows-check variables-workflows-check check-justfile check-workflows check-dependabot check-build-hooks check-repoutils-group check-labels check-agents-md lock-platforms-check requirements-check screenshots-dir-check templates-lint templates-fmt-check

# Check .github/workflows/actions.lock pins every action the workflows use, transitive ones included, to a commit that still verifies upstream (needs gh, logged in, with the github/gh-actions-lock extension)
actions-lock-check:
    gh actions-lock --verify

# Pin every action the workflows use in .github/workflows/actions.lock, relocking if verification fails (needs gh, logged in, with the github/gh-actions-lock extension)
actions-lock:
    {{ repoutils }} actions-lock

# Reformat code, autofix lint issues, sync dependency minimums, collapse doubled spaces in prose, update action references and update actions.lock
fix: fmt just-fmt templates-fmt lint-fix requirements-fix doubled-spaces-fix pins-fix actions-lock

# Run everything CI's build, test and coverage jobs run (except the PR-only patch coverage), on this machine's Python and OS
ci: lock-check sync check coverage compose-check docker-build docker-smoke
