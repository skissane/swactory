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

To run the development server, first creating the database and a user to log in as:

```sh
export DJANGO_DEBUG=true DJANGO_SECRET_KEY=dev
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

Every page needs a login, except the login page itself and `/api/health`.

A worker calls the API under `/api/worker/` with its own token, which you make in the admin, or with this command:

```sh
uv run python manage.py worker_token my-worker
```

The token is shown only once, and running the command again replaces it, or with `--revoke` takes it away.

In production, gunicorn serves `swactory.wsgi`, with `DJANGO_SECRET_KEY` and `DJANGO_ALLOWED_HOSTS` set.

[AGENTS.md](AGENTS.md) gives the conventions that every change follows.

## Licence

[MIT-0](LICENSE)
