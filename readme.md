# Hercules docker

Docker images of [SDL Hercules Hyperion](https://github.com/SDL-Hercules-390/hyperion), built from source with [hercules-helper](https://github.com/wrljet/hercules-helper) for `linux/amd64`, `linux/arm64`, `linux/s390x` and `linux/riscv64`.

On `linux/amd64`, Hercules is compiled with `-march=skylake-avx512` so the image runs on Intel Skylake-W hosts such as the Xeon W-2150B (AVX-512 F/CD/BW/DQ/VL, no AVX-512 VBMI). Other architectures keep the helper's default CPU flags.

:warning: to run this container you must use `docker run --cap-add=sys_nice`

Images are published to GitHub Container Registry as `ghcr.io/<owner>/docker-hercules`. For this repository that is `ghcr.io/jairbj/docker-hercules`.

## Tags

| Tag | What it is | How it's built |
|-----|------------|----------------|
| `latest` | The newest Hercules release build from this repo | Same image as the newest `x.y.z.n` tag |
| `4.9.1.0`, `4.9.1.1`, ... | A specific Hercules release plus this repo's compilation minor | Automatically, by [release.yml](.github/workflows/release.yml) |
| `develop` | HEAD of the upstream `develop` branch | On demand, by [develop.yml](.github/workflows/develop.yml) |

The extra minor is this repo's rebuild counter for that Hercules version. The first publish of Hercules 4.9.1 is `4.9.1.0`. The next rebuild of 4.9.1 is `4.9.1.1`. CI reads the tags already on GHCR for that version and increments from the highest extra minor, starting at `0` when none exist.

## Automation

### Releases ([release.yml](.github/workflows/release.yml))

- Runs daily, on every push to `main`, and manually from the Actions tab.
- Lists the `Release_*` tags in the upstream repo, takes the newest by version sort, and builds it with `--build-arg HERCULES_REF=Release_x.y.z`.
- Pushes `ghcr.io/<owner>/docker-hercules:x.y.z.n` and `ghcr.io/<owner>/docker-hercules:latest`.
- The daily run skips the build if any `x.y.z.n` tag for that Hercules version is already on GHCR, so a new upstream release is picked up within a day.
- To rebuild an existing Hercules version (for example, after a base image update), run it manually with **force** checked. A push to `main` always rebuilds and increments the extra minor.
- Pull requests build `linux/amd64` only and don't push.

### Develop ([develop.yml](.github/workflows/develop.yml))

Run it manually from **Actions → Hercules Develop Build → Run workflow**, or with:

```sh
gh workflow run develop.yml
```

It builds the current `develop` branch and pushes `ghcr.io/<owner>/docker-hercules:develop`.

Both workflows publish with the workflow `GITHUB_TOKEN` (`packages: write`). No Docker Hub credentials are used.

## Building locally

```sh
# a specific release
docker build --build-arg HERCULES_REF=Release_4.9.1 -t ghcr.io/jairbj/docker-hercules:4.9.1.0 .

# develop branch
docker build --build-arg HERCULES_BRANCH=develop -t ghcr.io/jairbj/docker-hercules:develop .

# no args: upstream default branch HEAD
docker build -t ghcr.io/jairbj/docker-hercules:local .
```
