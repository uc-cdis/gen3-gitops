#!/usr/bin/env python3
"""Production commons run hatchery workspace images pinned to a release tag.

A workspace image tagged `master`, `main`, `latest` or after a feature branch
(`genomics-feat_custom-vpodc`) changes whenever that branch is rebuilt, so
production would run code nobody reviewed in this repo. For the guarded
commons below, every workspace container and the sidecar must use a digest or a
tag that ends in a version (`3.5.1`, `genomics-3.5.1`, `2026.11`); see
`is_release_tag` in check_config.py.

Unlike check_config.py this check is a gate: the exit status is 1 when an image
is not a release tag.

    release_tags_only.py --all              # every image of every guarded commons
    release_tags_only.py --base origin/master
    release_tags_only.py --self-test

With --base (pull requests) only images the PR adds or changes are checked, so
an image that is already in production does not turn every unrelated PR red.
--all (the manual workflow run) checks everything, existing images included;
that is how to list what still has to be moved to a release tag.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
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


def check_images(path: str, config: dict, known: set[str], report: Findings) -> tuple[int, int]:
    """Flag images that are not release tags. Images in `known` (already in the
    base branch) are skipped and counted. Returns (images checked, skipped)."""
    checked = skipped = 0
    for name, image in workspace_images(config):
        if cc.is_release_tag(image):
            checked += 1
        elif image in known:
            skipped += 1
        else:
            checked += 1
            report.error(
                "Release tag", path,
                f"workspace image {image!r} is not a release tag, so this production commons would run whatever it points at when the workspace launches.",
                hint="use a released version tag such as `:3.5.1` (or a `@sha256:` digest). Branch builds (master, main, feat_*) belong on preprod or dev.",
                container=name, needle=image,
            )
    return checked, skipped


def write_summary(report: Findings, checked: int, skipped: int, files: int, base: str | None) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## Production hatchery images: release tags only", ""]
    lines.append(f"Checked {checked} workspace image(s) in {files} production config(s)"
                 + (f"; only images this PR adds or changes (base `{base}`)." if base else "."))
    if skipped:
        lines.append(f"{skipped} existing image(s) that are not release tags were not re-checked. "
                     "Run this workflow manually (Actions → Run workflow) to list them.")
    lines.append("")
    if report.items:
        lines += ["| File | Line | Workspace | Problem |", "|---|---|---|---|"]
        lines += [f"| `{f.file}` | {f.line or ''} | {f.container} | {f.message} |" for f in report.items]
    else:
        lines.append("All checked images are release tags.")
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

    config = {
        "sidecar": {"image": "quay.io/cdis/ecs-ws-sidecar:master"},
        "containers": [
            {"name": "Release", "image": "quay.io/cdis/x:3.5.1"},
            {"name": "Branch", "image": "quay.io/cdis/x:feat_thing"},
            {"name": "No image"},
        ],
    }

    def run(known: set[str]):
        report = Findings(prefix="self-test")
        with contextlib.redirect_stdout(io.StringIO()):  # no ::error annotations
            counts = check_images("self_test.yaml", config, known, report)
        return report, counts

    report, counts = run(set())
    flagged = sorted(f.container for f in report.items)
    if flagged != ["Branch", "sidecar"] or counts != (3, 0):
        failures.append(f"expected Branch and sidecar flagged, got {flagged} {counts}")
    report, counts = run({"quay.io/cdis/x:feat_thing", "quay.io/cdis/ecs-ws-sidecar:master"})
    if report.items or counts != (1, 2):
        failures.append(f"known images should be skipped, got {[f.container for f in report.items]} {counts}")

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

    checked = skipped = configs = 0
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
        c, s = check_images(path, t.config, known, report)
        checked += c
        skipped += s

    print(f"\n{checked} workspace image(s) checked in {configs} production config(s), {report.errors} not a release tag.")
    if skipped:
        print(f"{skipped} existing image(s) that are not release tags were not re-checked (pull request mode); "
              "run with --all, or the workflow manually, to list them.")
    write_summary(report, checked, skipped, configs, args.base)
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
