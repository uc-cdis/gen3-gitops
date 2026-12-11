# Hatchery config validation

Run by `.github/workflows/hatchery_config_validation.yaml`, independently of
the integration tests. It is an **advisory** check: it is not required for
merging, and problems do not fail the run. A red run means the checker
itself broke. The one exception is the production release-tag guard
(`prod-release-tags`, see below), which is a gate and fails the run when a
production commons runs an image that is not a release tag or does not exist.

**When it runs.** GitHub path filters cannot look inside files, so the
workflow starts on any PR touching a `values/*.yaml` file. It then compares
each file's hatchery section with the base branch and stops after a few
seconds if none changed. Only workspace containers whose boot-relevant fields
(image, command, args, env, uid/gid, probe, hooks, volume locations) changed
are booted. Changes to the validator itself do not trigger it. Running the
workflow by hand (Actions → Run workflow) checks every config; that is the
only way to get a full run. A full run smoke-tests every container in every
commons. The **scope** input chooses: `all-commons` (the default) or
`prod-guard-only`, which runs just the production guard.

**Where results show up.**

- Inline on the PR's *Files changed* tab, on the offending line of the values
  file, with what is wrong and how to fix it.
- One PR comment, updated on every push, combining all checks. Fork PRs get a
  read-only token, so for those the same report is only in the run's job
  summary.
- Each Jupyter job's summary has the details for that workspace, including
  the container log when it failed to boot.

To make problems fail the run (e.g. before making it a required check), set
`ADVISORY: "false"` at the top of the workflow. That does not affect the
production guard, which always fails on a violation.

## What is checked

**Static (`check_config.py`)**, for every changed config:

- `hatchery.hatchery.json` is valid JSON with no duplicate keys
- required container fields, Kubernetes CPU/memory quantities, and the
  `pull_policy` / `use-tls` / `use-shared-memory` values hatchery silently
  falls back on when misspelled
- `ready-probe` is under the Jupyter `base_url`, `base_url` matches
  `path-rewrite`, Jupyter flags are well formed and not set twice
- `FRAME_ANCESTORS`, `allow_origin` and the sidecar `HOSTNAME` match the
  commons' `global.hostname` (catches values copied from another commons)

**Hatchery's own loader (`loader/`)**: each rendered config is walked
alongside hatchery's Go types, and every unknown key is reported (hatchery
itself ignores them, so a typo deploys and silently does nothing). It is then
passed to `hatchery.LoadConfig`, which is what the service runs at startup;
a type error there means hatchery would crash-loop.

**Docker smoke test (`smoke_test.py`)**, one job per new or changed container:

1. checks every `--Class.trait=value` flag against the Jupyter installed in
   the image (unknown class, unknown trait, bad value, deprecated trait);
   Jupyter itself ignores unknown classes without a word
2. runs the container with the configured command, args, env, uid and
   fs-gid, with empty volumes where hatchery mounts them, runs
   `lifecycle-post-start`, and waits for the `ready-probe` to answer 2xx/3xx
3. fails on Jupyter log lines like ``Config option `x` not recognized`` and
   critical errors
4. validates every notebook baked into the image with `nbformat`, warns
   about notebooks whose kernel is not installed, and checks that a
   `default_url` such as `/lab/tree/welcome.ipynb` exists

Notebooks are not executed: most need data access or credentials.

## Production release-tag guard

A job of the same workflow, but a gate rather than advice: `release_tags_only.py`,
run by the `prod-release-tags` job ("Prod images: release tags only") in
`.github/workflows/hatchery_config_validation.yaml`, fails the run when a
**production** commons runs a workspace image that is not pinned to a release.
It runs on its own, in parallel with the advisory jobs, and reports through
inline annotations and its job summary rather than the PR comment. Guarded
commons (the `GUARDED` list in the script): MC2DP
(`pdp-commons/mc2dp.data-commons.org`) and VPODC
(`vadcprod/vpodc.data-commons.org`). Preprod and dev commons are not guarded;
that is where branch images get tested.

An image passes if it is pinned by `@sha256:` digest or its tag ends in a
version: `3.5.1`, `genomics-3.5.1`, `2026.11`. It fails if it has no tag, or a
branch-style tag: `master`, `main`, `latest`, `genomics-feat_custom-vpodc`.
Every workspace container and the sidecar are checked. The version rule is a
naming convention, not immutability; only a digest (or tag immutability on the
registry) guarantees an image cannot change.

A guarded path that no longer has a values file (the commons directory was
renamed) fails with a pointer to `GUARDED`, rather than silently guarding
nothing.

### The image must exist, which needs registry credentials

A tag that looks like a release may never have been pushed. A workspace that
points at it fails to start with ImagePullBackOff, and nothing else here
notices: `jupyter-notebook:0.0.1212121` passed the tag-shape rule above, and the
Jupyter smoke test skipped it because it had no credentials to pull a private
image. So the workflow passes `--check-registry`, which looks every checked
image up with `docker manifest inspect` (one request, no layers downloaded) and
fails when it is not there.

- **Public images** (`quay.io/...`) are looked up anonymously.
- **Private ECR images** can only be looked up with credentials; unauthenticated,
  ECR answers `no basic auth credentials` whether or not the tag exists. Set the
  repository variable `HATCHERY_ECR_ROLE_ARN` to a GitHub-OIDC role that can pull
  from ECR (the same variable the smoke test uses, see "Private ECR images").
  The workflow then assumes it and logs in to ECR before running the guard.
