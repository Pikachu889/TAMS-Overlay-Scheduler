"""Verification tests for Phase 65 charts, exports, report, and docs."""

from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SPIKES = ROOT / "spikes"
for _p in (str(SRC), str(SPIKES)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from phase65_generate_charts import (  # noqa: E402
    CHART_FILENAMES,
    REQUIRED_INPUT_FILES,
    generate_phase65_deliverables,
)
from tams.security import redact_secrets  # noqa: E402

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class TestPhase65ChartsAndReport(unittest.TestCase):
    def test_generated_png_charts_valid_and_nontrivial(self) -> None:
        charts_dir = ROOT / "phase65-output" / "charts"
        self.assertTrue(charts_dir.is_dir(), "phase65-output/charts directory missing")
        for cname in CHART_FILENAMES:
            path = charts_dir / cname
            self.assertTrue(path.is_file(), f"Missing chart: {cname}")
            raw = path.read_bytes()
            self.assertGreater(len(raw), 10_000, f"Chart too small: {cname} ({len(raw)} bytes)")
            self.assertTrue(raw.startswith(PNG_SIGNATURE), f"Invalid PNG signature: {cname}")

    def test_exported_data_and_manifest_integrity(self) -> None:
        data_dir = ROOT / "phase65-output" / "data"
        self.assertTrue(data_dir.is_dir(), "phase65-output/data directory missing")

        for fname in REQUIRED_INPUT_FILES:
            path = data_dir / fname
            self.assertTrue(path.is_file(), f"Missing exported data file: {fname}")
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern found in {fname}")
            if fname.endswith(".json"):
                parsed = json.loads(text)
                self.assertEqual(parsed.get("mode"), "simulated", f"{fname} must be labeled simulated")
            else:
                with path.open("r", encoding="utf-8", newline="") as fh:
                    rows = list(csv.DictReader(fh))
                self.assertGreater(len(rows), 0, f"{fname} has no rows")

        manifest_path = data_dir / "phase65_chart_manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest_text = manifest_path.read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(manifest_text), manifest_text)
        manifest = json.loads(manifest_text)
        self.assertEqual(manifest["mode"], "simulated")
        self.assertEqual(manifest["repetitions"], 10)
        self.assertEqual(set(manifest["generated_charts"].keys()), set(CHART_FILENAMES))
        self.assertEqual(len(manifest["eval_scenarios"]), 10)
        self.assertEqual(manifest["tams_adaptive_vs_rr"], {"wins": 8, "ties": 2, "losses": 0})

    def test_generator_reproducible_in_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "phase65_tmp"
            manifest = generate_phase65_deliverables(ROOT / "phase64-output", out_dir)
            self.assertEqual(manifest["mode"], "simulated")
            for cname in CHART_FILENAMES:
                cpath = out_dir / "charts" / cname
                self.assertTrue(cpath.is_file())
                self.assertTrue(cpath.read_bytes().startswith(PNG_SIGNATURE))
            self.assertTrue((out_dir / "data" / "phase65_chart_manifest.json").is_file())

    def test_cn_final_report_structure_and_secret_hygiene(self) -> None:
        report_path = ROOT / "docs" / "phase65_cn_final_report.md"
        self.assertTrue(report_path.is_file())
        text = report_path.read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(text), text, "Secret pattern flagged in CN final report")

        for section in (
            "## 1. Executive Summary",
            "## 2. Algorithm Design and Mathematical Formulation",
            "## 3. Comparison: Round-Robin vs.",
            "## 4. Experimental Methodology",
            "## 5. Hardware, Software & Network Assumptions",
            "## 6. Exact Reproduction Commands",
            "## 7. Measured Simulated Results",
            "## 8. Separate Saved Live Reference Results",
            "## 9. Honest Limitations",
        ):
            self.assertIn(section, text)

        for cname in CHART_FILENAMES:
            self.assertIn(cname, text, f"Report missing link to chart {cname}")

        # Honest negative / tie / live separation assertions
        for marker in ("equal_speeds", "variable_latency", "sudden_slowdown", "temporary_outage", "route_recovery", "mode=\"simulated\"", "mode=\"live\"", "57.782", "9.133", "110.00"):
            self.assertIn(marker, text, f"Report missing required metric/marker: {marker}")

    def test_readme_links_phase65_and_clean(self) -> None:
        readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(readme_text), readme_text, "Secret pattern flagged in README.md")
        self.assertIn("phase65_cn_final_report.md", readme_text)
        self.assertIn("phase65_generate_charts.py", readme_text)
        self.assertIn("phase65-output/charts/", readme_text)


if __name__ == "__main__":
    unittest.main()
