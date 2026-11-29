"""Read the BakaSU kernel version code from the checked-out revision."""

import re
import subprocess
import sys
from pathlib import Path


def version_code(repository: Path) -> int:
    kernel = repository / "kernel"
    definitions = kernel / "Kbuild"
    if not definitions.is_file():
        definitions = kernel / "Makefile"
    source = definitions.read_text(encoding="utf-8")
    formula = re.search(
        r"^\s*KSU_VERSION\s*:?=\s*\$\(shell expr (\d+)\s*\+\s*"
        r"\$\(KSU_LOCAL_VERSION\)(?:\s*\+\s*(\d+))?\)",
        source,
        re.MULTILINE,
    )
    revision = re.search(
        r"^\s*KSU_LOCAL_VERSION\s*:?=.*?\brev-list --count (HEAD|\$\(REPO_BRANCH\))",
        source,
        re.MULTILINE,
    )
    if formula is None or revision is None:
        raise ValueError(f"Unsupported BakaSU kernel version formula in {definitions}")

    ref = revision[1]
    if ref == "$(REPO_BRANCH)":
        branch = re.search(r"^\s*REPO_BRANCH\s*:?=\s*([^\s#]+)", source, re.MULTILINE)
        if branch is None:
            raise ValueError(f"Missing BakaSU version branch in {definitions}")
        ref = f"refs/remotes/origin/{branch[1]}"
    count = subprocess.check_output(
        ["git", "-C", str(repository), "rev-list", "--count", ref], text=True
    )
    return int(formula[1]) + int(count) + int(formula[2] or 0)


if __name__ == "__main__":
    print(version_code(Path(sys.argv[1])))
