#!/usr/bin/env python3
"""Generate the monthly data-retention report bundle."""

from __future__ import annotations

import argparse
import csv
import html
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import matplotlib
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402
from matplotlib.font_manager import FontProperties  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402
from matplotlib.textpath import TextToPath  # noqa: E402

from cleanup_membership import Member, candidate_identifier, membership_sha256
from generate_puts_deletes import (
    apply_last_modified_updates,
    build_cleanup_window_entries,
    load_config_file,
    load_inventories,
)
from glacier_cost_analysis_plot import (
    DEFAULT_COST_PER_GB_MONTH,
    DEFAULT_PER_OBJECT_OVERHEAD_BYTES,
    build_retention_points,
    parse_inventory_summary,
)


SOURCE_IDS = {
    ("braingeneers", "ephys"): "ephys",
    ("braingeneers", "imaging"): "imaging",
    ("braingeneers", "braindance"): "braindance",
    ("braingeneers", "integrated"): "integrated",
    ("braingeneers", "fluidics"): "fluidics",
    ("braingeneers", ""): "bucket-braingeneers",
    ("streamscope", ""): "bucket-streamscope",
    ("braingeneersdev", ""): "bucket-braingeneersdev",
    ("braingeneerscache", ""): "bucket-braingeneerscache",
}
MAX_SLACK_TEXT_CHARS = 3_500
MAX_PDF_CANDIDATES = 240
PDF_PAGE_SIZE = (11, 8.5)
PDF_TABLE_LEFT = 0.06
PDF_TABLE_WIDTH = 0.88
PDF_TABLE_BOTTOM = 0.09
PDF_FIRST_TABLE_TOP = 0.53
PDF_TABLE_TOP = 0.90
PDF_ROW_HEIGHT = 0.021
PDF_COLUMNS = (0.16, 0.12, 0.62, 0.10)
PDF_CELL_PADDING = 0.04
PDF_LIST_FONT_SIZE = 8.6
POLICY_URL = "https://github.com/braingeneers/mission_control/tree/main/data-lifecycle#retention-controls"
PDF_NAVY = "#123047"
PDF_TEAL = "#168C8C"
PDF_ORANGE = "#E08A32"
PDF_INK = "#18323F"
PDF_MUTED = "#5C7180"
PDF_RULE = "#D8E3E8"
PDF_PALE = "#F4F8FA"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--local-inventory", required=True)
    parser.add_argument("--glacier-inventory", required=True)
    parser.add_argument("--activity-log", required=True)
    parser.add_argument("--backup-manifest", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--report-uri", required=True)
    parser.add_argument("--report-url", help="Authenticated browser URL included in report summaries")
    parser.add_argument("--candidates-url", help="Authenticated download URL for the complete candidate CSV")
    parser.add_argument("--data-explorer-url", default="https://data-explorer.braingeneers.gi.ucsc.edu")
    parser.add_argument("--as-of", help="UTC date/time for reproducible reports")
    return parser.parse_args()


def monthly_notice_window(generated_at: datetime, months: int) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Use whole UTC dates between the monthly notices on the 15th."""
    today = pd.Timestamp(generated_at).tz_convert("UTC").normalize()
    notice_day = today.replace(day=15)
    if notice_day > today:
        notice_day -= pd.DateOffset(months=1)
    day = pd.Timedelta(days=1)
    return notice_day + day, notice_day + pd.DateOffset(months=months) + day


def deep_link(base_url: str, phase: str, grouping_type: str, grouping_key: str, bucket_key: str, candidate_id: str) -> str:
    bucket, _, object_key = bucket_key.partition("/")
    first_segment = object_key.split("/", 1)[0] if object_key else ""
    structured_source = SOURCE_IDS.get((bucket, first_segment))
    if grouping_type == "atomic" and structured_source:
        dataset_id = grouping_key.rstrip("/").rsplit("/", 1)[-1]
        query = urlencode({"source": structured_source, "dataset": dataset_id})
        return f"{base_url.rstrip('/')}/?{query}"

    bucket_source = SOURCE_IDS.get((bucket, ""))
    if phase == "s3" and bucket_source:
        relative_key = object_key
        folder = relative_key.rsplit("/", 1)[0] if "/" in relative_key else ""
        parameters = {"source": bucket_source, "file": relative_key}
        if folder:
            parameters["prefix"] = folder
        return f"{base_url.rstrip('/')}/?{urlencode(parameters)}"

    # A Glacier-only object cannot be resolved by browsing current Ceph data.
    # Data Explorer validates this opaque id against the latest report pointer.
    return f"{base_url.rstrip('/')}/?{urlencode({'candidate': candidate_id})}"


def build_candidates(cleanup: pd.DataFrame, base_url: str) -> list[dict[str, object]]:
    candidates: list[dict[str, object]] = []
    atomic_rows = cleanup[cleanup["GroupingType"] == "atomic"]
    for (phase, grouping_key), rows in atomic_rows.groupby(["CleanupPhase", "GroupingKey"]):
        effective = rows["SourceLastModified"].max()
        eligible = rows["ScheduledCleanupDate"].max()
        item: dict[str, object] = {
            "phase": phase,
            "target_type": "atomic_dataset",
            "target": grouping_key,
            "representative_key": rows.iloc[0]["BucketKey"],
            "object_count": int(len(rows)),
            "effective_last_modified": pd.Timestamp(effective).isoformat(),
            "policy_eligible_at": pd.Timestamp(eligible).isoformat(),
            "deletion_enabled": False,
        }
        item["candidate_id"] = candidate_identifier(item)
        item["data_explorer_url"] = deep_link(
            base_url,
            str(phase),
            "atomic",
            str(grouping_key),
            str(item["representative_key"]),
            str(item["candidate_id"]),
        )
        candidates.append(item)

    for row in cleanup[cleanup["GroupingType"] != "atomic"].itertuples(index=False):
        item = {
            "phase": row.CleanupPhase,
            "target_type": "file",
            "target": row.BucketKey,
            "representative_key": row.BucketKey,
            "object_count": 1,
            "effective_last_modified": pd.Timestamp(row.SourceLastModified).isoformat(),
            "policy_eligible_at": pd.Timestamp(row.ScheduledCleanupDate).isoformat(),
            "deletion_enabled": False,
        }
        item["candidate_id"] = candidate_identifier(item)
        item["data_explorer_url"] = deep_link(
            base_url,
            str(row.CleanupPhase),
            "file",
            str(row.BucketKey),
            str(row.BucketKey),
            str(item["candidate_id"]),
        )
        candidates.append(item)

    candidates.sort(key=lambda item: (str(item["policy_eligible_at"]), str(item["target"])))
    return candidates


def add_membership_proofs(candidates: list[dict], cleanup: pd.DataFrame, inventories: dict) -> None:
    """Fingerprint only exact raw keys with unambiguous inventory metadata."""
    if not candidates:
        return
    groups = cleanup.groupby(["CleanupPhase", "GroupingType", "GroupingKey"])["BucketKey"].agg(list)
    by_phase = {}
    for phase, inventory in inventories.items():
        keys = set(cleanup.loc[cleanup["CleanupPhase"] == phase, "BucketKey"])
        rows = inventory.loc[inventory["BucketKey"].isin(keys)]
        rows = rows.loc[~rows["BucketKey"].duplicated(keep=False)]
        rows = rows.assign(Size=pd.to_numeric(rows["Size"], errors="coerce"))
        rows = rows.dropna(subset=["RawBucketKey", "LastModified", "Size"])
        rows = rows.loc[(rows["BucketKey"] == rows["RawBucketKey"]) & (rows["Size"] >= 0) & (rows["Size"] % 1 == 0)]
        by_phase[phase] = {
            row.BucketKey: Member(row.BucketKey, int(row.Size), row.LastModified)
            for row in rows.itertuples(index=False)
        }
    for item in candidates:
        phase, target = item["phase"], item["target"]
        keys = groups.get((phase, "atomic", target), ()) if item["target_type"] == "atomic_dataset" else [target]
        available = by_phase[phase]
        item["membership_sha256"] = None
        if len(keys) == item["object_count"] == len(set(keys)) and all(key in available for key in keys):
            item["membership_sha256"] = membership_sha256(available[key] for key in keys)


def write_candidates_csv(path: Path, candidates: list[dict[str, object]]) -> None:
    fields = [
        "candidate_id",
        "phase",
        "target_type",
        "target",
        "representative_key",
        "object_count",
        "effective_last_modified",
        "policy_eligible_at",
        "deletion_enabled",
        "data_explorer_url",
        "membership_sha256",
    ]
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(candidates)


def cost_appendix(glacier_inventory: Path, output: Path, as_of: datetime, current_days: int) -> list[dict[str, object]]:
    summary = parse_inventory_summary(glacier_inventory)
    points = build_retention_points(
        summary,
        as_of.date(),
        range(1, 11),
        DEFAULT_COST_PER_GB_MONTH,
        DEFAULT_PER_OBJECT_OVERHEAD_BYTES,
    )
    rows = [
        {
            "retention_years": point.retention_years,
            "retention_days": point.retention_days,
            "retained_objects": point.retained_objects,
            "retained_bytes": point.retained_bytes,
            "retained_tib": point.retained_tib_binary,
            "estimated_monthly_cost_usd": point.monthly_cost_usd,
            "current_policy": abs(point.retention_days - current_days) <= 183,
        }
        for point in points
    ]
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]) if rows else ["retention_years"])
        writer.writeheader()
        writer.writerows(rows)
    return rows


def render_html(
    path: Path,
    run_id: str,
    generated_at: datetime,
    candidates: list[dict[str, object]],
    cost_rows: list[dict[str, object]],
) -> None:
    candidate_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item['phase']).upper())}</td>"
        f"<td><a href=\"{html.escape(str(item['data_explorer_url']))}\">{html.escape(str(item['target']))}</a></td>"
        f"<td>{int(item['object_count']):,}</td>"
        f"<td>{html.escape(str(item['policy_eligible_at'])[:10])}</td>"
        "</tr>"
        for item in candidates
    ) or '<tr><td colspan="4">No deletions are scheduled in this reporting window.</td></tr>'
    cost_table = "".join(
        "<tr>"
        f"<td>{row['retention_years']}</td><td>{int(row['retained_objects']):,}</td>"
        f"<td>{float(row['retained_tib']):,.2f}</td><td>${float(row['estimated_monthly_cost_usd']):,.2f}</td>"
        "</tr>"
        for row in cost_rows
    )
    path.write_text(
        f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Data retention report</title>
<style>body{{font:16px system-ui;max-width:1200px;margin:40px auto;padding:0 24px;color:#172028}}h1{{margin-bottom:4px}}table{{border-collapse:collapse;width:100%;margin:18px 0 32px}}th,td{{padding:9px;border-bottom:1px solid #d9e1e7;text-align:left}}th{{background:#eef4f7}}code{{font-size:.85em}}</style></head>
<body><h1>Data retention policy report</h1><p>Run <code>{html.escape(run_id)}</code> · {generated_at:%Y-%m-%d %H:%M UTC}</p>
<h2>Scheduled deletions ({len(candidates):,})</h2><table><thead><tr><th>Source</th><th>Dataset or file</th><th>Objects</th><th>Delete on</th></tr></thead><tbody>{candidate_rows}</tbody></table>
<h2>Appendix: Glacier retention and estimated storage cost</h2><p>Estimates use the inventory snapshot and configurable Deep Archive storage assumptions. They exclude retrieval, request, transfer, and early-deletion charges.</p>
<table><thead><tr><th>Retention years</th><th>Objects</th><th>Retained TiB</th><th>Estimated monthly cost</th></tr></thead><tbody>{cost_table}</tbody></table></body></html>""",
        encoding="utf-8",
    )


