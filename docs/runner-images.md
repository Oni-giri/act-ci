# Runner images with tools preinstalled

Act-CI deletes every volume on a slot's Docker after each run, including `act`'s tool cache
(`act-toolcache`, mounted at `/opt/hostedtoolcache`). So steps such as `actions/setup-go`,
`actions/setup-node` and `npx playwright install --with-deps` download and install everything
again on every run.

You can avoid that by building a runner image with the tools already in it, and making it the
repository's default image. This guide shows how, with an example that adds Go, Node.js and
Playwright browsers to the image Act-CI uses by default, `catthehacker/ubuntu:act-22.04`.

> **Testing note:** the Dockerfile and steps below have not been built or run yet, and the time
> saved has not been measured. Check them with [Measure the time saved](#measure-the-time-saved)
> before you rely on them, and fill in the results table there.

## 1. Write the Dockerfile

Pin each version to the one your project uses:

- `GO_VERSION`: at least the `go` (and `toolchain`) line in `go.mod`. If it's older, Go
  downloads a newer toolchain on every run, which is the download you're trying to avoid.
- `NODE_VERSION`: the Node.js version your workflow asks `setup-node` for.
- `PLAYWRIGHT_VERSION`: **exactly** the `playwright` or `@playwright/test` version in your lock
  file. Each Playwright release needs its own browser builds; with any other version, Playwright
  can't find the browsers and asks you to install them.

```dockerfile
# Act-CI runner image with Go, Node.js and Playwright browsers preinstalled.
FROM catthehacker/ubuntu:act-22.04

ARG GO_VERSION=1.23.4
ARG NODE_VERSION=22.12.0
ARG PLAYWRIGHT_VERSION=1.49.1
# Any of: chromium firefox webkit. Each one makes the image bigger.
ARG PLAYWRIGHT_BROWSERS=chromium

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
WORKDIR /tmp

# Go, in /usr/local/go.
RUN arch="$(dpkg --print-architecture)" \
 && file="go${GO_VERSION}.linux-${arch}.tar.gz" \
 && curl -fsSLO "https://dl.google.com/go/${file}" \
 && echo "$(curl -fsSL "https://dl.google.com/go/${file}.sha256")  ${file}" | sha256sum -c - \
 && rm -rf /usr/local/go \
 && tar -C /usr/local -xzf "${file}" \
 && rm "${file}"

# Node.js, in /opt/node. The base image has its own Node.js for running JavaScript actions;
# PATH below puts this one first.
RUN arch="$(dpkg --print-architecture)" \
 && case "${arch}" in amd64) arch=x64 ;; arm64) ;; *) echo "No Node.js for ${arch}"; exit 1 ;; esac \
 && file="node-v${NODE_VERSION}-linux-${arch}.tar.xz" \
 && curl -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/${file}" \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt" \
    | grep " ${file}\$" | sha256sum -c - \
 && mkdir -p /opt/node \
 && tar -C /opt/node --strip-components=1 -xJf "${file}" \
 && rm "${file}"

ENV PATH="/usr/local/go/bin:/root/go/bin:/opt/node/bin:${PATH}"

# Playwright browsers and the system packages they need, in a fixed folder, so they're found
# whichever user or home folder a job uses.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN npx -y "playwright@${PLAYWRIGHT_VERSION}" install --with-deps ${PLAYWRIGHT_BROWSERS} \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /root/.npm /var/lib/apt/lists/*

WORKDIR /
```

Tools go outside `/opt/hostedtoolcache` on purpose: `act` mounts its tool cache volume there,
which would hide or replace whatever the image put in that folder.

You can bake in more, such as `go mod download` or `npm ci` for one project, but that ties the
image to that project's lock files. Keep it to the toolchains unless dependency downloads are
the slow part.

## 2. Build and publish it

> **Or let Act-CI build it.** Put the Dockerfile at `.act-ci/runner.Dockerfile` in the
> repository, and turn on **Build the runner image from the repository** when editing the
> repository on the **Repos** page. Act-CI then builds it on the slot before each run and
> rebuilds it only when a file in `.act-ci` changes, so you can skip steps 2 and 3. The build
> context is the `.act-ci` folder only, and Docker's classic builder is used. See
> [Build the runner image from the repository](../README.md#build-the-runner-image-from-the-repository).

Each slot's Docker downloads the image itself the first time a run needs it, so publish it to a
registry. A public image is simplest: Act-CI has no setting for registry logins, so private
images aren't covered here.

Build for the CPU of the machine running Act-CI (`linux/arm64` on a Raspberry Pi), or for both:

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t ghcr.io/YOUR_NAME/act-runner:go1.23.4-node22.12.0-pw1.49.1 --push .
```

**Use a new tag for every change.** Act-CI runs `act --pull=false`, so a slot that already has an
image with that tag keeps using it and never downloads a newer image under the same tag.

Build on another machine, not inside a workflow job: only Docker-enabled repositories can use the
slot's Docker, and anything built there is subject to image cleanup.

## 3. Make it the repository's default image

Act-CI maps the `ubuntu-latest`, `ubuntu-24.04`, `ubuntu-22.04` and `ubuntu-20.04` labels to the
repository's default image.

- **Existing repository:** on the **Repos** page, click **Edit**, set **Default Runner Image**
  to your image's full name and tag, and save.
- **New repository:** set **Default Runner Image** when you add it, or pass `default_image` when
  registering it over the API or MCP. Registering a repository that already exists doesn't
  change its image.
- **All new repositories:** set `ACT_CI_DEFAULT_RUNNER_IMAGE`. This only fills in the form; it
  doesn't change existing repositories.

Jobs that set `container:`, or use other `runs-on` labels, don't use the default image.

## 4. Skip the setup steps under Act-CI

`setup-go` and `setup-node` only look in the tool cache, which starts empty on every run, so they
still download even with the tools in the image. `act` sets `ACT=true` for every job, so you can
skip them only there and keep them for GitHub:

```yaml
steps:
  - uses: actions/checkout@v4

  - uses: actions/setup-go@v5
    if: ${{ !env.ACT }}
    with:
      go-version-file: go.mod

  - uses: actions/setup-node@v4
    if: ${{ !env.ACT }}
    with:
      node-version: 22

  - run: npm ci

  - name: Show the preinstalled tools
    if: ${{ env.ACT }}
    run: |
      go version
      node --version
      npx playwright --version

  - name: Install Playwright browsers
    if: ${{ !env.ACT }}
    run: npx playwright install --with-deps

  - run: npx playwright test
```

Keep the "Show the preinstalled tools" step until you've checked once that the versions are the
ones you expect.

## How it interacts with image cleanup

Every few hours, Act-CI deletes images that no run has used for `ACT_CI_PRUNE_UNTIL` (default
`168h`, 7 days) from each slot's Docker. An image counts as used when a run creates a container
from it.

- A runner image used at least once a week stays on the slot. If a repository goes quiet for
  longer, the image is deleted, and the next run downloads it again. That run is slower, not
  broken, as long as the image is still in the registry.
- Each slot has its own Docker and its own images, so the first run on each slot downloads the
  image.
- When you move to a new tag, the old image is deleted about 7 days after the last run used it.
  Keep enough disk space for both for that long.
- An image loaded into a slot by hand (`docker load`) and not in any registry can't be downloaded
  again once cleanup deletes it.

Act-CI 0.2.1 and earlier count from when Act-CI first saw the image instead, so they delete a
runner image every 7 days even if it's used every day.

## Measure the time saved

Compare the same commit and workflow with the old and the new image. Leave out each image's first
run on a slot, because it includes the download.

1. With the old default image, run the commit three times. Note each run's `duration_seconds`:

   ```bash
   curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" "$ACT_CI_URL/api/v1/runs/RUN_ID" \
     | jq '.duration_seconds'
   ```

2. Change the default image and the workflow as above. Run the same commit once to download the
   image, then three more times, and note those durations.
3. Compare the medians. To see where the time goes, list each step's duration:

   ```bash
   curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" "$ACT_CI_URL/api/v1/runs/RUN_ID/logs" \
     | jq -r '.jobs[].steps[]
         | select(.started_at and .finished_at)
         | [(.finished_at | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601)
            - (.started_at | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601),
            .job_name, .step_name]
         | @tsv'
   ```

Also note how long the first run with the new image took: that's the cost each slot pays after
the image is deleted or a new tag is used.

| Measurement | Old image | New image |
| --- | --- | --- |
| Median run time (3 runs) | not measured yet | not measured yet |
| First run after a new tag (download) | n/a | not measured yet |
| Image size (`docker image ls`) | not measured yet | not measured yet |
