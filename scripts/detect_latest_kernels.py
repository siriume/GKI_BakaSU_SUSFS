"""Detect the newest GKI branch/tag targets for each KMI.

``repo`` mode reads the versions already stored in ``data/`` (used by scheduled
runs so repeated builds keep matching source archives and ccache snapshots).
``latest`` mode queries the upstream kernel branches/tags for the newest
monthly target and the newest LTS branch of each KMI.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from gki_fetch import (
    DATA_DIR,
    TARGETS,
    fetch_latest_release_tags,
    fetch_lts,
    fetch_makefile,
    fetch_monthly_branches,
    fetch_tag_makefile,
    parse_version,
)


def target_groups() -> list[str]:
    return [f"{android}-{kernel}" for android, kernel in TARGETS]


def _version_parts(android: str, kernel: str, version: str) -> tuple[str, str]:
    parts = version.split(".")
    if len(parts) != 3 or f"{parts[0]}.{parts[1]}" != kernel:
        raise ValueError(f"invalid kernel version {version!r} for {android}-{kernel}")
    return version, parts[2]


def make_target(android: str, kernel: str, version: str, patch_level: str,
                revision: str = "") -> dict[str, str]:
    full_version, sublevel = _version_parts(android, kernel, version)
    item = {
        "android_version": android,
        "kernel_version": kernel,
        "sub_level": sublevel,
        "os_patch_level": patch_level,
        "revision": revision,
        "version": full_version,
        "label": f"{full_version}-{android}-{patch_level}",
    }
    return item


def repo_matrix(selected: set[str], data_dir: Path = Path(DATA_DIR)) -> list[dict[str, str]]:
    matrix: list[dict[str, str]] = []
    for android, kernel in TARGETS:
        group = f"{android}-{kernel}"
        if selected and group not in selected:
            continue
        path = data_dir / android / f"{kernel}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("entries", [])
        monthly = [entry for entry in entries if entry.get("date") != "lts"]
        if monthly:
            latest = max(monthly, key=lambda entry: entry["date"])
            matrix.append(make_target(
                android, kernel, latest["kernel"], latest["date"],
                latest.get("revision", ""),
            ))
        lts_version = data.get("lts")
        lts_revision = data.get("lts_revision", "")
        if lts_version is None:
            legacy = next((entry for entry in entries if entry.get("date") == "lts"), None)
            if legacy is not None:
                lts_version = legacy["kernel"]
                lts_revision = legacy.get("revision", "")
        if lts_version is not None:
            matrix.append(make_target(android, kernel, lts_version, "lts", lts_revision or ""))
    return matrix


def latest_matrix(selected: set[str]) -> list[dict[str, str]]:
    matrix: list[dict[str, str]] = []
    for (android, kernel), (_, _, dep_cutoff) in TARGETS.items():
        group = f"{android}-{kernel}"
        if selected and group not in selected:
            continue
        if kernel in ("5.10", "5.15"):
            tags = fetch_latest_release_tags(android, kernel)
            date = max(tags)
            tag, sha = tags[date]
            ver = parse_version(fetch_tag_makefile(tag, sha))
            if ver is None:
                raise RuntimeError(f"failed to parse Makefile for {tag}")
            revision = "r" + tag.rsplit("_r", 1)[1]
            monthly = make_target(android, kernel, ".".join(ver), date, revision)
        else:
            branches = sorted(fetch_monthly_branches(android, kernel), reverse=True)
            monthly = None
            for date in branches:
                text = fetch_makefile(android, kernel, date, dep_cutoff)
                if text is None:
                    continue
                ver = parse_version(text)
                if ver is None:
                    continue
                monthly = make_target(android, kernel, ".".join(ver), date)
                break
            if monthly is None:
                raise RuntimeError(f"no monthly branch found for {android}-{kernel}")
        matrix.append(monthly)

        lts_text = fetch_lts(android, kernel)
        if lts_text is None:
            raise RuntimeError(f"LTS branch not found for {android}-{kernel}")
        lts_ver = parse_version(lts_text)
        if lts_ver is None:
            raise RuntimeError(f"failed to parse LTS Makefile for {android}-{kernel}")
        matrix.append(make_target(android, kernel, ".".join(lts_ver), "lts"))
    return matrix


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("repo", "latest"), default="repo")
    parser.add_argument("--target", action="append", choices=target_groups(), default=[])
    args = parser.parse_args(argv)
    selected = set(args.target or [])
    if args.source == "repo":
        matrix = repo_matrix(selected)
    else:
        matrix = latest_matrix(selected)
    for item in matrix:
        print(
            f"::notice::detected {item['android_version']}-{item['kernel_version']}: "
            f"{item['version']} ({item['os_patch_level']}"
            f"{'-' + item['revision'] if item['revision'] else ''})",
            file=sys.stderr,
        )
    print(json.dumps(matrix, separators=(",", ":"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"::error::failed to detect kernel targets: {error}", file=sys.stderr)
        sys.exit(1)