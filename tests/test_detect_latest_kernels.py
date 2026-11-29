"""Checks for latest-kernel detection used by the scheduled build workflow."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import detect_latest_kernels as detect


def makefile(version: str) -> str:
    major, series, sub = version.split(".")
    return f"VERSION = {major}\nPATCHLEVEL = {series}\nSUBLEVEL = {sub}\n"


class DetectLatestKernelsTests(unittest.TestCase):
    def test_repo_matrix_uses_stored_latest_monthly_and_lts(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "android13" / "5.15.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "android_version": "android13",
                "kernel_version": "5.15",
                "lts": "5.15.200",
                "entries": [
                    {"date": "2025-01", "kernel": "5.15.180", "revision": "r2"},
                    {"date": "2025-03", "kernel": "5.15.190", "revision": "r4"},
                ],
            }), encoding="utf-8")
            matrix = detect.repo_matrix({"android13-5.15"}, Path(temp))
        self.assertEqual([item["os_patch_level"] for item in matrix], ["2025-03", "lts"])
        self.assertEqual(matrix[0]["version"], "5.15.190")
        self.assertEqual(matrix[0]["revision"], "r4")
        self.assertEqual(matrix[0]["sub_level"], "190")
        self.assertEqual(matrix[1]["version"], "5.15.200")

    def test_repo_matrix_handles_legacy_lts_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "android13" / "5.10.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "android_version": "android13",
                "kernel_version": "5.10",
                "entries": [
                    {"date": "2025-09", "kernel": "5.10.240"},
                    {"date": "lts", "kernel": "5.10.260"},
                ],
            }), encoding="utf-8")
            matrix = detect.repo_matrix({"android13-5.10"}, Path(temp))
        self.assertEqual(matrix[0]["version"], "5.10.240")
        self.assertEqual(matrix[1]["version"], "5.10.260")
        self.assertEqual(matrix[1]["os_patch_level"], "lts")

    def test_latest_matrix_selects_newest_release_tag_and_lts(self):
        with (
            patch.object(detect, "fetch_latest_release_tags", return_value={
                "2025-07": ("android13-5.10-2025-07_r2", "sha1"),
                "2025-10": ("android13-5.10-2025-10_r4", "sha2"),
            }),
            patch.object(detect, "fetch_tag_makefile", return_value=makefile("5.10.243")),
            patch.object(detect, "fetch_lts", return_value=makefile("5.10.276")),
        ):
            matrix = detect.latest_matrix({"android13-5.10"})
        self.assertEqual(len(matrix), 2)
        self.assertEqual(matrix[0]["version"], "5.10.243")
        self.assertEqual(matrix[0]["os_patch_level"], "2025-10")
        self.assertEqual(matrix[0]["revision"], "r4")
        self.assertEqual(matrix[1]["version"], "5.10.276")
        self.assertEqual(matrix[1]["os_patch_level"], "lts")

    def test_latest_matrix_skips_unready_monthly_branch(self):
        with (
            patch.object(detect, "fetch_monthly_branches", return_value={"2025-11", "2025-10"}),
            patch.object(detect, "fetch_makefile", side_effect=[None, makefile("6.6.143")]),
            patch.object(detect, "fetch_lts", return_value=makefile("6.6.164")),
        ):
            matrix = detect.latest_matrix({"android15-6.6"})
        self.assertEqual(matrix[0]["version"], "6.6.143")
        self.assertEqual(matrix[0]["os_patch_level"], "2025-10")

    def test_invalid_version_is_rejected(self):
        with self.assertRaises(ValueError):
            detect.make_target("android15", "6.6", "6.12.10", "2025-10")


if __name__ == "__main__":
    unittest.main()