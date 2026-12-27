# swactory

Replace this sentence with a one-line description of the project.

## Development

The project uses [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/).
`just --list` lists the recipes.

- `just ci` runs everything that CI's test, build and coverage jobs run.
- `just check` runs every check without fixing anything.
- `just fix` fixes what `just check` finds, where it can.
- `just test` runs the tests.

`just check` and `just fix` need `gh`, logged in, with the [gh-actions-lock](https://github.com/github/gh-actions-lock) extension.

To try it, start the development server, and open <http://127.0.0.1:8000/>:

```sh
just run
```

The first time, it makes a database and an `admin` user, and prints that user's password.
Then start a worker in another terminal, naming a repository that it may run jobs for:

```sh
just run-worker owner/name
```

Its agents run in microVMs, or on this machine, with its credentials, if you add `--on-host`.
Both keep their files in the current directory, where Git ignores them.

### How it works

The home page lists the jobs, and links to the form that submits one.
A job's page follows its log while it runs, and can cancel it.
Every page needs a login, except the login page itself and `/api/health`.

A worker calls the API under `/api/worker/` with its own token, which you make in the admin, or with this command:

```sh
uv run python manage.py worker_token my-worker
```

The token is shown only once, and running the command again replaces it, or with `--revoke` takes it away.

To run a worker without `just`, put the token in a file that only you can read, and name each repository that it may run jobs for:

```sh
uv run swactory worker --controller http://127.0.0.1:8000 --token-file worker-token --repository owner/name --isolate
```

It needs `repoutils` on its `PATH`, or a command for it in `--repoutils`.
With `--isolate` its agents run in microVMs, and with `--on-host` they run on the machine itself, with its credentials.
These options belong to the worker's owner, so the controller can't change them.
A controller on another machine needs an `https` URL, unless you pass `--allow-http`.
The worker keeps what it hasn't sent in its own SQLite database, so it loses nothing while the controller is down.
Ctrl-C stops its jobs, reports them as failed, and then stops the worker.

In production, gunicorn serves `swactory.wsgi`, with `DJANGO_SECRET_KEY` and `DJANGO_ALLOWED_HOSTS` set.
`swactory collectstatic` first gathers the static files that it serves.

[AGENTS.md](AGENTS.md) gives the conventions that every change follows.

## Licence

[MIT-0](LICENSE)
