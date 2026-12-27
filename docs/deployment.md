# Deployment

The controller is a web server that keeps the queue of jobs, and one machine runs it, in Docker.
Any number of workers run the jobs, on that machine or on others, and call the controller over HTTP.
Workers run on their machines directly, not in Docker.
These steps are for Linux with systemd.

## The controller

Install [Docker](https://docs.docker.com/engine/install/) with its Compose plugin.
Then clone the repository and run the installer:

```sh
git clone https://github.com/skissane/swactory
sudo swactory/deploy/install-controller
```

It pulls the image that CI built from the commit that's checked out, so CI must have finished with that commit.
To build the image on this machine instead, add `--build`.
It then starts the controller as the `swactory` systemd service, and prints the password of the `admin` user, once.

| Path | Holds |
| --- | --- |
| `/etc/swactory/controller.env` | The settings, with a secret key that the installer made |
| `/etc/swactory/compose.yaml`, `/etc/swactory/image.env` | What Docker runs, which each install replaces |
| `/var/lib/swactory` | The database and its backups |

After you change the settings, run `sudo systemctl restart swactory`.
Set `SWACTORY_GITHUB_TOKEN` there so that the controller can check that repositories exist, as the [README](../README.md#how-it-works) describes.
`SWACTORY_PORT` replaces the port, which is 8387.

`deploy/manage` runs a management command in the container.
For example, this changes the password of `admin`:

```sh
sudo swactory/deploy/manage changepassword admin
```

## Reaching it from other machines

The controller listens only on its own machine.
Never open it to a network over plain HTTP, which would show passwords and workers' tokens to that network.

### An SSH tunnel

This suits one person's browser, and needs no setup on the controller:

```sh
ssh -N -L 8387:127.0.0.1:8387 controller.example.com
```

While it runs, open <http://127.0.0.1:8387/>.
A worker can use a tunnel too, but only works while the tunnel is up.

### HTTPS

This suits workers on other machines.
Run a proxy on the controller's machine that has a certificate, passes on the `Host` header and sets `X-Forwarded-Proto` to `https`.
[Caddy](https://caddyserver.com/) does all three, with this as its `Caddyfile`:

```text
swactory.example.com {
    reverse_proxy 127.0.0.1:8387
}
```

Then change these lines of `/etc/swactory/controller.env`, and restart the controller:

```sh
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,swactory.example.com
DJANGO_HTTPS=true
```

`DJANGO_HTTPS` makes browsers send the login cookie only over HTTPS, so some browsers can't then log in through an SSH tunnel.
Anyone who can log in can run agents on your repositories, so keep the site on a private network or behind another login where you can.
Workers must still get through any login that you put in front of `/api/worker/`.

## A worker

A worker runs as your own user, so that it has your `gh` login and your agents.
On its machine, install uv, [`gh`](https://cli.github.com/) and repoutils, and log in to GitHub:

```sh
uv tool install repoutils
gh auth login
```

Choose where its agents run:

- `--isolate` runs them in microVMs, which can't read your files or your GitHub token.
  It needs access to `/dev/kvm`, which many distributions give to the `kvm` group.
- `--on-host` runs them on the machine itself, with your credentials.
  Use it only for code and issues that you trust.

Then sign in to each agent that you'll use.
A worker has no terminal, so an agent that isn't signed in fails its jobs.

- **With `--isolate`**, run a harmless job once from a terminal, and follow the instructions it prints.
  Codex and Claude Code each have a login of their own for this, apart from the machine's.
  For Antigravity, run `repoutils agy-sandbox` instead.

  ```sh
  repoutils plan-issue https://github.com/owner/repo/issues/7 --harness claude --isolate --dry-run
  ```

- **With `--on-host`**, sign in as usual, such as with `claude auth login`.
  Claude Code's sandbox also needs `bubblewrap` and `socat` on Linux.

On the controller, make a token for the worker, which it prints once:

```sh
sudo swactory/deploy/manage worker_token my-worker
```

Back on the worker's machine, clone the repository and install the service, which asks for the controller's URL and the token:

```sh
git clone https://github.com/skissane/swactory ~/swactory
~/swactory/deploy/install-worker
sudo loginctl enable-linger "$USER"
```

The last command keeps the worker running while you're logged out.
The Workers page shows it as connected within a few seconds.

Its settings are in `~/.config/swactory/worker.env`, where `SWACTORY_WORKER_OPTIONS` starts as `--isolate`.
Change that to `--on-host`, or add `--jobs 2` to run two jobs at once, and then run `systemctl --user restart swactory-worker`.
With `--isolate`, jobs that use Claude Code or Codex still take turns.

Stopping or restarting a worker stops its jobs, and the controller shows them as failed.

## Backups

The database holds everything but the settings.
This copies it to `/var/lib/swactory/backups`, while the controller runs:

```sh
sudo swactory/deploy/manage backup
```

Keep a copy of that file and of `/etc/swactory/controller.env` on another machine.
Both are secret, so keep them where only you can read them.
A worker needs no backup, as its own database holds only what it hasn't sent yet.

## Upgrades

Upgrade the controller first:

```sh
git -C swactory pull
sudo swactory/deploy/install-controller
```

If the new version changes the database's structure, it first copies the database to a `pre-migrate-` file in `/var/lib/swactory/backups`.
It keeps the five newest of those.

Upgrade each worker next, once it has no jobs, as this restarts it:

```sh
git -C ~/swactory pull
~/swactory/deploy/install-worker
uv tool upgrade repoutils
```

### Going back

The installer says which image was running before, and keeps the three newest.
To go back to one, name it:

```sh
sudo swactory/deploy/install-controller --image ghcr.io/skissane/swactory:sha-<commit>
```

If the upgrade changed the database, stop the controller and restore the copy before you run that command.
This loses whatever happened since the upgrade:

```sh
sudo systemctl stop swactory
sudo rm -f /var/lib/swactory/db.sqlite3-wal /var/lib/swactory/db.sqlite3-shm
sudo cp /var/lib/swactory/backups/pre-migrate-<time>.sqlite3 /var/lib/swactory/db.sqlite3
```

## When something goes wrong

- `journalctl CONTAINER_NAME=swactory-web-1` has the controller's log, and `journalctl --user -u swactory-worker` has a worker's.
- `journalctl CONTAINER_NAME=swactory-migrate-1` has the log of the last upgrade of the database.
- **Bad Request (400)** means that `DJANGO_ALLOWED_HOSTS` lacks the name in the browser's address bar.
- **CSRF verification failed** usually means that the proxy doesn't set `X-Forwarded-Proto`.
- **A job that stays queued** needs a connected worker, and its repository in a portfolio.
- **A lost job** means that its worker stopped reporting.
  Check GitHub before you submit it again, as `implement-issue` may already have opened its pull request.
