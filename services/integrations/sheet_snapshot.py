"""Bounded complete read planning for the three existing CRM tabs.

Pure helpers: no new source, no new storage and no credentials. Grid metadata
sets the coverage boundary instead of a fixed last row/column. Empty trailing
rows are verified by the returned ranges and don't create synthetic leads.
"""
import hashlib
import json

TABS = ("לידים", "תור עבודה", "לוח בקרה")
CHUNK_ROWS = 200
MAX_ROWS = 12000
MAX_COLS = 128
MAX_CELLS = 500000


def _column(n):
    value = ""
    while n:
        n, remainder = divmod(n - 1, 26)
        value = chr(65 + remainder) + value
    return value


def read_plan(metadata):
    tabs = {}
    for sheet in metadata.get("sheets", []):
        props = sheet.get("properties", {})
        name = props.get("title")
        if name not in TABS:
            continue
        grid = props.get("gridProperties", {})
        rows, cols = grid.get("rowCount"), grid.get("columnCount")
        if (name in tabs or type(rows) is not int or type(cols) is not int
                or not 1 <= rows <= MAX_ROWS or not 1 <= cols <= MAX_COLS
                or type(props.get("sheetId")) is not int):
            raise ValueError("invalid_source_grid")
        tabs[name] = {"rows": rows, "cols": cols, "sheet_id": props["sheetId"]}
    if set(tabs) != set(TABS):
        raise ValueError("required_source_tab_missing")
    if sum(t["rows"] * t["cols"] for t in tabs.values()) > MAX_CELLS:
        raise ValueError("source_grid_exceeds_budget")
    ranges = []
    for name in TABS:
        t = tabs[name]
        for start in range(1, t["rows"] + 1, CHUNK_ROWS):
            stop = min(start + CHUNK_ROWS - 1, t["rows"])
            ranges.append({"tab": name, "start": start, "stop": stop,
                           "cols": t["cols"],
                           "range": f"'{name}'!A{start}:{_column(t['cols'])}{stop}"})
    return tabs, ranges


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def assemble_snapshot(metadata, replies, before, after, *, version_kind="drive_version"):
    """Reject missing ranges, unexpected dimensions, and a changed version."""
    if (not before.get("version") or before != after
            or version_kind not in ("drive_version", "verified_content_hash")
            or (version_kind == "drive_version" and not before.get("modifiedTime"))):
        raise ValueError("source_version_unverified_or_changed")
    tabs, ranges = read_plan(metadata)
    if len(replies) != len(ranges):
        raise ValueError("incomplete_source_ranges")
    rows_by_tab = {name: [] for name in TABS}
    range_digests = {name: [] for name in TABS}
    for spec, reply in zip(ranges, replies):
        count = spec["stop"] - spec["start"] + 1
        if reply.get("range", "").replace("'", "") != spec["range"].replace("'", ""):
            raise ValueError("source_range_mismatch")
        values = reply.get("values", [])
        if (not isinstance(values, list) or len(values) > count
                or any(not isinstance(row, list) or len(row) > spec["cols"] for row in values)):
            raise ValueError("source_range_shape_invalid")
        rows_by_tab[spec["tab"]].extend(values + [[] for _ in range(count - len(values))])
        range_digests[spec["tab"]].append({"range": spec["range"], "sha256": _digest(values)})
    coverage = {}
    for name, rows in rows_by_tab.items():
        while rows and not any(str(v).strip() for v in rows[-1]):
            rows.pop()
        coverage[name] = {**tabs[name], "populated_last_row": len(rows),
                          "range_count": len(range_digests[name]),
                          "sha256": _digest(rows)}
    lead, work, dash = (rows_by_tab[name] for name in TABS)
    # The existing business interpreter and pilot gate keep their contracts.
    return {"valueRanges": [
        {"values": lead}, {"values": work}, {"values": dash[83:92]},
    ], "dashboard_metrics_rows": [row[:6] for row in dash[:20]],
        "verified_coverage": coverage,
        "source_version": before["version"], "source_updated_at": before.get("modifiedTime"),
        "source_version_kind": version_kind,
        "source_ranges": [r["range"] for r in ranges],
        "snapshot_sha256": _digest(coverage),
    }


def assemble_content_verified_snapshot(first_metadata, first_replies, second_metadata, second_replies):
    """Fallback when Drive metadata permission is unavailable, not when data is incomplete.

    Two complete reads and their grid metadata must match exactly. Content
    version is derived from both reads; never invent a Drive modified time.
    """
    if first_metadata != second_metadata or first_replies != second_replies:
        raise ValueError("source_content_changed_between_reads")
    content_version = "sha256:" + _digest({"metadata": first_metadata, "values": first_replies})
    # Reuse the complete chunk/range validation, with an explicit content mode
    # rather than masquerading as a provider version or modification timestamp.
    return assemble_snapshot(first_metadata, first_replies,
                             {"version": content_version}, {"version": content_version},
                             version_kind="verified_content_hash")
