# GitHub pull requests and commit statuses

Act-CI can optionally:

- run CI for each new pull request commit,
- run fork pull requests after an admin approves each commit,
- start those runs from GitHub webhooks, and
- show each run's result on its commit in GitHub.

**Everything here is off by default.** Until you turn it on in the **GitHub** page, Act-CI
never contacts GitHub's API and the webhook address answers `404 Not Found`.

Only `github.com` repositories are supported.

---

## Run new pull request commits

1. Create a fine-grained token at <https://github.com/settings/personal-access-tokens> with
   access to the repositories you want, and only the repository permission
   **Pull requests: Read-only**. This token is separate from the clone credential.
   Public repositories work without it, but GitHub then allows only 60 checks an hour.
2. In Act-CI, open **GitHub**, paste it as the **Pull request token**, and save.
3. In **Repositories**, tick **Run new PR commits** for each repository and click **Save**.

Act-CI then checks GitHub's list of open pull requests every 60 seconds
(`ACT_CI_GITHUB_POLL_SECONDS`, at least 15). For each new head commit it queues one run:

- The run tests exactly that commit, with the `pull_request` event. act gets a small event file,
  so `github.event.pull_request.number`, `github.head_ref` and `github.base_ref` work.
- The run uses `cancel_outdated` with group `pr-<number>`, so a new commit replaces the older
  run of the same pull request. Other pull requests and branch runs aren't affected.
  Runs you start for `main`, releases or deployments never use a group, so they're never
  cancelled this way.
  Only runs of that same pull request are replaced, even if another run uses the group
  `pr-<number>` (such as a branch called `pr-7` when **Cancel outdated branch runs** is on).
  Those runs never cancel a pull request run or merge into one either.
- Each commit runs only once, even after a restart, a failed check, or when a webhook and a
  check both find it.
- Pull requests that are already open when you turn this on are recorded but not run. They run
  from their next commit. To test one now, start a run on the **Runs** page with its commit SHA.
- If GitHub is down or rate limits Act-CI, the check is logged and tried again later. It never
  affects runs.

Pull requests from forks never start on their own. See below.

## Fork pull requests

Code from a fork is written by someone you may not trust. The Docker sidecars are privileged,
so resource limits don't contain hostile code. **For untrusted code, use a dedicated server
that has nothing else on it and no access to your private network.**

When a fork pull request gets a new commit, Act-CI lists the commit under **Fork commits
waiting for approval** and does nothing else. Once a pull request has been seen as coming from
a fork, it's always treated as one, even if its details on GitHub change.

Before approving, read the changes on GitHub, including `.github/workflows`. Then enter your
name and click **Approve and run**:

- Only that commit is approved. A new commit, or a force-push, needs a new approval, and older
  unapproved commits of the pull request can no longer be approved.
- Act-CI records who approved which commit and when. The run shows
  `github-fork-pr (approved by <name>)`, and **Recent pull request commits** lists every
  approval.
- Act-CI checks that the commit it checked out is exactly the approved one, and fails the run
  otherwise.

An approved fork run gets:

- **no workflow secrets** (the secrets file is empty),
- **no saved credentials**: the code is cloned anonymously, so the repository's clone URL must
  be a public `https://` URL. The GitHub tokens are never available to any workflow.
- **no Docker access**, even if the repository allows Docker in jobs.
- **no private network exceptions**: jobs can't reach the networks allowed on the Repos page or
  in `ACT_CI_JOB_ALLOWED_NETWORKS`. The server-wide list is meant for your own repositories, and
  one approval can miss something, so fork code never gets past the job firewall.
- **no secrets marked default branch only**, even if the commit is also on the default branch
  (it gets no secrets at all).
- **no dependency cache**: it can't read or save entries, even if the commit is also on a branch.
- **no Run again**: each run of fork code needs its own approval.
- **no reused results**: a fork run always runs, and no other run reuses its result.

Act-CI also refuses to run a fork commit that could ask act for more access:

- `.actrc` in the repository is deleted, and act runs from an empty folder, so the pull request
  can't add act options such as `--privileged`.
- Symbolic links that point outside the repository are refused.
- Workflows (in `.github/workflows`, including subfolders) are refused if a job sets
  `container.options`, `container.volumes`, or the same keys on a service, sets `container`
  or `services` with an expression, or calls a reusable workflow from another repository.
  Workflow files that can't be read are refused too.

These checks reduce the risk; they don't make hostile code safe. Approved code still runs with
network access, and a container escape could reach the sidecar and the server.

## Webhooks (optional)

Webhooks start runs as soon as GitHub sends an event, instead of at the next check. They're only
useful if GitHub can reach your server. Checks keep running either way, and a commit found by
both runs only once. The same rules apply, including fork approvals.

