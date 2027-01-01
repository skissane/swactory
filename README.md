# swactory

A software factory: a web controller and workers that run coding agents on GitHub issues and pull requests.

## Development

The project uses [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/).
`just --list` lists the recipes.

- `just ci` runs everything that CI's test, build and coverage jobs run.
- `just check` runs every check without fixing anything.
- `just fix` fixes what `just check` finds, where it can.
- `just test` runs the tests.

`just check` and `just fix` need `gh`, logged in, with the [gh-actions-lock](https://github.com/github/gh-actions-lock) extension.

Start the development server and open <http://127.0.0.1:8387/>:

```sh
just run
```

The first run makes a database and an `admin` user and prints that user's password.
Then start a worker in another terminal:

```sh
just run-worker
```

Its agents run in microVMs by default, and staff can change each worker's isolation and concurrency on the Workers page.
To use another port, set `SWACTORY_WEB_PORT` for both.
Both keep their files in the repository, where Git ignores them.
If `gh` is logged in, the server uses its token to check that repositories exist.

### How it works

A portfolio is a named collection of related GitHub repositories, which can belong to different organisations.
Any worker can run jobs for the repositories in any portfolio, and nobody can submit a job for another repository.
Only staff can change portfolios.

On a portfolio dashboard, click a repository's count of open PRs or open issues to see the 20 most recently updated of them below it, and click it again to hide them.
Use **Load more** to see older items.
Swactory fetches these lists on demand and shares them across portfolios for the dashboard cache lifetime, independently of **Refresh now**.
If GitHub is unavailable, Swactory keeps the last results and waits a minute before retrying on request.
Choose **Plan issue**, **Implement issue** or **Review PR** to open an editable New Job form.
The job is queued only when you submit the form.

The controller asks GitHub whether a repository exists before adding it to a portfolio.
For that it needs a token.
Staff can sign it in to GitHub on its GitHub page, if `SWACTORY_GITHUB_CLIENT_ID` names an OAuth App that has device flow, as [the deployment guide](docs/deployment.md#github) describes.
Or it can have a token in `SWACTORY_GITHUB_TOKEN`, or in a file that `SWACTORY_GITHUB_TOKEN_FILE` names, which comes first.
Without one, it checks only that the name looks right.
A fine-grained token needs only read access to metadata, but it covers just one owner's repositories and public ones.
For private repositories of several owners, use a classic token with the `repo` scope, though that can also write to them.
Staff can see what GitHub says about the token on the GitHub page.
Workers don't use this token, so a worker's own login must be able to see the repository too.

The home page lists the jobs, and links to the form that submits one.
A job's page follows its log while it runs, and can cancel it.
Every page needs a login, except the login page itself and `/healthz/`.
Behind Cloudflare Access, it can log people in automatically, as [the deployment guide](docs/deployment.md#cloudflare-tunnel-and-access) describes.

A read-only REST API under `/api/v1/` shows the workers, portfolios, jobs and their logs, and upgrades, but no credentials.
Its lists come as `{"count": ..., "items": [...]}`, in a stable order, and take `limit` and `offset`.
Anyone logged in can read it, and see its docs at `/api/v1/docs`.
A script or service elsewhere reads it through Cloudflare Access with a service token, as [the deployment guide](docs/deployment.md#the-rest-api-through-access) describes.

The Workers page shows each worker's release commit and bundled repoutils version.
It warns when the worker and controller run different commits, but the worker can still take jobs.
Workers running from a checkout show an unknown commit.

A worker calls the API under `/api/worker/` with its own token, which you make in the admin, or with this command:

```sh
uv run python manage.py worker_token my-worker
```

The token is shown only once.
Running the command again replaces it, and `--revoke` takes it away.

To run a worker without `just`, put the token in a file that only you can read:

```sh
uv run swactory worker --controller http://127.0.0.1:8387 --token-file worker-token
```

It runs the `repoutils` of its own environment, the version that `uv.lock` pins, unless `--repoutils` gives another command.
Whether its agents run in microVMs or on the machine itself, and how many jobs it runs at once, are configured per worker on the controller's Workers page.
The worker refuses settings it can't run, such as isolated mode on an Intel Mac, and reports why on the Workers page.
A controller on another machine needs an `https` URL, unless you pass `--allow-http`.
The worker keeps what it hasn't sent in its own SQLite database, so it loses nothing while the controller is down.
Ctrl-C stops its jobs, reports them as failed, and then stops the worker.

[docs/deployment.md](docs/deployment.md) describes how to run the controller, in Docker, and the workers for real.

[AGENTS.md](AGENTS.md) gives the conventions that every change follows.

## Licence

[MIT-0](LICENSE)
