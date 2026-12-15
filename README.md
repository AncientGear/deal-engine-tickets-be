# Ticket admin API

Requires Go 1.22+, PostgreSQL, and an existing database. Apply migrations in order before starting:

```sh
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 001_tickets.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 002_admin.sql
```

Set `DATABASE_URL` and `TOKEN_SECRET` (at least 32 random bytes). Do not commit passwords, hashes, or secrets. `LISTEN_ADDR` defaults to `:8080` (all interfaces, for container networking); set it to `127.0.0.1:8080` for local-only access. Run `go run .`; run `go test ./...` for tests. Set `TEST_DATABASE_URL` to a reachable PostgreSQL database to additionally run the first-admin integration test; it uses a session-local temporary table and does not alter persistent admin records.

For initial registration, set `ENABLE_LOCAL_SETUP=true` **only while the server is reachable from a trusted local network**. `GET /api/setup/status` returns `needsSetup`; `POST /api/setup` accepts JSON `{"username":"admin","password":"at-least-12-characters"}` and creates the sole admin exactly once. A second registration returns 409. Disable `ENABLE_LOCAL_SETUP` after registration and restart the server; with setup disabled, registration returns 403 and setup status reports `needsSetup: false` regardless of whether an admin exists. Do not expose setup to the public Internet, and keep the password confidential. Existing deployments must create an admin through this flow after applying `002_admin.sql`; legacy `ADMIN_USERNAME` and `ADMIN_PASSWORD_HASH` environment variables are not used.

`POST /api/login` accepts JSON username/password and returns a bearer token valid for eight hours. Keep the token confidential. `GET /api/tickets`, `POST /api/tickets`, `PUT /api/tickets/{id}`, and `DELETE /api/tickets/{id}` require `Authorization: Bearer <token>`. DELETE marks a ticket cancelled; cancelled tickets cannot be edited. Ticket fields are passenger, flight, origin, destination, departure (RFC3339 timestamp), and status. Create always starts booked. Listing is capped at 500 newest tickets. `/healthz` checks process availability; `/readyz` checks database connectivity and that both migration tables exist; it returns 503 if either is missing. Serve the built frontend and proxy `/api` to this server at the same origin in production; configure TLS at the serving layer. Rotating `TOKEN_SECRET` invalidates all outstanding tokens.

## Backend delivery to dev

Pull requests run application tests, GitOps tooling tests, an ARM64 image
build and container health checks. They do not publish or propose deployments.

A successful push to `dev`:

1. Exports the tested image without rebuilding it.
2. Publishes it to ECR with a run/attempt-specific tag.
3. Selects the exact repository manifest digest from Docker RepoDigests.
4. Uses a separate job to propose that digest in GitOps.

The proposal changes only `image.digest` in
`AncientGear/dealengine-argo-ops/environments/dev/values.yaml`.
It uses a unique branch per workflow run and attempt and opens a PR
against `main`. If the digest is already selected, no PR is created.

## Authentication and deployment control

The backend repository requires:

- Repository variable `GITOPS_APP_ID`.
- Repository Secret `GITOPS_APP_PRIVATE_KEY`.

These are the AWS digest-proposal settings. The local lab promotion reads the
same private key from the `gitops-promotion` environment instead; see "Local lab
delivery" below.

The GitHub App must be installed only on the GitOps repository with
Contents and Pull requests write permissions. Installation tokens are
temporary and revoked when the job finishes. Never print or commit keys
or tokens.

The pipeline does not approve or merge PRs and has no cluster credentials.
Merging the GitOps PR triggers Argo auto-sync in dev.

Proposal jobs are serialized, but chronological deployment order is not
guaranteed. Review the source commit, build and digest before merging;
an older proposal must not accidentally replace a newer intended release.

If an API operation fails, the job stops and may leave a branch without
a PR. Inspect the failed run before retrying. No force-push or automatic
cleanup is performed.

## Scope and limitations

Automatic proposals currently support dev only.
Staging and production require separately reviewed configuration.

Digest-selection failure stops the proposal, even if the image was
already published. Docker image IDs are not registry manifest digests.
The current selection mechanism is intended for this single-platform
ARM64 publication flow.

Local tests simulate GitHub and validate file mutation; they do not prove
live permissions or deployment readiness. Rollback follows the manual
GitOps PR procedure documented in the GitOps chart README.

## Local lab delivery (docker-desktop amd64)

The Docker Desktop laboratory delivers and promotes without AWS credentials and
without any self-hosted runner: the lab build, smoke test, Floci push and node
side-load run as the versioned script `scripts/local-lab/deliver.sh` on this
machine, and GitHub only runs the promotion workflow, hosted by GitHub. Floci
ECR at `http://localhost:4566` stays the registry of record, and its immutable
repository is `deal-engine/backend` at registry host
`000000000000.dkr.ecr.us-east-2.localhost:4566`.