1. Create a random secret, for example with `openssl rand -hex 32`.
2. In **GitHub > Webhook**, paste the secret, tick **Turn the webhook on**, and save.
3. In the GitHub repository, open **Settings > Webhooks > Add webhook**:
   - Payload URL: `https://<your public address>/api/v1/github/webhook`
   - Content type: `application/json`
   - Secret: the same secret
   - Events: **Let me select individual events > Pull requests**

Act-CI checks the `X-Hub-Signature-256` signature of every request and refuses requests that
don't match. GitHub's redeliveries of the same event are ignored. The webhook answers only
`{"ok": true, "result": ...}` and never returns run details. Accepted requests are recorded in
the **Activity** log as `github-webhook`. Refused ones (bad signature, too large) are recorded at
most once a minute per reason, with how many more there were, so anyone sending requests can't
fill the log. Requests while the webhook is off aren't recorded.

### Expose only the webhook address

Never make the whole app reachable from the internet. Forward exactly the path
`/api/v1/github/webhook` and answer everything else with `404`. Also set
`ACT_CI_ADMIN_PASSWORD` if a proxy on the same computer forwards to Act-CI (see
[Who can open the admin pages](../README.md#who-can-open-the-admin-pages)).

**Caddy:**

```caddy
hooks.example.com {
	handle /api/v1/github/webhook {
		reverse_proxy 127.0.0.1:8755
	}
	handle {
		respond 404
	}
}
```

**nginx:**

```nginx
location = /api/v1/github/webhook {
    proxy_pass http://127.0.0.1:8755;
    client_max_body_size 5m;
}
location / {
    return 404;
}
```

**Cloudflare Tunnel** (`cloudflared` config, also usable from the Cloudflare app on Umbrel):

```yaml
ingress:
  - hostname: hooks.example.com
    path: ^/api/v1/github/webhook$
    service: http://127.0.0.1:8755
  - service: http_status:404
```

### On Umbrel

Umbrel's app proxy asks for the Umbrel login on every path except those in
`PROXY_AUTH_WHITELIST`, which for Act-CI is `/api/*,/mcp,/mcp/*`. The webhook is under
`/api/`, so it already passes through without the Umbrel login and uses its own signature
check instead. **Don't add anything to `PROXY_AUTH_WHITELIST`**: no change is needed, and
any other path you add would skip the Umbrel login.

Umbrel isn't reachable from the internet by default. To let GitHub reach the webhook, use a
tunnel (such as the Cloudflare Tunnel example above, with `service:` pointing at Act-CI's address
on your Umbrel, for example `http://umbrel.local:8755`) and forward **only** the path
`/api/v1/github/webhook`. Don't forward `/`, `/api/*` or `/mcp`: the admin pages rely on the
Umbrel login, and the API and MCP don't need to be public.

## Commit statuses

Act-CI can show each run's result on the commit it tested.

1. Create a second fine-grained token with only the repository permission
   **Commit statuses: Read and write**. Act-CI never uses the pull request token for this, and
   cloning stays read-only.
2. Paste it as the **Commit status token** on the **GitHub** page.
3. Optionally set **Link results to**, the address people use to open Act-CI, such as
   `https://ci.example.com`. Results then link to the run page. Leave it blank if Act-CI is only
   on your private network: a link GitHub users can't open is worse than none.
4. Tick **Post results** for each repository.

What gets posted:

| Run | Commit status | Description |
| --- | --- | --- |
| queued or running | `pending` | Waiting in the Act-CI queue / Running in Act-CI |
| passed | `success` | Passed in Act-CI |
| failed | `failure` | Failed in Act-CI (exit code N) |
| timed out | `failure` | Timed out in Act-CI |
| cancelled | `error` | Cancelled in Act-CI, or Cancelled: replaced by a newer Act-CI run |

- The status name (context) is `act-ci/<workflow file>`, or `act-ci/all` when the run runs every
  workflow. Pull request runs use `act-ci/pr/<workflow file>`, so a PR run and a branch run of
  the same commit don't overwrite each other. Use these names in branch protection rules.
- A run of only one job adds the job: `act-ci/<workflow file>/<job>`. It never changes the
  status of the whole workflow, so a passing job can't hide a failing workflow.
- `pending` is posted as soon as the commit is known: when a PR run is queued, or when a branch
  run has checked out its commit.
- Only runs created after you tick **Post results** are posted. Private runs and runs with
  overlay files or a replacement workflow are never posted, because they don't test the commit
  as it is. A finished run more than 7 days old whose result couldn't be posted (for example
  because GitHub was unreachable all that time) is no longer retried.
- An older run of the same commit never overwrites a newer run's result.
- If GitHub can't be reached, Act-CI tries again a few times with growing delays, then gives up.
  The run's own result never changes.

## Tokens and secrets

All three GitHub credentials (pull request token, commit status token, webhook secret) are
encrypted at rest like the other credentials, never shown again, never returned by the API or
MCP, never given to workflows, and masked (`***`) in run logs and error messages. Tick
**Remove this token** to delete one.
