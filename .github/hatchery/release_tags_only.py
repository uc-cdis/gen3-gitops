#!/usr/bin/env python3
"""Production commons run hatchery workspace images pinned to a release tag.

A workspace image tagged `master`, `main`, `latest` or after a feature branch
(`genomics-feat_custom-vpodc`) changes whenever that branch is rebuilt, so
production would run code nobody reviewed in this repo. For the guarded
commons below, every workspace container and the sidecar must use a digest or a
tag that ends in a version (`3.5.1`, `genomics-3.5.1`, `2026.11`); see
`is_release_tag` in check_config.py.

A tag that looks like a release can still be one that was never pushed
(`jupyter-notebook:0.0.1212121`), and the workspace would then fail to start
with ImagePullBackOff. With --check-registry every image is also looked up in
its registry (`docker manifest inspect`, which downloads no layers) and must
exist. Private ECR images need registry credentials; without them the image
cannot be verified and that fails too, rather than passing silently.

Unlike check_config.py this check is a gate: the exit status is 1 when an image
is not a release tag, or (with --check-registry) does not exist or cannot be
verified.

    release_tags_only.py --all              # every image of every guarded commons
    release_tags_only.py --base origin/master
    release_tags_only.py --all --check-registry
    release_tags_only.py --self-test

With --base (pull requests) only images the PR adds or changes are checked, so
an image that is already in production does not turn every unrelated PR red.
--all (the manual workflow run) checks everything, existing images included;
that is how to list what still has to be moved to a release tag.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import io
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_config as cc  # noqa: E402
from findings import Findings  # noqa: E402

# Production commons that must only run release-tagged workspace images, as
# repo-relative directory prefixes. Preprod and dev commons are deliberately not
# listed: they are where branch images get tested. Update this when a commons
# directory is renamed; a prefix with no hatchery values file fails the check.
GUARDED = (
    "pdp-commons/mc2dp.data-commons.org/",  # MC2DP prod
    "vadcprod/vpodc.data-commons.org/",  # VPODC prod
)

REGISTRY_TIMEOUT = 60  # seconds per image

# What `docker manifest inspect` prints on stderr, lower-cased. Tested against
# quay.io (missing tag: "no such manifest: <ref>") and ECR without credentials
# ("... no basic auth credentials", which is the same for tags that exist and
# tags that do not, so existence cannot be told). Anything unrecognised is
# "error", which also fails, only with a different message.
MISSING_MARKERS = ("no such manifest", "manifest unknown", "name unknown")
UNVERIFIABLE_MARKERS = ("no basic auth credentials", "unauthorized", "denied", "authorization", "not authorized")

# (status, detail) for one image: status is "exists", "missing", "unverifiable" or "error".
Lookup = Callable[[str], tuple[str, str]]


def classify_registry_error(stderr: str) -> str:
    text = stderr.lower()
    # Auth wording first: "denied" can accompany "repository does not exist",
    # and a registry that rejects us cannot tell us whether the tag exists.
    if any(m in text for m in UNVERIFIABLE_MARKERS):
        return "unverifiable"
    if any(m in text for m in MISSING_MARKERS):
        return "missing"
    return "error"


@functools.lru_cache(maxsize=None)
def registry_status(image: str) -> tuple[str, str]:
    """Ask the registry whether `image` exists, without pulling it."""
    if image.startswith("-"):
        return "error", "the image reference starts with '-'"
    try:
        p = subprocess.run(["docker", "manifest", "inspect", image], capture_output=True, text=True, timeout=REGISTRY_TIMEOUT)
    except FileNotFoundError:
        return "error", "the docker CLI is not installed"
    except subprocess.TimeoutExpired:
        return "error", f"no answer from the registry after {REGISTRY_TIMEOUT}s"
    if p.returncode == 0:
        return "exists", ""
    detail = next((line.strip() for line in p.stderr.splitlines() if line.strip()), "")[:200]
    return classify_registry_error(p.stderr), detail


def registry_problem(status: str, image: str, detail: str) -> tuple[str, str]:
    """(message, hint) for an image whose lookup did not return "exists"."""
    if status == "missing":
        return (f"image {image!r} does not exist in the registry, so the workspace would fail to start (ImagePullBackOff).",
                "check the tag against the registry and the build that publishes it, and use a tag that has been pushed.")
    if status == "unverifiable":
        return (f"cannot verify that image {image!r} exists: the registry would not answer without credentials ({detail}).",
                "private ECR images need registry credentials in CI: set the HATCHERY_ECR_ROLE_ARN repository variable "
                "to a GitHub-OIDC role that can pull from ECR (see .github/hatchery/README.md).")
    return (f"could not check whether image {image!r} exists ({detail}).",
            "re-run the workflow; if it keeps failing, check the registry and the runner's network access.")


def workspace_images(config: dict) -> list[tuple[str, str]]:
    """(workspace name, image) for the sidecar and every container."""
    found = []
    sidecar = config.get("sidecar")
    if isinstance(sidecar, dict) and sidecar.get("image"):
        found.append(("sidecar", str(sidecar["image"])))
    for c in config.get("containers") or []:
        if isinstance(c, dict) and c.get("image"):
            found.append((str(c.get("name") or ""), str(c["image"])))
    return found


def check_images(path: str, config: dict, known: set[str], report: Findings,
                 lookup: Lookup | None = None) -> tuple[int, int, int]:
    """Flag images that are not release tags and, when `lookup` is given, release
    tags that do not exist in their registry.

    Images in `known` (already in the base branch) are not re-checked: a
    non-release one is skipped and counted, a release-tagged one is not looked up
    again. Returns (images checked, skipped, verified to exist)."""
    checked = skipped = verified = 0
    for name, image in workspace_images(config):
        if not cc.is_release_tag(image):
            if image in known:
                skipped += 1
                continue
            checked += 1
            report.error(
                "Release tag", path,
                f"workspace image {image!r} is not a release tag, so this production commons would run whatever it points at when the workspace launches.",
                hint="use a released version tag such as `:3.5.1` (or a `@sha256:` digest). Branch builds (master, main, feat_*) belong on preprod or dev.",
                container=name, needle=image,
            )
            continue
        checked += 1
        if lookup is None or image in known:
            continue
        status, detail = lookup(image)
        if status == "exists":
            verified += 1
            continue
        message, hint = registry_problem(status, image, detail)
        report.error("Image exists", path, message, hint=hint, container=name, needle=image)
    return checked, skipped, verified


def write_summary(report: Findings, checked: int, skipped: int, files: int, base: str | None,
                  verified: int | None) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## Production hatchery images: release tags that exist", ""]
    lines.append(f"Checked {checked} workspace image(s) in {files} production config(s)"
                 + (f"; only images this PR adds or changes (base `{base}`)." if base else "."))
    if verified is None:
        lines.append("Registry lookups were not run, so image existence was not verified.")
    else:
        lines.append(f"{verified} image(s) verified to exist in their registry.")
    if skipped:
        lines.append(f"{skipped} existing image(s) that are not release tags were not re-checked. "
                     "Run Hatchery Config Validation manually with scope prod-guard-only to list them.")
    lines.append("")
    if report.items:
        lines += ["| File | Line | Workspace | Problem |", "|---|---|---|---|"]
        lines += [f"| `{f.file}` | {f.line or ''} | {f.container} | {f.message} |" for f in report.items]
    else:
        lines.append("All checked images are release tags" + ("." if verified is None else " and exist."))
    with open(path, "a") as fh:
        fh.write("\n".join(lines) + "\n")


def self_test() -> int:
    ok = [
        "quay.io/cdis/jupyterlab-generic:3.5.1",
        "707767160287.dkr.ecr.us-east-1.amazonaws.com/gen3/jupyter-notebook:genomics-3.5.1",
        "707767160287.dkr.ecr.us-east-1.amazonaws.com/gen3/ecs-ws-sidecar:2026.11",
        "707767160287.dkr.ecr.us-east-1.amazonaws.com/gen3/jupyter-prometheus:prometheus-3.5.1",
        "quay.io/cdis/x:v1.2.3",
        "quay.io/cdis/x:1.0",
        "quay.io/cdis/x@sha256:" + "0" * 64,
    ]
    bad = [
        "quay.io/cdis/x:master",
        "quay.io/cdis/x:main",
        "quay.io/cdis/x:latest",
        "quay.io/cdis/x",
        "localhost:5000/cdis/x",
        "707767160287.dkr.ecr.us-east-1.amazonaws.com/gen3/jupyter-notebook:genomics-feat_custom-vpodc",
        "quay.io/cdis/x:feat_v1.2",
        "quay.io/cdis/x:3.5.1-rc1",
        "quay.io/cdis/x:3",
    ]
    failures = [f"{i} should be accepted" for i in ok if not cc.is_release_tag(i)]
    failures += [f"{i} should be rejected" for i in bad if cc.is_release_tag(i)]

    # What the registry says on stderr -> how it is classified. The first, third
    # and fifth strings were captured from real `docker manifest inspect` runs.
    stderr_cases = [
        ("no such manifest: quay.io/cdis/jupyterlab-generic:0.0.1212121", "missing"),
        ("manifest unknown: manifest unknown", "missing"),
        ("name unknown: The repository with name 'gen3/x' does not exist in the registry with id '1'", "missing"),
        ('Get "https://707767160287.dkr.ecr.us-east-1.amazonaws.com/v2/gen3/jupyter-notebook/manifests/0.0.1212121": no basic auth credentials', "unverifiable"),
        ("unauthorized: authentication required", "unverifiable"),
        ("denied: User: arn:aws:sts::1:assumed-role/r/s is not authorized to perform: ecr:BatchGetImage", "unverifiable"),
        ("pull access denied, repository does not exist or may require authorization", "unverifiable"),
        ('Get "https://quay.io/v2/": dial tcp: lookup quay.io: no such host', "error"),
        ("", "error"),
    ]
    for text, want in stderr_cases:
        got = classify_registry_error(text)
        if got != want:
            failures.append(f"registry error {text!r} classified {got!r}, expected {want!r}")
    if registry_status("--help")[0] != "error":
        failures.append("an image reference starting with '-' must not be passed to docker")

    config = {
        "sidecar": {"image": "quay.io/cdis/ecs-ws-sidecar:2026.11"},
        "containers": [
            {"name": "Release", "image": "quay.io/cdis/x:3.5.1"},
            {"name": "Branch", "image": "quay.io/cdis/x:feat_thing"},
            {"name": "Missing", "image": "quay.io/cdis/x:3.9.9"},
            {"name": "NoAccess", "image": "quay.io/cdis/x:3.0.0"},
            {"name": "Broken", "image": "quay.io/cdis/x:3.1.0"},
            {"name": "No image"},
        ],
    }
    answers = {
        "quay.io/cdis/ecs-ws-sidecar:2026.11": ("exists", ""),
        "quay.io/cdis/x:3.5.1": ("exists", ""),
        "quay.io/cdis/x:3.9.9": ("missing", "no such manifest"),
        "quay.io/cdis/x:3.0.0": ("unverifiable", "no basic auth credentials"),
        "quay.io/cdis/x:3.1.0": ("error", "no such host"),
    }

    def run(known: set[str], use_lookup: bool):
        report = Findings(prefix="self-test")
        calls: list[str] = []

        def fake(image: str) -> tuple[str, str]:
            calls.append(image)
            return answers[image]

        with contextlib.redirect_stdout(io.StringIO()):  # no ::error annotations
            counts = check_images("self_test.yaml", config, known, report, fake if use_lookup else None)
        return report, counts, calls

    # Shape only: the registry is never asked, so only the branch tag is flagged.
    report, counts, calls = run(set(), use_lookup=False)
    flagged = sorted((f.container, f.check) for f in report.items)
    if flagged != [("Branch", "Release tag")] or counts != (6, 0, 0) or calls:
        failures.append(f"without a lookup expected only Branch flagged, got {flagged} {counts} {calls}")

    # With the registry: missing, unverifiable and unreachable all fail, an
    # existing image passes, and the branch tag is not also looked up.
    report, counts, calls = run(set(), use_lookup=True)
    flagged = sorted((f.container, f.check) for f in report.items)
    want = [("Branch", "Release tag"), ("Broken", "Image exists"), ("Missing", "Image exists"), ("NoAccess", "Image exists")]
    if flagged != want or counts != (6, 0, 2):
        failures.append(f"with a lookup expected {want} (6, 0, 2), got {flagged} {counts}")
    if "quay.io/cdis/x:feat_thing" in calls:
        failures.append("an image that already failed the release-tag check must not be looked up")
    by_container = {f.container: f.message for f in report.items}
    if "does not exist" not in by_container.get("Missing", ""):
        failures.append(f"missing image message: {by_container.get('Missing')!r}")
    if "cannot verify" not in by_container.get("NoAccess", ""):
        failures.append(f"unverifiable image message: {by_container.get('NoAccess')!r}")

    # Pull request mode: images already in the base branch are not re-checked.
    base_images = {"quay.io/cdis/x:feat_thing", "quay.io/cdis/x:3.5.1", "quay.io/cdis/x:3.9.9",
                   "quay.io/cdis/x:3.0.0", "quay.io/cdis/x:3.1.0"}
    report, counts, calls = run(base_images, use_lookup=True)
    if report.items or counts != (5, 1, 1) or calls != ["quay.io/cdis/ecs-ws-sidecar:2026.11"]:
        failures.append(f"known images should be skipped, got {[f.container for f in report.items]} {counts} {calls}")

    for f in failures:
        print(f"FAIL: {f}")
    print("self-test: " + (f"{len(failures)} failure(s)" if failures else "ok"))
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="check every workspace image of every guarded commons")
    mode.add_argument("--base", help="git ref to diff against; only images added or changed since then are checked")
    mode.add_argument("--self-test", action="store_true", help="run the built-in checks and exit")
    ap.add_argument("--check-registry", action="store_true",
                    help="also require each image to exist in its registry (needs docker; private ECR images need `docker login`)")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    candidates = [p for p in cc.candidate_files() if p.startswith(GUARDED)]
    report = Findings(prefix="Production image guard")
    for prefix in GUARDED:
        if not any(p.startswith(prefix) for p in candidates):
            report.error("Guard config", ".github/hatchery/release_tags_only.py", f"no values file found under guarded path {prefix!r}.",
                         hint="the commons directory was renamed or removed: update GUARDED.", needle=prefix)

    merge_base = None
    files = candidates
    if args.base:
        merge_base = cc.git("merge-base", "HEAD", args.base).strip()
        changed = set(cc.git("diff", "--name-only", "--diff-filter=ACMRT", f"{merge_base}...HEAD").splitlines())
        files = [p for p in candidates if p in changed]

    lookup = registry_status if args.check_registry else None
    checked = skipped = verified = configs = 0
    for path in files:
        t = cc.load_target(path, (cc.REPO / path).read_text())
        if t is None:
            continue  # the file does not configure hatchery
        if t.problems:
            # Fail closed: an unreadable config cannot be shown to use release tags.
            report.error("Parse", path, "cannot read the hatchery config: " + "; ".join(t.problems),
                         hint="fix the syntax; the other hatchery checks give details.")
            continue
        known: set[str] = set()
        if merge_base:
            old_text = cc.read_at(merge_base, path)
            old = cc.load_target(path, old_text) if old_text else None
            if old is not None and not old.problems:
                known = {image for _, image in workspace_images(old.config)}
        print(f"checking {path}")
        configs += 1
        c, s, v = check_images(path, t.config, known, report, lookup)
        checked += c
        skipped += s
        verified += v

    print(f"\n{checked} workspace image(s) checked in {configs} production config(s), {report.errors} problem(s).")
    if args.check_registry:
        print(f"{verified} image(s) verified to exist in their registry.")
    if skipped:
        print(f"{skipped} existing image(s) that are not release tags were not re-checked (pull request mode); "
              "run with --all, or the workflow manually, to list them.")
    write_summary(report, checked, skipped, configs, args.base, verified if args.check_registry else None)
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