Run the delivery from this repository while Docker Desktop (Kubernetes enabled)
and Floci are up:

    scripts/local-lab/deliver.sh            # tag <UTC yyyymmddHHMMSS>-1
    scripts/local-lab/deliver.sh --attempt 2

It refuses to start unless `docker`, `kubectl`, `aws`, `go` and `curl` are on
PATH, `AWS_PROFILE` is unset, the kube context is exactly `docker-desktop`, the
repository is `IMMUTABLE`, and the tag it computed does not exist yet. It uses
the Floci emulator credentials (`test`/`test`) and never real AWS credentials.
It then runs `go test -count=1 ./...`, starts an ephemeral PostgreSQL 18
container, applies `001_tickets.sql` and `002_admin.sql`, builds the image with
`--platform linux/amd64`, smoke tests `/readyz` and `/healthz`, pushes the tag,
and side-loads it into every node of `docker-desktop`, verifying the image in
each node. Only the `docker-desktop` context is accepted: `kind-*` and `k3d-*`
contexts are rejected, and node access is checked before the push, so a
delivery that cannot reach a node never leaves an image in the registry. A
cleanup trap removes the containers, the network and the temporary directory
even when a step fails.

The published tag is `<UTC yyyymmddHHMMSS>-<n>`, matched by
`^[1-9][0-9]*-[1-9][0-9]*$`, not a digest: side-loading an image into the kind
nodes rewrites its manifest digest, so a digest cannot identify the image the
cluster runs. The charts pin `imagePullPolicy: Never`, which means a node that
misses the side-load fails with `ErrImageNeverPull` instead of pulling from
Floci. The script refuses to overwrite an existing tag, so delivery is
append-only and immutable by convention as well as by repository policy.
`scripts/local-lab/load-image.sh` in the GitOps repository performs the same
side-load by hand.

Promotion stays on GitHub. `Propose local GitOps promotion`
(`promote-local.yml`, GitHub-hosted `ubuntu-24.04`) accepts that tag, validated
against `^[1-9][0-9]*-[1-9][0-9]*$`, and edits only `image.tag` in
`environments/local/<env>/backend-values.yaml`. It keeps the repository
assertion, the "only that file changed" assertion and the GitHub App token
flow. Promote the same tag `dev` → `staging` → `prod`; never rebuild or retag
for a later environment. Dispatch it with the tag the script printed:

    gh workflow run promote-local.yml \
      --repo AncientGear/deal-engine-tickets-be --ref dev \
      -f environment=dev -f image-tag=<tag>

`GITOPS_APP_PRIVATE_KEY` must be an **environment** secret of the
`gitops-promotion` environment, not a repository secret, and that environment
must allow deployments only from `dev`. A repository secret is readable by any
workflow dispatched from any branch, including a branch that edits
`promote-local.yml`; an environment secret with a deployment branch policy is
released only for an allowed ref, so a feature branch cannot mint the App
token. The job's `if: github.ref == 'refs/heads/dev'` guard names the same
single branch as the environment policy and is defense in
depth only, because the branch that edits the workflow also edits the guard.
`GITOPS_APP_ID` stays a repository variable.

The former self-hosted local workflows (`local-delivery-amd64.yml`,
`local-delivery.yml` and `publish-floci.yml`, the digest-based ARM64 path) were
removed: a self-hosted runner on a public repository is reachable from
branch-dispatched workflows, and the lab is single-developer by nature. The AWS
workflows (`ci.yml`, `publish-ecr.yml`, `gitops-access-check.yml`) are unchanged
and keep the digest proposal flow, including the repository secret
`GITOPS_APP_PRIVATE_KEY` they use.

## Local GitOps tooling checks

Requires Python 3 and PyYAML 6.0.3. Run from this repository:

    python3 scripts/tests/test_select_image_digest.py -v
    python3 scripts/tests/test_update_dev_digest.py -v
    python3 scripts/tests/test_propose_dev.py -v
    python3 .github/workflows/local-floci-tests.py -v

These tests do not access AWS, GitHub, Docker or Kubernetes and do not modify
live GitOps files. `local-floci-tests.py` also drives
`scripts/local-lab/deliver.sh` against stub `docker`, `kubectl`, `aws`, `go`
and `curl` binaries, and asserts that no workflow requests a self-hosted
runner and that the AWS workflows stay byte-identical to `dev` (pinned
SHA-256, never referencing Floci, `docker-desktop` or `ctr --namespace`).