# Changeover

Releases Docker Compose services behind Traefik without downtime, on one server. It starts the new container
next to the old one, waits until it is healthy, takes the old one out of Traefik and only then stops it.
If anything goes wrong, what ran before keeps running.

![A release with a long request and a background job](demo/graceful.gif)

One Python file, no dependencies. Needs Python 3.9+, Docker Compose v2 and, for services with web traffic,
Traefik with its Docker provider.

Compared with [docker-rollout](https://github.com/wowu/docker-rollout), which inspired it, this tool also:

- checks that the old container has turned unhealthy, and only then gives Traefik time to drop it;
- puts the old container back if the new one dies during the switch;
- releases several services in order, as one step: all of them or none;
- skips services whose code and configuration have not changed;
- can `rollback` to the exact previous images, and `recover` after a crash;
- survives a lost SSH session and refuses to run twice at once.

## Install

Pick a release tag or commit and copy the file to the server:

```bash
curl -fsSLo /usr/local/bin/changeover \
  https://raw.githubusercontent.com/upwatchly/changeover/v0.2.0/changeover
chmod +x /usr/local/bin/changeover
```

## Set up

Add an `x-changeover` section to `docker-compose.yml`, or keep it in a second file and pass both with `-f`.

```yaml
services:
  web:
    image: ghcr.io/me/web:${IMAGE_VERSION:-latest}
    healthcheck:
      # Has to fail while /tmp/draining exists.
      test: ["CMD-SHELL", "test ! -e /tmp/draining && wget -qO /dev/null http://127.0.0.1/"]
      interval: 5s
      timeout: 5s
      retries: 3
    labels:
      - traefik.enable=true
      - traefik.http.routers.web.rule=Host(`example.com`)

  worker:
    image: ghcr.io/me/worker:${IMAGE_VERSION:-latest}
    stop_grace_period: 60s

  migrations:
    image: ghcr.io/me/web:${IMAGE_VERSION:-latest}
    command: ["npm", "run", "migrate"]
    profiles: [tools]

x-changeover:
  groups:
    app:
      version: IMAGE_VERSION      # the variable that holds the image tag
      before_deploy: [migrations]
      services:                   # replaced in this order
        - { name: worker, mode: recreate }
        - web
```

```bash
changeover check
changeover deploy 1.4.2
changeover status
```

The first `deploy` takes over containers that already run. It may lose a few requests if the running container
was started without the `/tmp/draining` check.

### What a rolling service needs

- A healthcheck. With Traefik labels it must also fail while the drain file exists: Traefik drops unhealthy
  containers, and that is how the old one stops getting requests. The image needs `touch`, and `/tmp` must be
  writable.
- No `container_name`, no published host port, no host network: two containers have to fit.
- Old and new versions that can work side by side, also with the migrated database.
- Memory for twice the containers during the switch.
- A graceful shutdown on `SIGTERM`, if requests may take long. WebSocket clients have to reconnect.

Use `mode: recreate` for everything else, such as cron schedulers. The old container stops first.

### Settings

| Key | Default | Meaning |
|---|---|---|
| `proxy_delay` | `30` | seconds Traefik gets to notice a change; on a busy server it has taken 17 s, so lower this with care |
| `health_timeout` | `180` | seconds a new container may take to become healthy |
| `drain_file` | `/tmp/draining` | the file that makes the healthcheck fail |
| `groups` | | services released together under one version |

| Group key | Meaning |
|---|---|
| `version` | name of the variable with the image tag |
| `services` | names, or `{ name, mode, before_start, fingerprint }`; `mode` is `rolling` (default) or `recreate` |
| `before_deploy` | service names or `{ service, command }`, run once before anything is replaced |
| `after_deploy` | the same, run once everything is replaced |

`before_start` is a shell command that runs on the host, in the project directory, before the service is replaced.
Write `$$` for a dollar sign that Compose should leave alone. Hooks may run again after a failure, so they have to
be repeatable.

Several groups in one file have separate versions and histories: `changeover deploy 2.0.0 --group web`.

### Skip services whose code has not changed

A service is left alone if its image, its configuration and its containers are as they should be. But many builds
write the version into every image, so each release has new images even where the code is the same. If your build
can tell, let it put a hash of what the service really runs into an image label, and name that label:

```yaml
services:
  - { name: worker, mode: recreate, fingerprint: com.example.code.worker }
```

```bash
docker build --label com.example.code.worker="$(./hash-of-worker-code)" ...
```

A service with the same hash in both images is not restarted. It keeps running the older image, so it also keeps
reporting the older version. The hash has to cover everything that matters: code, dependencies and the base image.
Without the label, images are compared by ID. A version passed through `environment` counts as a changed
configuration and restarts the service anyway.

### Long requests and background jobs

No failed requests does not mean no lost work. The old container gets `SIGTERM` once Traefik has stopped using it.
What it is still doing then depends on two things that only you can provide:

- the application finishes its requests and jobs on `SIGTERM` before it exits;
- `stop_grace_period` is longer than the longest of them. Docker kills whatever is left after that.

This is the same release with an application that exits at once. Short requests are fine, but the long one and the
job are lost:

![The same release with an app that ignores its unfinished work](demo/hasty.gif)

Jobs that may take longer belong in a queue that hands them out again if the worker dies.

## Commands

| Command | |
|---|---|
| `deploy VERSION` | release. `--no-pull` uses images already on the host, `--all` replaces unchanged services too, `--recreate` allows changed Traefik labels at the price of a few seconds of downtime |
| `rollback` | return to the previous release |
| `recover` | undo a release whose process was killed |
| `status` | show what runs; exit code 1 if it is not what was released |
| `check` | validate the configuration |

**Images are pinned.** A tag is resolved once, to a registry digest (`docker ps` still shows the tag) or, with `--no-pull`, to a local image ID. A
rollback gets the same image even if the tag has moved. A pruned image is pulled again by its digest; one that
exists only on the host cannot be, so do not prune those.

**A rollback restores the whole configuration of that release**, environment included, but does not undo
migrations. If a secret has changed since, deploy the older version instead. After an `after_deploy` step has run,
`rollback` asks for `--force`, because the older version may not work with the new data.

**Changes in mounted files are not noticed.** Use `--all` after editing one.

**Do not run a plain `docker compose up` for these services**: it would replace them with whatever the tag
variable says at that moment.

The state is in `.changeover` next to the Compose file. It contains the resolved configuration of the released services
**with their secrets**, readable only by the user who deploys. Keep it out of git and out of shared backups. `last.log` in it holds the
output of the last command, which is useful if the SSH session was lost. When a new container fails, the last 30
lines of its log are printed.

## Tests

```bash
python3 -m unittest tests/test_settings.py
python3 tests/rehearse.py       # real Docker, Compose and Traefik under load, a few minutes
```

The rehearsal breaks releases, kills the tool half way and counts lost requests.

## Limits

One server, no Swarm. Only Traefik's Docker provider is supported for draining. If a new container dies after it
started serving, the requests it was handling are lost.

MIT license.