def _candidate_path_parts(candidate: dict[str, object]) -> list[str]:
    return [part for part in str(candidate.get("target") or "").strip("/").split("/") if part]


def compact_candidate_names(candidates: list[dict[str, object]]) -> list[str]:
    """Return the shortest unique trailing path for each candidate."""
    path_parts = [_candidate_path_parts(candidate) or ["unnamed item"] for candidate in candidates]
    names: list[str] = []
    for index, parts in enumerate(path_parts):
        depth = 1
        while depth < len(parts):
            suffix = tuple(parts[-depth:])
            if sum(tuple(other[-depth:]) == suffix for other in path_parts) == 1:
                break
            depth += 1
        name = "/".join(parts[-depth:])
        if sum(tuple(other) == tuple(parts) for other in path_parts) > 1:
            phase = str(candidates[index].get("phase") or "source").upper()
            name = f"{phase}: {name}"
        names.append(name)
    return names


def _display_date(value: object) -> str:
    timestamp = pd.Timestamp(value)
    return timestamp.strftime("%b %d, %Y").replace(" 0", " ")


def _candidate_source(candidate: dict[str, object]) -> str:
    return "Glacier" if str(candidate.get("phase")) == "glacier" else "Ceph/S3"


def _shorten_middle(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    side = max(1, (limit - 3) // 2)
    return f"{value[:side]}...{value[-side:]}"


def _pdf_footer(figure, page_number: int, page_count: int) -> None:
    figure.add_artist(
        Rectangle((0.055, 0.055), 0.89, 0.002, transform=figure.transFigure, color=PDF_RULE, linewidth=0)
    )
    figure.text(0.06, 0.028, "Data retention policy report", fontsize=8, color=PDF_MUTED)
    figure.text(
        0.94,
        0.028,
        f"Page {page_number} of {page_count}",
        fontsize=8,
        color=PDF_MUTED,
        ha="right",
    )


def _pdf_table_capacity(top: float) -> int:
    return int((top - PDF_TABLE_BOTTOM) / PDF_ROW_HEIGHT) - 1  # Reserve the header row.


def _pdf_candidate_table(figure, top, candidates, names) -> None:
    # Fit paths to the printed column, including names with many wide characters.
    font = FontProperties(size=PDF_LIST_FONT_SIZE)
    measure = TextToPath()
    width_points = PDF_PAGE_SIZE[0] * 72 * PDF_TABLE_WIDTH * PDF_COLUMNS[2]
    name_width = width_points * (1 - 2 * PDF_CELL_PADDING)

    rows = []
    for item, name in zip(candidates, names):
        name = name.replace("\r", r"\r").replace("\n", r"\n").replace("\t", r"\t")
        limit = 74
        shortened = _shorten_middle(name, limit)
        while measure.get_text_width_height_descent(shortened, font, ismath=False)[0] > name_width:
            limit -= 2
            shortened = _shorten_middle(name, limit)
        rows.append([
            _display_date(item["policy_eligible_at"]),
            _candidate_source(item),
            shortened,
            f"{int(item['object_count']):,}",
        ])

    height = (len(rows) + 1) * PDF_ROW_HEIGHT
    axis = figure.add_axes([PDF_TABLE_LEFT, top - height, PDF_TABLE_WIDTH, height])
    axis.axis("off")
    table = axis.table(
        cellText=rows,
        colLabels=["Cleanup from (UTC)", "Storage", "Dataset or file", "Objects"],
        colWidths=PDF_COLUMNS,
        cellLoc="left",
        colLoc="left",
        bbox=[0, 0, 1, 1],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(PDF_LIST_FONT_SIZE)
    for (row_index, column_index), cell in table.get_celld().items():
        cell.set_edgecolor(PDF_RULE)
        cell.set_linewidth(0.5)
        cell.PAD = PDF_CELL_PADDING
        cell_text = cell.get_text()
        cell_text.set_parse_math(False)
        if row_index == 0:
            cell.set_facecolor(PDF_NAVY)
            cell_text.set_color("white")
            cell_text.set_weight("bold")
        else:
            cell.set_facecolor("white" if row_index % 2 else PDF_PALE)
            cell_text.set_color(PDF_INK)
        if column_index == 3:
            cell_text.set_ha("right")


def render_pdf(
    path: Path,
    generated_at: datetime,
    candidates: list[dict[str, object]],
    cost_rows: list[dict[str, object]],
    *,
    s3_expire_days: int,
    cold_storage_expire_days: int,
    notification_days: int,
    notice_window: tuple[pd.Timestamp, pd.Timestamp] | None,
) -> None:
    displayed_candidates = candidates[:MAX_PDF_CANDIDATES]
    first_page_capacity = _pdf_table_capacity(PDF_FIRST_TABLE_TOP)
    continuation_capacity = _pdf_table_capacity(PDF_TABLE_TOP)
    offsets = [0, *range(first_page_capacity, len(displayed_candidates), continuation_capacity)]
    page_count = len(offsets) + bool(cost_rows)
    phase_counts = Counter(str(item.get("phase")) for item in candidates)
    dataset_count = sum(item.get("target_type") == "atomic_dataset" for item in candidates)
    file_count = len(candidates) - dataset_count
    object_count = sum(int(item.get("object_count") or 0) for item in candidates)
    compact_names = compact_candidate_names(displayed_candidates)

    if notice_window is None:
        window_label = f"This report covers the next {notification_days:,} days."
    else:
        start, end = notice_window
        last_date = end - pd.Timedelta(days=1)
        window_label = f"This report covers {_display_date(start)} through {_display_date(last_date)} (UTC)."

    with PdfPages(path) as pdf:
        for page_index, offset in enumerate(offsets, start=1):
            figure = plt.figure(figsize=PDF_PAGE_SIZE, facecolor="white")
            first_page = page_index == 1
            table_top = PDF_FIRST_TABLE_TOP if first_page else PDF_TABLE_TOP
            stop = min(offset + _pdf_table_capacity(table_top), len(displayed_candidates))
            listing_y = table_top + 0.038

            if first_page:
                figure.add_artist(
                    Rectangle((0, 0.875), 1, 0.125, transform=figure.transFigure, color=PDF_NAVY, linewidth=0)
                )
                figure.text(0.06, 0.924, "Data retention policy report", fontsize=24, weight="bold", color="white")
                figure.text(
                    0.94, 0.924, generated_at.astimezone(timezone.utc).strftime("Generated %Y-%m-%d  %H:%M UTC"),
                    fontsize=9, color="#D8E8EF", ha="right",
                )
                figure.text(
                    0.06, 0.828,
                    f"{len(candidates):,} affected items  |  {dataset_count:,} datasets  |  "
                    f"{file_count:,} standalone files  |  {object_count:,} underlying objects",
                    fontsize=12, weight="bold", color=PDF_INK,
                )
                figure.text(
                    0.06, 0.800,
                    f"{phase_counts['s3']:,} online S3 items  |  {phase_counts['glacier']:,} Glacier-only items",
                    fontsize=9.5, color=PDF_MUTED,
                )
                figure.text(0.06, 0.753, "RETENTION POLICY", fontsize=9, weight="bold", color=PDF_TEAL)
                figure.text(
                    0.94, 0.753, "Policy documentation", fontsize=9, color=PDF_TEAL, ha="right", url=POLICY_URL,
                )
                figure.text(
                    0.06, 0.725,
                    f"Online S3 (Ceph) can be cleaned up after {s3_expire_days:,} days without activity and with a confirmed Glacier backup.",
                    fontsize=10, color=PDF_INK,
                )
                figure.text(
                    0.06, 0.698,
                    f"Glacier-only copies become eligible {cold_storage_expire_days:,} days after the archive copy's last update.",
                    fontsize=10, color=PDF_INK,
                )
                figure.text(
                    0.06, 0.671,
                    "Grouped datasets use their latest activity. In Data Explorer, Keep data longer renews online retention from today.",
                    fontsize=10, color=PDF_INK,
                )
                figure.text(
                    0.06, 0.644, "Cleanup also requires prior notice and checks against current storage.",
                    fontsize=10, color=PDF_INK,
                )
                figure.text(0.06, 0.607, window_label, fontsize=9.5, color=PDF_MUTED)

            if stop > offset:
                figure.text(
                    0.06, listing_y, f"Cleanup candidates {offset + 1:,}-{stop:,} of {len(candidates):,}",
                    fontsize=13, weight="bold", color=PDF_INK,
                )
                if first_page:
                    figure.text(
                        0.94, listing_y, "Exact times and full paths are in the CSV and JSON.",
                        fontsize=9, color=PDF_MUTED, ha="right",
                    )
                _pdf_candidate_table(figure, table_top, displayed_candidates[offset:stop], compact_names[offset:stop])
            else:
                figure.text(0.06, listing_y, "No cleanup candidates in this window", fontsize=13, weight="bold", color=PDF_INK)

            if len(candidates) > len(displayed_candidates) and stop == len(displayed_candidates):
                table_bottom = table_top - (stop - offset + 1) * PDF_ROW_HEIGHT
                figure.text(
                    0.06, table_bottom - 0.023,
                    f"Showing the first {stop:,} candidates. The CSV and JSON contain all {len(candidates):,}.",
                    fontsize=8.5, color=PDF_MUTED,
                )
            _pdf_footer(figure, page_index, page_count)
            pdf.savefig(figure)
            plt.close(figure)

        if cost_rows:
            appendix_page = page_count
            figure = plt.figure(figsize=PDF_PAGE_SIZE, facecolor="white")
            figure.text(0.06, 0.925, "COST APPENDIX", fontsize=9, weight="bold", color=PDF_TEAL)
            figure.text(0.06, 0.875, "Glacier retention and estimated storage cost", fontsize=19, weight="bold", color=PDF_INK)
            figure.text(0.06, 0.835, "Storage-only estimates based on the inventory snapshot and Deep Archive storage assumptions.", fontsize=9.5, color=PDF_MUTED)

            cost_axis = figure.add_axes([0.09, 0.46, 0.83, 0.30])
            years = [int(row["retention_years"]) for row in cost_rows]
            costs = [float(row["estimated_monthly_cost_usd"]) for row in cost_rows]
            cost_axis.plot(years, costs, marker="o", linewidth=2.4, color=PDF_TEAL)
            cost_axis.fill_between(years, costs, min(costs), color=PDF_TEAL, alpha=0.08)
            cost_axis.set_xlabel("Retention window (years)", color=PDF_MUTED, labelpad=8)
            cost_axis.set_ylabel("Estimated monthly cost (USD)", color=PDF_MUTED, labelpad=8)
            cost_axis.set_xticks(years)
            cost_axis.grid(axis="y", color=PDF_RULE, linewidth=0.8)
            cost_axis.spines[["top", "right"]].set_visible(False)
            cost_axis.spines[["left", "bottom"]].set_color(PDF_RULE)
            cost_axis.tick_params(colors=PDF_MUTED)
            current_rows = [row for row in cost_rows if row.get("current_policy")]
            if current_rows:
                current = current_rows[-1]
                current_year = int(current["retention_years"])
                current_cost = float(current["estimated_monthly_cost_usd"])
                cost_axis.scatter([current_year], [current_cost], s=90, color=PDF_ORANGE, zorder=4)
                cost_axis.annotate(
                    "Current policy",
                    (current_year, current_cost),
                    xytext=(-8, 13),
                    textcoords="offset points",
                    ha="right",
                    fontsize=8.5,
                    color=PDF_ORANGE,
                    weight="bold",
                )

            selected_years = {1, 3, 5, 7, 10}
            selected_rows = [row for row in cost_rows if int(row["retention_years"]) in selected_years or row.get("current_policy")]
            selected_rows.sort(key=lambda row: int(row["retention_years"]))
            table_axis = figure.add_axes([0.09, 0.14, 0.83, 0.23])
            table_axis.axis("off")
            table = table_axis.table(
                cellText=[
                    [
                        f"{int(row['retention_years'])}",
                        f"{int(row['retained_objects']):,}",
                        f"{float(row['retained_tib']):,.2f}",
                        f"${float(row['estimated_monthly_cost_usd']):,.2f}",
                        "Current" if row.get("current_policy") else "",
                    ]
                    for row in selected_rows
                ],
                colLabels=["Years", "Retained objects", "Retained TiB", "Monthly cost", "Policy"],
                colWidths=[0.10, 0.25, 0.20, 0.22, 0.15],
                cellLoc="right",
                colLoc="right",
                bbox=[0, 0, 1, 1],
            )
            table.auto_set_font_size(False)
            table.set_fontsize(8.5)
            for (row_index, column_index), cell in table.get_celld().items():
                cell.set_edgecolor(PDF_RULE)
                cell.set_linewidth(0.7)
                if row_index == 0:
                    cell.set_facecolor(PDF_NAVY)
                    cell.get_text().set_color("white")
                    cell.get_text().set_weight("bold")
                else:
                    source_row = selected_rows[row_index - 1]
                    cell.set_facecolor("#FFF2E3" if source_row.get("current_policy") else ("white" if row_index % 2 else PDF_PALE))
                    cell.get_text().set_color(PDF_INK)
            figure.text(
                0.09,
                0.095,
                "Storage-only estimate; retrieval, requests, transfer, and early-deletion charges are excluded.",
                fontsize=8.5,
                color=PDF_MUTED,
            )
            _pdf_footer(figure, appendix_page, page_count)
            pdf.savefig(figure)
            plt.close(figure)


def _slack_text(value: object) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _slack_link(url: str, label: str) -> str:
    safe_label = _slack_text(label).replace("|", "¦")
    return f"<{_slack_text(url)}|{safe_label}>"


def render_slack_summary(
    path: Path,
    generated_at: datetime,
    candidates: list[dict[str, object]],
    report_url: str,
    data_explorer_url: str,
    *,
    candidates_url: str | None = None,
) -> None:
    dataset_count = sum(item.get("target_type") == "atomic_dataset" for item in candidates)
    file_count = len(candidates) - dataset_count
    report_link = _slack_link(report_url, "Download the report (PDF)")
    csv_link = _slack_link(candidates_url, "Download the complete file and dataset list (CSV)") if candidates_url else None
    if not candidates:
        lines = [
            "*Research data storage update*",
            "",
            "No datasets or files are due for cleanup in this reporting window.",
            "",
            report_link,
        ]
        if csv_link:
            lines.append(csv_link)
    else:
        online = any(item.get("phase") != "glacier" for item in candidates)
        archive_only = any(item.get("phase") == "glacier" for item in candidates)
        report_date = _display_date(pd.to_datetime(generated_at, utc=True))
        first_cleanup_date = _display_date(pd.to_datetime(candidates[0]["policy_eligible_at"], utc=True))
        dataset_label = "dataset" if dataset_count == 1 else "datasets"
        file_label = "file" if file_count == 1 else "files"
        lines = [
            "*Lab data storage notice · please check your datasets*",
            "",
            "We’re sharing this notice to give anyone who owns or uses the listed datasets or files "
            "time to review them before cleanup begins. The lab keeps research data online for a "
            "limited time to make room for new work. If you still need something, check its date below "
            "and follow the steps to keep it available.",
            "",
            report_link,
        ]
        if csv_link:
            lines.append(csv_link)
        lines.extend([
            "",
            "*When could my data be removed?*",
            f"The first items listed could be removed on or after *{first_cleanup_date} (UTC)*. "
            "Each date heading shows when cleanup could begin for the items beneath it.",
        ])
        if online:
            lines.extend([
                "",
                "*What happens to files removed from S3?*",
                "S3 is where you normally open and download lab files. Before removing a file from S3, "
                "the lab confirms its backup in Glacier, our long-term backup storage. "
                "The Glacier copy stays available. Reply in this Slack thread if you need it restored.",
            ])
            if any(item.get("phase") != "glacier" and item.get("target_type") == "atomic_dataset" for item in candidates):
                explorer = _slack_link(data_explorer_url, "Data Explorer")
                lines.extend([
                    "",
                    "*Still working with a listed dataset?* Before its date, find the dataset by name in "
                    f"{explorer}. Open *Dataset management* and choose *Keep data longer* under *Protect this data*. "
                    "This moves the cleanup date forward without changing your files.",
                    "If you need to keep a standalone file online or can't find the button, "
                    "reply in this Slack thread with the name before its date.",
                ])
            else:
                lines.extend([
                    "",
                    "*Still need a file online?* Reply in this Slack thread with its name before the date shown.",
                ])
        if archive_only:
            lines.extend([
                "",
                "Items marked *Archive only* are already stored only in Glacier. Their dates apply "
                "to the Glacier copy itself. Reply in this Slack thread before that date if you still need it.",
            ])
        lines.extend([
            "",
            f"*When cleanup could begin (UTC)* · {dataset_count:,} {dataset_label} and "
            f"{file_count:,} standalone {file_label} as of {report_date}",
        ])
        compact_names = compact_candidate_names(candidates)
        included = 0
        current_date = ""
        more_destination = "the complete list above" if csv_link else "the report"
        for item, compact_name in zip(candidates, compact_names):
            deletion_date = _display_date(pd.to_datetime(item["policy_eligible_at"], utc=True))
            safe_name = _slack_text(" ".join(compact_name.splitlines())).replace("`", "'")
            details = []
            if item.get("target_type") == "atomic_dataset":
                count = int(item["object_count"])
                details.append(f"{count:,} {'file' if count == 1 else 'files'}")
            if item.get("phase") == "glacier":
                details.append("Archive only")
            detail = f" ({', '.join(details)})" if details else ""
            candidate_line = f"• `{safe_name}`{detail}"
            new_lines = (["", f"*On or after {deletion_date}*"] if deletion_date != current_date else []) + [candidate_line]
            remaining = len(candidates) - included - 1
            suffix = ["", f"See {more_destination} for {remaining:,} more."] if remaining else []
            if len("\n".join(lines + new_lines + suffix)) > MAX_SLACK_TEXT_CHARS:
                break
            lines.extend(new_lines)
            current_date = deletion_date
            included += 1
        if included < len(candidates):
            lines.extend(["", f"See {more_destination} for {len(candidates) - included:,} more."])
    rendered = "\n".join(lines)
    if len(rendered) > MAX_SLACK_TEXT_CHARS:
        raise ValueError("Slack-ready report summary exceeds its safe text limit.")
    path.write_text(rendered + "\n", encoding="utf-8")


def main(args: argparse.Namespace) -> None:
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    config = load_config_file(args.config)
    backup_manifest = json.loads(Path(args.backup_manifest).read_text(encoding="utf-8"))
    if backup_manifest.get("schema_version") != 1 or backup_manifest.get("status") != "complete":
        raise ValueError("Backup-state manifest is incomplete or unsupported.")
    if not args.report_uri.startswith("s3://") or not args.report_uri.endswith("/"):
        raise ValueError("Report URI must be an s3:// prefix ending in '/'.")
    if not Path(args.activity_log).is_file():
        raise FileNotFoundError(f"Activity log does not exist: {args.activity_log}")
    generated_at = (
        datetime.fromisoformat(args.as_of.replace("Z", "+00:00"))
        if args.as_of
        else datetime.now(timezone.utc)
    )
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=timezone.utc)

    raw_local, raw_glacier, _bad_keys = load_inventories(
        args.local_inventory, args.glacier_inventory, preserve_raw_keys=True,
    )
    local = apply_last_modified_updates(raw_local, config)
    glacier = apply_last_modified_updates(
        raw_glacier,
        config,
        authoritative_markers=local,
    )
    deletion = config.get("deletion") or {}
    s3_expire_days = int(deletion["s3_expire_days"])
    cold_storage_expire_days = int(deletion["cold_storage_expire_days"])
    notification_days = int(deletion["notification_days"])
    months = deletion.get("notification_months")
    notice_window = monthly_notice_window(generated_at, int(months)) if months is not None else None
    cleanup = build_cleanup_window_entries(
        local,
        glacier,
        s3_expire_days=s3_expire_days,
        cold_storage_expire_days=cold_storage_expire_days,
        notification_days=notification_days,
        atomic_directories=(config.get("backup") or {}).get("atomic_directories") or [],
        now_utc=generated_at,
        notice_window=notice_window,
    )
    candidates = build_candidates(cleanup, args.data_explorer_url)
    add_membership_proofs(candidates, cleanup, {"s3": raw_local, "glacier": raw_glacier})
    del raw_local, raw_glacier, local, glacier, cleanup
    # Project storage costs from the full archive inventory, including recovery generations.
    cost_rows = cost_appendix(
        Path(args.glacier_inventory),
        output / "glacier-retention-cost.csv",
        generated_at,
        cold_storage_expire_days,
    )
    write_candidates_csv(output / "cleanup-candidates.csv", candidates)
    report = {
        "schema_version": 1,
        "run_id": args.run_id,
        "generated_at_utc": generated_at.isoformat(),
        "status": "complete",
        "deletion_enabled": False,
        "backup_state": backup_manifest,
        "candidate_count": len(candidates),
        "candidates": candidates,
    }
    (output / "cleanup-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    render_html(output / "cleanup-report.html", args.run_id, generated_at, candidates, cost_rows)
    render_pdf(
        output / "cleanup-report.pdf", generated_at, candidates, cost_rows,
        s3_expire_days=s3_expire_days,
        cold_storage_expire_days=cold_storage_expire_days,
        notification_days=notification_days,
        notice_window=notice_window,
    )

    report_url = args.report_url or f"{args.report_uri.rstrip('/')}/cleanup-report.pdf"
    render_slack_summary(
        output / "cleanup-report-slack.txt",
        generated_at,
        candidates,
        report_url,
        args.data_explorer_url,
        candidates_url=args.candidates_url,
    )
    completion = {
        "schema_version": 1,
        "run_id": args.run_id,
        "status": "complete",
        "completed_at_utc": _iso(generated_at),
        "report_uri": args.report_uri,
        "artifacts": {
            name: f"{args.report_uri.rstrip('/')}/{name}"
            for name in (
                "cleanup-report.html",
                "cleanup-report.pdf",
                "cleanup-report-slack.txt",
                "cleanup-report.json",
                "cleanup-candidates.csv",
                "glacier-retention-cost.csv",
            )
        },
    }
    (output / "completion-manifest.json").write_text(
        json.dumps(completion, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


if __name__ == "__main__":
    main(parse_args())