- **Without credentials** the guard fails with "cannot verify that image ... exists"
  rather than skipping. This is deliberate: the smoke test's quiet skip is how a
  nonexistent tag got through. Until the variable is set, a PR that adds or
  changes a private image shows a red guard.
- Setting the variable also makes the smoke test really pull and boot private
  images (multi-GB, up to 45 minutes per container) for every commons.

Three different problems are reported, all failing: the image **does not exist**,
it **cannot be verified** (registry refused: missing credentials or no pull
permission), or the lookup **failed** (network, timeout, no `docker`).

As with the tag rule, a pull request only looks up images it adds or changes, so
an image deleted from the registry later (for example by an ECR lifecycle rule)
shows up in a manual run, not on unrelated PRs.

### Why it does not block today, and how to make it block

Whether a violation stops a merge is decided by three separate things:

1. **The script fails.** It exits 1 whenever a checked image is not a release
   tag. That is the guard itself.
2. **Which images are checked depends on how it runs.**
   - *On pull requests* (`--base origin/<base branch>`) only images the PR adds
     or changes are checked. The script reads the same values file at the merge
     base and treats every image string already there as known, so an image
     already in production does not turn unrelated PRs red. Today that is the
     VPODC `genomics-feat_custom-vpodc` workspace. Adding a new non-release
     image, or changing an image to another non-release tag, does fail. (Images
     are matched by string, so reusing an existing image in a second container
     is not re-flagged.)
   - *Run manually* (Actions → Hatchery Config Validation → Run workflow with
     **scope** set to `prod-guard-only`, which is `--all`; or `gh workflow run
     hatchery_config_validation.yaml --ref <branch> -f scope=prod-guard-only`)
     every image is checked, existing ones included. This is how to list what
     still has to be moved to a release tag, and to re-run after fixing it. With
     the default scope, `all-commons`, a manual run also validates and
     smoke-tests every container in every commons, which takes far longer.
3. **A failing check only blocks the merge if it is a required status check.**
   That is a branch protection or ruleset setting on GitHub, not code in this
   repo, and it is not set. So a failure is a red check, not a merge block.

To make it block, a repo admin adds the check named **Prod images: release tags
only** as a required status check for `master` (Settings → Branches, or Settings
→ Rules → Rulesets). Nothing has to be fixed first: because of (2), an existing
non-release image does not fail PRs. Only manual runs stay red until it is
replaced.

One thing does have to change first. `hatchery_config_validation.yaml` has a
`paths: '**/values/*.yaml'` filter, and GitHub leaves the checks of a workflow
that was skipped by path filtering in a "Pending" state; a pull request that
requires a Pending check cannot merge (it shows "Waiting for status to be
reported"). So **do not require the job while the filter is there.** To make it
requirable, remove `paths:` from the workflow: `validate` already stops after a
few seconds when no hatchery config changed, and only changed containers are
smoke-tested, so the cost is a short job on every PR.

The advisory check shares the same rule: any workspace image that is not a
release tag gets a warning in every commons, not just the guarded ones.

```sh
python3 .github/hatchery/release_tags_only.py --all
python3 .github/hatchery/release_tags_only.py --base origin/master

# after editing release_tags_only.py or is_release_tag(): checks the script's own
# logic against built-in examples (no repo files, git or network). CI does not run it.
python3 .github/hatchery/release_tags_only.py --self-test

# also check that the images exist; quay.io works as is, ECR needs a login first
aws ecr get-login-password --region us-east-1 \
  | docker login --username AWS --password-stdin 707767160287.dkr.ecr.us-east-1.amazonaws.com
python3 .github/hatchery/release_tags_only.py --all --check-registry
```

## Private ECR images

Images in `*.dkr.ecr.*.amazonaws.com` need registry credentials. Set the
repository variable `HATCHERY_ECR_ROLE_ARN` to an IAM role that trusts this
repo via GitHub OIDC and can pull from ECR. Without it, the Jupyter smoke test
skips those containers with a warning instead of failing, so a nonexistent
private image is **not** caught there. The production guard
(`release_tags_only.py`) does not skip: it fails with "cannot verify".

## Running locally

```sh
pip install pyyaml
python3 .github/hatchery/check_config.py --all --out build          # or --base origin/master

git clone https://github.com/uc-cdis/hatchery .hatchery-src
(cd .github/hatchery/loader && go mod tidy && go run . "$PWD/../../../build/manifest.json" "$PWD/../../../build/findings/loader.json")

jq '.[0]' build/matrix.json > entry.json
python3 .github/hatchery/smoke_test.py entry.json build/smoke/0.json

python3 .github/hatchery/report.py build report.md   # the PR comment
```

## Files

| File | Role |
|---|---|
| `check_config.py` | renders each commons' hatchery.json, static checks, smoke-test matrix |
| `release_tags_only.py` | blocking check: production commons must use release-tagged workspace images that exist in their registry |
| `loader/` | Go: unknown keys and `hatchery.LoadConfig`, using hatchery's own types |
| `smoke_test.py` | boots one workspace container in Docker |
| `in_image/` | scripts run inside the workspace image with its own Python (flags, notebooks) |
| `findings.py` | shared finding format, line lookup and GitHub annotations |
| `report.py` | combines everything into the PR comment and job summary |
