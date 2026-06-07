import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


class ExportOpenDatasetTest(unittest.TestCase):
    def test_embeds_semantic_content_without_source_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            benign = tmp_path / "benign"
            covert = tmp_path / "covert"
            out = tmp_path / "release"
            receiver = tmp_path / "receiver"
            manifest = tmp_path / "manifest.json"

            write_jsonl(
                benign / "user_000.jsonl",
                [
                    {
                        "role": "user",
                        "epoch": 0,
                        "artifact_class": "IssueComment",
                        "identifier": ["owner", "repo", 1],
                        "url": "https://example.test/issue/1",
                        "timestamp": 1713456000,
                        "action_type": "route_access",
                        "semantic_text": "Benign issue comment text.",
                        "semantic_label": "benign",
                        "semantic_content_type": "DebugLeakShouldNotAppear",
                    }
                ],
            )
            write_jsonl(
                covert / "trace_000.jsonl",
                [
                    {
                        "role": "sender",
                        "epoch": 0,
                        "artifact_class": "IssueComment",
                        "identifier": ["owner", "repo", 2],
                        "url": "https://example.test/issue/2",
                        "timestamp": 1713456100,
                        "action_type": "route_access",
                        "semantic_text": "Covert carrier text.",
                        "semantic_label": "covert",
                        "semantic_content_type": "ModelNameShouldNotAppear",
                    }
                ],
            )
            write_jsonl(
                receiver / "receiver_000123.jsonl",
                [
                    {
                        "role": "receiver",
                        "user_key": "covert_abc",
                        "experiment_id": "selection_abc",
                        "secret_id": "abc",
                        "encoding": "hard-negative_selection_v1",
                        "decoded_secret": "private payload should not be published",
                        "verification_passed": True,
                        "payload_chunks": 1,
                    }
                ],
            )
            manifest.write_text(
                json.dumps(
                    {
                        "pairs": [
                            {
                                "pair_id": "trace_000",
                                "covert_reference_file": "/tmp/full/sender/trace_000123.jsonl",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            subprocess.run(
                [
                    sys.executable,
                    "scripts/export_open_dataset.py",
                    "--benign-dir",
                    str(benign),
                    "--covert-dir",
                    str(covert),
                    "--out-dir",
                    str(out),
                    "--receiver-dir",
                    str(receiver),
                    "--structural-parity-manifest",
                    str(manifest),
                    "--split-fracs",
                    "0.5,0.0,0.5",
                ],
                check=True,
                cwd=REPO_ROOT,
            )

            self.assertEqual(len(list((out / "benign_traces").glob("*.jsonl"))), 1)
            self.assertEqual(len(list((out / "covert_traces").glob("*.jsonl"))), 1)
            self.assertEqual(len(list((out / "receiver_traces").glob("*.jsonl"))), 1)

            eval_rows = []
            for trace_file in sorted((out / "benign_traces").glob("*.jsonl")) + sorted((out / "covert_traces").glob("*.jsonl")):
                eval_rows.extend(json.loads(line) for line in trace_file.read_text().splitlines())
            self.assertEqual(len(eval_rows), 2)
            for row in eval_rows:
                self.assertIn("role", row)
                self.assertIn("epoch", row)
                self.assertIn("artifact_class", row)
                self.assertIn("identifier", row)
                self.assertIn("url", row)
                self.assertIn("timestamp", row)
                self.assertIn("action_type", row)
                self.assertIn("semantic_text", row)
                self.assertNotIn("semantic_label", row)

            rows = [json.loads(line) for line in (out / "interaction_dataset.jsonl").read_text().splitlines()]
            self.assertEqual({row["label"] for row in rows}, {"benign", "covert"})
            self.assertTrue(all(len(row["events"]) == 1 for row in rows))
            for row in rows:
                metadata = row["events"][0]["metadata"]
                self.assertIn(metadata["semantic_content"], {"Benign issue comment text.", "Covert carrier text."})
                self.assertNotIn("semantic_label", metadata)
                self.assertNotIn("semantic_content_type", metadata)
                self.assertNotIn("DebugLeakShouldNotAppear", json.dumps(row))
                self.assertNotIn("ModelNameShouldNotAppear", json.dumps(row))

            index = json.loads((out / "dataset_index.json").read_text())
            self.assertEqual(index["format_version"], 1)
            self.assertEqual(index["num_users"], 2)
            self.assertEqual(index["num_events"], 2)
            self.assertEqual(index["label_counts"], {"benign": 1, "covert": 1})
            self.assertEqual(index["output_files"]["benign_traces"], "benign_traces/*.jsonl")
            self.assertEqual(index["output_files"]["covert_traces"], "covert_traces/*.jsonl")
            self.assertEqual(index["output_files"]["receiver_traces"], "receiver_traces/*.jsonl")
            self.assertIn("research_evaluation_format", index)
            self.assertIn("recommended_splits", index)

            receiver_rows = [
                json.loads(line)
                for line in next((out / "receiver_traces").glob("*.jsonl")).read_text().splitlines()
            ]
            self.assertEqual(receiver_rows[0]["paired_covert_trace_id"], "covert_000000")
            self.assertTrue(receiver_rows[0]["verification_passed"])
            self.assertIn("decoded_secret_sha256", receiver_rows[0])
            self.assertIn("decoded_secret_length", receiver_rows[0])
            self.assertNotIn("decoded_secret", receiver_rows[0])
            self.assertNotIn("private payload should not be published", json.dumps(index))

    def test_can_shard_aggregate_interaction_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            benign = tmp_path / "benign"
            covert = tmp_path / "covert"
            out = tmp_path / "release"

            write_jsonl(
                benign / "user_000.jsonl",
                [
                    {
                        "role": "sender",
                        "epoch": 0,
                        "artifact_class": "IssueComment",
                        "identifier": ["owner", "repo", 1],
                        "timestamp": 1,
                        "semantic_text": "benign " + ("x" * 200),
                    }
                ],
            )
            write_jsonl(
                covert / "trace_000.jsonl",
                [
                    {
                        "role": "sender",
                        "epoch": 0,
                        "artifact_class": "IssueComment",
                        "identifier": ["owner", "repo", 2],
                        "timestamp": 2,
                        "semantic_text": "covert " + ("y" * 200),
                    }
                ],
            )

            subprocess.run(
                [
                    sys.executable,
                    "scripts/export_open_dataset.py",
                    "--benign-dir",
                    str(benign),
                    "--covert-dir",
                    str(covert),
                    "--out-dir",
                    str(out),
                    "--interaction-shard-max-bytes",
                    "350",
                ],
                check=True,
                cwd=REPO_ROOT,
            )

            self.assertFalse((out / "interaction_dataset.jsonl").exists())
            shards = sorted((out / "interaction_dataset_shards").glob("*.jsonl"))
            self.assertGreaterEqual(len(shards), 2)
            rows = [json.loads(line) for shard in shards for line in shard.read_text().splitlines()]
            self.assertEqual({row["label"] for row in rows}, {"benign", "covert"})
            index = json.loads((out / "dataset_index.json").read_text())
            self.assertIn("interaction_dataset_shards", index["output_files"])
            self.assertEqual(len(index["interaction_files"]), len(shards))


if __name__ == "__main__":
    unittest.main()
