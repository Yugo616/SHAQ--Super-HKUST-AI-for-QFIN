from __future__ import annotations

import runpy
import unittest
from pathlib import Path


class ReleaseConfigGovernanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scanner = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/validate_release.py")
        )

    def check_config(self, config, filename="example.json"):
        known = {prefix: {f"{prefix}-example"} for prefix in ("REF", "DEC", "EXP")}
        self.scanner["validate_config_bindings"](Path(filename), config, known)

    def test_unregistered_experimental_config_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "parameter binding coverage"):
            self.check_config({"schema_version": 1, "risk": {"limit": 0.2}})

    def test_new_formal_file_needs_complete_registered_bindings(self):
        self.check_config({
            "schema_version": 1, "run_id": "example", "limit": 0.2,
            "parameter_bindings": {"limit": ["REF-example", "DEC-example", "EXP-example"]},
        })

    def test_missing_binding_is_rejected_even_for_unknown_filename(self):
        with self.assertRaisesRegex(ValueError, "parameter binding coverage"):
            self.check_config({"limit": 0.2, "parameter_bindings": {}})

    def test_unknown_reference_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unregistered REF"):
            self.check_config({
                "limit": 0.2,
                "parameter_bindings": {"limit": ["REF-unknown", "DEC-example", "EXP-example"]},
            })

    def test_malformed_binding_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid parameter binding"):
            self.check_config({"limit": 0.2, "parameter_bindings": {"limit": "REF-example"}})

    def test_readiness_sections_exclude_governance_metadata(self):
        section = {
            "reference_id": "REF-example", "decision_id": "DEC-example",
            "experiment_id": "EXP-example", "minimum": 1,
            "parameter_bindings": {"minimum": ["REF-example", "DEC-example", "EXP-example"]},
        }
        self.check_config({name: dict(section) for name in ("probability", "cost", "net_profit")}, "readiness.json")


if __name__ == "__main__":
    unittest.main()
