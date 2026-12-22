# Hercules docker

Docker images of [SDL Hercules Hyperion](https://github.com/SDL-Hercules-390/hyperion), built from source with [hercules-helper](https://github.com/wrljet/hercules-helper) for `linux/amd64`, `linux/arm64`, `linux/s390x` and `linux/riscv64`.

On `linux/amd64`, Hercules is compiled with `-march=skylake-avx512` so the image runs on Intel Skylake-W hosts such as the Xeon W-2150B (AVX-512 F/CD/BW/DQ/VL, no AVX-512 VBMI). Other architectures keep the helper's default CPU flags.

:warning: to run this container you must use `docker run --cap-add=sys_nice`

Images are published to GitHub Container Registry as `ghcr.io/<owner>/docker-hercules`. For this repository that is `ghcr.io/jairbj/docker-hercules`.

## Tags

Two image families share the Hercules version and this repo's extra minor:

| Tag | What it is | How it's built |
|-----|------------|----------------|
| `latest` | The newest ready-to-run image, with the web console | Same image as the newest `x.y.z.n` console tag |
| `4.9.1.0`, `4.9.1.1`, ... | Ready-to-run image: Hercules plus the web console | [Dockerfile.runtime](Dockerfile.runtime) FROM the highest `x.y.z.n-base` of that Hercules version |
| `4.9.1.0-base`, `4.9.1.1-base`, ... | Hercules only: compiled binary, runtime user, `python3`, and `setcap` | Full compile by [Dockerfile](Dockerfile) |
| `develop` | HEAD of the upstream `develop` branch, with the web console | On demand, by [develop.yml](.github/workflows/develop.yml), FROM `develop-base` |
| `develop-base` | HEAD of the upstream `develop` branch, Hercules only | Full compile by [develop.yml](.github/workflows/develop.yml) |

The extra minor is this repo's counter. The base minor and the console minor are independent:

- Console tags keep the existing sequence `x.y.z.n`. CI reads the console tags already on GHCR for that Hercules version and increments from the highest extra minor, starting at `0` when none exist. Every publish of the ready-to-run image takes the next console minor, including console-only rebuilds.
- Base tags use `x.y.z.n-base`. The first compile of that Hercules version in this scheme is `x.y.z.0-base`. Each later full compile increments only the base minor.
- A console image is always built FROM the highest existing `x.y.z.n-base` for that Hercules version. A console-only change does not create a new base tag and does not recompile Hercules.

`4.9.1.0`, `4.9.1.1`, and `4.9.1.2` stay on GHCR. The first publish after this scheme lands compiles Hercules 4.9.1, pushes `4.9.1.0-base`, then pushes `4.9.1.3` FROM that base and moves `latest` to `4.9.1.3`.

## Automation

### Releases ([release.yml](.github/workflows/release.yml))

- Runs daily, on every push to `main`, and manually from the Actions tab.
- Lists the `Release_*` tags in the upstream repo, takes the newest by version sort, and builds it with `--build-arg HERCULES_REF=Release_x.y.z`.
- A full compile pushes `ghcr.io/<owner>/docker-hercules:x.y.z.n-base`. Every publish then builds the console image FROM the highest `x.y.z.n-base` and pushes `ghcr.io/<owner>/docker-hercules:x.y.z.n` and `:latest`.
- The daily run skips the build if that Hercules version already has both a console tag and a `*-base` tag, so a new upstream release is picked up within a day.
- To rebuild an existing Hercules version (for example, after a Debian base image update), run it manually with **force** checked. A push to `main` always publishes and increments the console minor.
- A full compile runs when `Dockerfile` changes, when the newest Hercules `Release_*` has no `x.y.z.n-base` tag yet, or when a manual run has **force** checked. CPU flags live in `Dockerfile`, so a CPU-flag change is a full compile.
- Any other push to `main` is an incidental build: CI starts from the highest `x.y.z.n-base` and adds the console, entrypoint, and `hercules.cnf` with [Dockerfile.runtime](Dockerfile.runtime). Hercules is not recompiled. The new image is tagged with the next console minor and `latest`.
- Pull requests run the console tests, then build `linux/amd64` only and don't push. A pull request that does not change `Dockerfile` uses the console overlay FROM the highest published `*-base`. A pull request that needs a full compile builds the base locally, then builds the console image FROM that local base.

### Develop ([develop.yml](.github/workflows/develop.yml))

Run it manually from **Actions → Hercules Develop Build → Run workflow**, or with:

```sh
gh workflow run develop.yml
```

It compiles the current `develop` branch, pushes `ghcr.io/<owner>/docker-hercules:develop-base`, then builds the console image FROM that base and pushes `ghcr.io/<owner>/docker-hercules:develop`.

To refresh only the console on an existing `:develop-base` image:

```sh
gh workflow run develop.yml -f runtime_only=true
```

If `:develop-base` is missing, that run falls back to a full compile.

Both workflows publish with the workflow `GITHUB_TOKEN` (`packages: write`). No Docker Hub credentials are used.

## Web consoles

The ready-to-run image serves a two-tab web console on port **8080**:

1. **Hercules console** — live operator console of the Hercules process (`herclin`), which stays the container's main workload.
2. **3270 console** — TN3270 session to device **001F** on **CNSLPORT 3270**. That device is the local 3270 already defined in `hercules.cnf`. After IPL it is the guest console.

The Hercules console follows the Hercules log once Hercules reports `log switched to …`, so the view keeps updating after stdout goes quiet. Repeated identical log lines stay on one row as `(repeated N times)`. A flood of the same message id is collapsed.

The 3270 console paints 3279 colors: unprotected green, unprotected intensified red, protected blue, and protected intensified white. Start Field Extended and Set Attribute orders can override color and highlighting (blink, reverse, underscore). The session advertises color and highlighting so the host can paint a 3279.

The 3270 session is held open by the server. Closing or reloading the browser does not disconnect device 001F, so the guest console stays usable. Reopening the page reattaches to the same session.

Hercules is started by the image entrypoint. Helper commands still pass through unchanged, for example `docker run --rm IMAGE hercules --version`.

```sh
docker run --rm -it --cap-add=sys_nice \
  -p 8080:8080 -p 3270:3270 \
  -v "$PWD/hercules.cnf":/home/hercules/hercules.cnf:ro \
  ghcr.io/jairbj/docker-hercules:local
```

Open [http://localhost:8080](http://localhost:8080). Mount DASD and other files so they do not hide `/home/hercules/herctest`. Prefer mounting the config file, or mount a work directory at another path and pass `herclin -f /path/to/hercules.cnf`. If the Hercules log is outside the container filesystem, mount it and set `HERCULES_LOG` to that path.

Environment overrides: `CONSOLE_PORT` (default 8080), `TN3270_PORT` (default 3270), `TN3270_DEVICE` (default 001F), `HERCULES_CNF`, `HERCULES_LOG`, `HERCULES_COMMAND_PROXY`.

`HERCULES_LOG` tails that log file. `HERCULES_COMMAND_PROXY` forwards Hercules commands to an already running console, for example `http://127.0.0.1:8080`.

A `*-base` image can start Hercules without the web console, for example `docker run --rm IMAGE hercules --version` or `docker run --rm -it --cap-add=sys_nice IMAGE herclin -f /path/to/hercules.cnf`.

### HTTP API

Agents can read both screens and send commands. Responses are JSON. The API has no authentication; publish port 8080 only on a trusted network.

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/status` | Hercules process and 3270 session status. `hercules.log_path` is the followed log, or `null` |
| `GET` | `/api/hercules/output` | Current Hercules console text. `generation` changes when the console view updates. Pass `?generation=` to get `unchanged: true` and empty `text`/`output` when nothing changed |
| `POST` | `/api/hercules/command` | Send a Hercules command. Body: `{"command":"help"}` |
| `GET` | `/api/3270/screen` | Current 3270 screen, cursor, colors, and connection state. Pass `?generation=` to get `unchanged: true` without the cell grid when the screen has not changed |
| `POST` | `/api/3270/command` | Type on the 3270 and press Enter. Body: `{"command":"D A,L"}`. Also accepts `{"aid":"PF3"}` or `{"aid":"Clear"}` |

Examples:

```sh
curl -s http://localhost:8080/api/hercules/output
curl -s 'http://localhost:8080/api/hercules/output?generation=12'
curl -s -X POST http://localhost:8080/api/hercules/command \
  -H 'Content-Type: application/json' \
  -d '{"command":"help"}'

curl -s http://localhost:8080/api/3270/screen
curl -s 'http://localhost:8080/api/3270/screen?generation=4'
curl -s -X POST http://localhost:8080/api/3270/command \
  -H 'Content-Type: application/json' \
  -d '{"command":"D T"}'
```

`GET /api/tn3270/screen` and `POST /api/tn3270/command` are aliases of the 3270 endpoints.

## Building locally

```sh
# Hercules-only base for a specific release
docker build --build-arg HERCULES_REF=Release_4.9.1 -t ghcr.io/jairbj/docker-hercules:4.9.1.0-base .

# ready-to-run image with the web console, FROM that base
docker build -f Dockerfile.runtime \
  --build-arg BASE_IMAGE=ghcr.io/jairbj/docker-hercules:4.9.1.0-base \
  -t ghcr.io/jairbj/docker-hercules:local .

# develop branch
docker build --build-arg HERCULES_BRANCH=develop -t ghcr.io/jairbj/docker-hercules:develop-base .
docker build -f Dockerfile.runtime \
  --build-arg BASE_IMAGE=ghcr.io/jairbj/docker-hercules:develop-base \
  -t ghcr.io/jairbj/docker-hercules:develop .

# no args: upstream default branch HEAD, then the console overlay
docker build -t ghcr.io/jairbj/docker-hercules:local-base .
docker build -f Dockerfile.runtime \
  --build-arg BASE_IMAGE=ghcr.io/jairbj/docker-hercules:local-base \
  -t ghcr.io/jairbj/docker-hercules:local .

# console, entrypoint, or hercules.cnf only: reuse the highest published base
docker build -f Dockerfile.runtime \
  --build-arg BASE_IMAGE=ghcr.io/jairbj/docker-hercules:4.9.1.0-base \
  -t ghcr.io/jairbj/docker-hercules:local .
```
