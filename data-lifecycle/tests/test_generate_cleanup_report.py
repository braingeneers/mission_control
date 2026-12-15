from __future__ import annotations

import csv
import gzip
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import patch

import pandas as pd
from matplotlib.backends.backend_pdf import PdfPages


SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from generate_cleanup_report import (  # noqa: E402
    MAX_SLACK_TEXT_CHARS,
    build_candidates,
    build_cleanup_window_entries,
    compact_candidate_names,
    main,
    monthly_notice_window,
    parse_args,
    render_pdf,
    render_slack_summary,
)


class CleanupReportTest(unittest.TestCase):
    def test_monthly_notices_include_each_boundary_date_exactly_twice(self):
        def inventory(rows):
            frame = pd.DataFrame(rows, columns=["BucketKey", "LastModified"])
            frame["LastModified"] = pd.to_datetime(frame["LastModified"], utc=True)
            return frame

        local = inventory([("bucket/ephys/run/a.bin", "2027-02-15T23:59:59Z")])
        glacier = inventory([
            ("bucket/ephys/run/a.bin", "2027-02-15T23:59:59Z"),
            ("bucket/archive/on-the-boundary.bin", "2027-02-15T00:00:00Z"),
            ("bucket/archive/after-the-boundary.bin", "2027-02-16T00:00:00Z"),
        ])
        expected = {
            "2026-11-15T17:00:00Z": set(),
            "2026-12-15T17:00:00Z": {"bucket/ephys/run/", "bucket/archive/on-the-boundary.bin"},
            "2026-12-18T21:00:00Z": {"bucket/ephys/run/", "bucket/archive/on-the-boundary.bin"},
            "2027-01-15T17:00:00Z": {
                "bucket/ephys/run/", "bucket/archive/on-the-boundary.bin", "bucket/archive/after-the-boundary.bin",
            },
            "2027-02-15T17:00:00Z": {"bucket/archive/after-the-boundary.bin"},
            "2027-03-15T16:00:00Z": set(),
        }
        for run_at, targets in expected.items():
            with self.subTest(run_at=run_at):
                as_of = datetime.fromisoformat(run_at.replace("Z", "+00:00"))
                entries = build_cleanup_window_entries(
                    local, glacier, s3_expire_days=0, cold_storage_expire_days=0,
                    notification_days=90, atomic_directories=["bucket/ephys/*"],
                    now_utc=as_of, notice_window=monthly_notice_window(as_of, 2),
                )
                candidates = build_candidates(entries, "https://data-explorer.example")
                self.assertEqual({row["target"] for row in candidates}, targets)
                self.assertTrue(all(row["deletion_enabled"] is False for row in candidates))

    def test_report_groups_atomic_dataset_and_keeps_non_atomic_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            config = tmp_path / "config.yaml"
            config.write_text(
                """
backup:
  atomic_directories:
    - bucket/ephys/*
deletion:
  s3_expire_days: 30
  cold_storage_expire_days: 365
  notification_days: 90
""".strip()
                + "\n",
                encoding="utf-8",
            )
            catalog = "braingeneers/services/data-lifecycle/archive-generation-catalog"
            local = tmp_path / "local.csv.gz"
            with gzip.open(local, "wt", encoding="utf-8") as output:
                output.write("2025-12-12T00:00:00Z,bucket/ephys/run-a/a.bin,10\n")
                output.write("2025-12-10T00:00:00Z,bucket/ephys/run-a/b.bin,20\n")
                output.write("2025-12-12T00:00:00Z,bucket/ephys/run-a/DATA_LIFECYCLE_RETENTION,0\n")
                output.write("2025-12-12T00:00:00Z,bucket/misc/file.bin,30\n")
                output.write(f"2025-12-12T00:00:00Z,{catalog}/receipt,30\n")
            glacier = tmp_path / "glacier.csv.gz"
            with gzip.open(glacier, "wt", encoding="utf-8") as output:
                output.write("archive,bucket/ephys/run-a/a.bin,10,2025-12-12T00:00:00.000Z,DEEP_ARCHIVE\n")
                output.write("archive,bucket/ephys/run-a/b.bin,20,2025-12-10T00:00:00.000Z,DEEP_ARCHIVE\n")
                output.write("archive,bucket/misc/file.bin,30,2025-12-12T00:00:00.000Z,DEEP_ARCHIVE\n")
                output.write("archive,bucket/archive/only.bin,40,2025-03-02T00:00:00.000Z,DEEP_ARCHIVE\n")
                output.write(
                    "archive,__data_lifecycle_generations__/v1/copy,50,2025-03-02T00:00:00.000Z,DEEP_ARCHIVE\n"
                )
                output.write(f"archive,{catalog}/legacy-copy,50,2025-03-02T00:00:00.000Z,DEEP_ARCHIVE\n")
            activity = tmp_path / "activity.log"
            activity.write_text(
                "CompletedAtUTC,RunStartedAtUTC,BucketKey,UploadedBucketKey,BytesCopied,GlacierBucket,Result\n",
                encoding="utf-8",
            )
            manifest = tmp_path / "backup.json"
            manifest.write_text(
                json.dumps({"schema_version": 1, "status": "complete", "run_id": "backup-1"}),
                encoding="utf-8",
            )
            output_dir = tmp_path / "report"
            argv = [
                "generate_cleanup_report.py",
                "--config",
                str(config),
                "--local-inventory",
                str(local),
                "--glacier-inventory",
                str(glacier),
                "--activity-log",
                str(activity),
                "--backup-manifest",
                str(manifest),
                "--output-dir",
                str(output_dir),
                "--run-id",
                "report-1",
                "--report-uri",
                "s3://bucket/reports/report-1/",
                "--report-url",
                "https://data-explorer.example/report-1",
                "--data-explorer-url",
                "https://data-explorer.example",
                "--as-of",
                "2026-01-01T00:00:00Z",
            ]

            with (
                patch.object(sys, "argv", argv),
                patch.object(PdfPages, "savefig", autospec=True, side_effect=PdfPages.savefig) as save_page,
            ):
                main(parse_args())

            self.assertEqual(save_page.call_count, 2)  # First listing page and cost appendix.
            first_page = save_page.call_args_list[0].args[1]
            first_page_text = "\n".join(text.get_text() for text in first_page.texts)
            self.assertIn("30 days without activity", first_page_text)
            self.assertIn("Glacier-only copies become eligible 365 days", first_page_text)
            self.assertIn("This report covers the next 90 days.", first_page_text)
            self.assertIn("Cleanup candidates 1-3 of 3", first_page_text)

            report = json.loads((output_dir / "cleanup-report.json").read_text(encoding="utf-8"))
            self.assertFalse(report["deletion_enabled"])
            self.assertNotIn("advisory", report)
            self.assertEqual(report["candidate_count"], 3)
            with (output_dir / "glacier-retention-cost.csv").open(newline="", encoding="utf-8") as stream:
                yearly_cost = next(csv.DictReader(stream))
            self.assertEqual(float(yearly_cost["retention_years"]), 1)
            self.assertEqual(int(yearly_cost["retained_objects"]), 6)
            atomic = [
                item for item in report["candidates"] if item["target_type"] == "atomic_dataset"
            ]
            self.assertEqual(len(atomic), 1)
            self.assertEqual(atomic[0]["object_count"], 2)
            self.assertTrue(all(len(item["membership_sha256"]) == 64 for item in report["candidates"]))
            self.assertTrue(
                all(
                    "DATA_LIFECYCLE_RETENTION" not in item["target"]
                    for item in report["candidates"]
                )
            )
            slack_summary = (output_dir / "cleanup-report-slack.txt").read_text(
                encoding="utf-8"
            )
            self.assertTrue(slack_summary.startswith(
                "*Lab data storage notice · please check your datasets*\n\n"
                "We’re sharing this notice to give anyone who owns or uses the listed datasets or files "
                "time to review them before cleanup begins."
            ))
            self.assertIn("<https://data-explorer.example/report-1|Download the report (PDF)>\n\n", slack_summary)
            self.assertIn("on or after *Jan 11, 2026 (UTC)*", slack_summary)
            self.assertIn("Each date heading shows when cleanup could begin", slack_summary)
            self.assertIn("1 dataset and 2 standalone files", slack_summary)
            self.assertIn(
                "Open *Dataset management* and choose *Keep data longer* under *Protect this data*.",
                slack_summary,
            )
            self.assertIn("Before removing a file from S3", slack_summary)
            self.assertIn("The Glacier copy stays available. Reply in this Slack thread if you need it restored.", slack_summary)
            self.assertNotIn("takes longer", slack_summary)
            self.assertIn("Their dates apply to the Glacier copy itself.", slack_summary)
            self.assertIn(
                "\n\n*On or after Jan 11, 2026*\n• `run-a` (2 files)\n• `file.bin`\n\n"
                "*On or after Mar 2, 2026*\n• `only.bin` (Archive only)\n",
                slack_summary,
            )
            self.assertNotIn("bucket/ephys", slack_summary)
            self.assertIn("<https://data-explorer.example|Data Explorer>", slack_summary)
            self.assertEqual(slack_summary.count("https://"), 2)
            self.assertNotIn("Automatic deletion", slack_summary)
            self.assertLessEqual(len(slack_summary.rstrip("\n")), MAX_SLACK_TEXT_CHARS)
            self.assertFalse((output_dir / "completion-notification.json").exists())
            completion = json.loads(
                (output_dir / "completion-manifest.json").read_text(encoding="utf-8")
            )
            self.assertIn("cleanup-report-slack.txt", completion["artifacts"])
            self.assertNotIn("completion-notification.json", completion["artifacts"])
            html_report = (output_dir / "cleanup-report.html").read_text(encoding="utf-8")
            self.assertIn("Scheduled deletions", html_report)
            self.assertNotIn("Automatic deletion", html_report)
            self.assertGreater((output_dir / "cleanup-report.pdf").stat().st_size, 0)

    def test_pdf_paginates_all_displayed_candidates_in_order(self):
        candidates = [
            {
                "phase": "s3",
                "target_type": "file",
                "target": f"bucket/recording-{index:03}.h5",
                "object_count": 1,
                "policy_eligible_at": "2027-02-15T00:00:00+00:00",
            }
            for index in range(61)
        ]
        generated_at = datetime(2026, 12, 15, tzinfo=timezone.utc)
        with (
            patch("generate_cleanup_report.PdfPages") as pdf_pages,
            patch("generate_cleanup_report.MAX_PDF_CANDIDATES", 60),
        ):
            render_pdf(
                Path("unused.pdf"), generated_at, candidates, [],
                s3_expire_days=2531,
                cold_storage_expire_days=3650,
                notification_days=90,
                notice_window=monthly_notice_window(generated_at, 2),
            )

        pages = [call.args[0] for call in pdf_pages.return_value.__enter__.return_value.savefig.call_args_list]
        self.assertEqual(len(pages), 3)
        rendered_names = []
        for index, page in enumerate(pages, start=1):
            self.assertIn(f"Page {index} of 3", [text.get_text() for text in page.texts])
            table = page.axes[0].tables[0].get_celld()
            row_count = len(table) // 4 - 1  # Each row has four cells, including the header.
            rendered_names.extend(table[row, 2].get_text().get_text() for row in range(1, row_count + 1))
            if index == 2:
                self.assertGreaterEqual(row_count, 36)

        self.assertEqual(rendered_names, [f"recording-{index:03}.h5" for index in range(60)])
        first_page_text = "\n".join(text.get_text() for text in pages[0].texts)
        self.assertIn("Dec 16, 2026 through Feb 15, 2027 (UTC)", first_page_text)
        last_page_text = "\n".join(text.get_text() for text in pages[-1].texts)
        self.assertIn("Showing the first 60 candidates. The CSV and JSON contain all 61.", last_page_text)

    def test_slack_summary_handles_an_empty_report(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cleanup-report-slack.txt"
            render_slack_summary(
                path,
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                [],
                "https://data-explorer.example/report-1",
                "https://data-explorer.example",
            )
            summary = path.read_text(encoding="utf-8")

            self.assertTrue(summary.startswith("*Research data storage update*\n\n"))
            self.assertIn("No datasets or files are due for cleanup in this reporting window.", summary)
            self.assertNotIn("*When cleanup could begin (UTC)*", summary)
            self.assertEqual(summary.count("https://"), 1)
            self.assertLessEqual(len(summary.rstrip("\n")), MAX_SLACK_TEXT_CHARS)

    def test_compact_candidate_names_adds_only_needed_parent_segments(self):
        candidates = [
            {"target": "braingeneers/ephys/project-a/shared", "phase": "s3"},
            {"target": "braingeneers/ephys/project-b/shared", "phase": "s3"},
            {"target": "braingeneers/ephys/unique", "phase": "s3"},
        ]

        self.assertEqual(
            compact_candidate_names(candidates),
            ["project-a/shared", "project-b/shared", "unique"],
        )

    def test_slack_summary_uses_limit_for_compact_items_not_item_links(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cleanup-report-slack.txt"
            candidates = [
                {
                    "phase": "s3",
                    "target_type": "atomic_dataset",
                    "target": f"braingeneers/ephys/project-{index:03d}/dataset-{index:03d}",
                    "object_count": 20 + index,
                    "policy_eligible_at": f"2026-01-{1 + (index % 28):02d}T00:00:00+00:00",
                    "data_explorer_url": f"https://data-explorer.example/dataset-{index:03d}",
                }
                for index in range(200)
            ]
            candidates.sort(key=lambda item: (item["policy_eligible_at"], item["target"]))

            render_slack_summary(
                path,
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                candidates,
                "https://data-explorer.example/?file=cleanup-report.pdf",
                "https://data-explorer.example",
            )
            summary = path.read_text(encoding="utf-8")

            self.assertLessEqual(len(summary.rstrip("\n")), MAX_SLACK_TEXT_CHARS)
            self.assertEqual(summary.count("https://"), 2)
            self.assertNotIn("data-explorer.example/dataset-", summary)
            self.assertIn("See the report for", summary)
            self.assertIn("\n\n*On or after Jan 1, 2026*\n• ", summary)

            with patch("generate_cleanup_report.MAX_PDF_CANDIDATES", 100):
                render_slack_summary(
                    path,
                    datetime(2026, 1, 1, tzinfo=timezone.utc),
                    candidates,
                    "https://data-explorer.example/?file=cleanup-report.pdf",
                    "https://data-explorer.example",
                    candidates_url="https://data-explorer.example/?file=cleanup-candidates.csv",
                )
            summary = path.read_text(encoding="utf-8")
            self.assertIn("<https://data-explorer.example/?file=cleanup-candidates.csv|Download the complete file and dataset list (CSV)>", summary)
            self.assertIn("See the complete list above for", summary)
            self.assertLessEqual(len(summary.rstrip("\n")), MAX_SLACK_TEXT_CHARS)

    def test_slack_summary_only_offers_dataset_action_when_applicable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cleanup-report-slack.txt"
            candidate = {
                "target_type": "file",
                "target": "bucket/notes & <!channel>\n`a`.txt",
                "object_count": 1,
                "policy_eligible_at": "2026-01-20T00:00:00+01:00",
            }
            for phase in ("s3", "glacier"):
                with self.subTest(phase=phase):
                    render_slack_summary(
                        path,
                        datetime(2026, 1, 1, tzinfo=timezone.utc),
                        [{**candidate, "phase": phase}],
                        "https://data-explorer.example/?file=cleanup-report.pdf",
                        "https://data-explorer.example",
                    )
                    summary = path.read_text(encoding="utf-8")
                    self.assertNotIn("*Keep data longer*", summary)
                    self.assertIn("1 standalone file", summary)
                    self.assertIn("\n\n*On or after Jan 19, 2026*\n", summary)
                    self.assertIn("• `notes &amp; &lt;!channel&gt; 'a'.txt`", summary)
                    self.assertIn("reply in this slack thread", summary.lower())
                    self.assertEqual("Archive only" in summary, phase == "glacier")
                    self.assertEqual("The Glacier copy stays available." in summary, phase == "s3")
                    self.assertEqual("Their dates apply to the Glacier copy itself." in summary, phase == "glacier")
