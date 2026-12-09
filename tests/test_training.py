import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import laya
import server


QUESTIONS = {
    "color": {
        "type": "choice",
        "instructions": "Classify the semantic color role",
        "criteria": {
            "background": "Page background",
            "text": "Main text",
        },
    }
}


def rows(count_per_label=10):
    result = []
    for index in range(count_per_label):
        result.append({
            "state": {"id": f"bg-{index}", "value": "#fff"},
            "gold": {"color": "background"},
        })
        result.append({
            "state": {"id": f"text-{index}", "value": "#111"},
            "gold": {"color": "text"},
        })
    return result


class FakeAgent:
    def fit(self, examples, questions, folds, calibrate, target_precision):
        return {
            "heads": {"color": {"fitted": True, "used_by_auto": True}},
            "n_rows": len(examples),
            "serving": ["color"],
            "calibration": {"target_precision": target_precision},
        }

    def save_calibration(self, path):
        target = Path(path)
        (target / "heads.npz").write_bytes(b"heads")
        (target / "calibration.json").write_text("{}")
        (target / "manifest.json").write_text("{}")
        return {"path": path, "heads": ["color"], "calibrated": True}


class TrainingEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.old_dir = server.DESIGN_SYSTEM_TRAINING_DIR
        server.DESIGN_SYSTEM_TRAINING_DIR = Path(self.temporary.name)
        server._training_active_job = None

    def tearDown(self):
        server.DESIGN_SYSTEM_TRAINING_DIR = self.old_dir
        server._training_active_job = None
        self.temporary.cleanup()

    def test_rejects_too_few_rows(self):
        with self.assertRaisesRegex(ValueError, "folds=5|at least"):
            server._validate_training_request({"questions": QUESTIONS, "rows": rows(2)})

    def test_job_creates_review_only_artifact_without_persisting_rows(self):
        with patch.object(laya, "Agent", FakeAgent):
            job = server.start_training_job({
                "questions": QUESTIONS,
                "rows": rows(),
                "dataset": {"name": "unit-test"},
            })
            for _ in range(100):
                result = server._read_job(job["id"])
                if result and result["status"] in {"completed", "failed"}:
                    break
                time.sleep(0.02)

        self.assertEqual("completed", result["status"])
        self.assertEqual("manual-review-required", result["activation"])
        self.assertNotIn("rows", result)
        self.assertEqual(64, len(result["artifact_sha256"]))
        archive = server._job_dir(job["id"]) / "policy.zip"
        with zipfile.ZipFile(archive) as policy:
            self.assertTrue(
                {"questions.json", "heads.npz", "calibration.json", "manifest.json"}
                <= set(policy.namelist())
            )


if __name__ == "__main__":
    unittest.main()
