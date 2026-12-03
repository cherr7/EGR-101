"""Expand prep sheet rows into stacks.

A blank Test repeats the one above. Project is the LabWare # (unique per job); the Oracle project is kept as detail, since one Oracle
project spans several LabWare #s.
One stack per sample number, or per sample and group for "3 Warp, 3 Fill"; the Conditioning column gives pieces per stack.
"""
from __future__ import annotations

import re


def text_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def conditioning_count(value) -> tuple[int | None, list[dict]]:
    """Only interpret unambiguous piece counts, retaining named subgroups."""
    source = text_value(value)
    if re.fullmatch(r"\d+(?:\.0+)?", source):
        count = int(float(source))
        return (count if 1 <= count <= 500 else None), []
    # Real prep templates also write a quantity followed by panel dimensions,
    # e.g. '6 15x15'. Dimensions describe each piece; they are not multipliers.
    panel = re.fullmatch(r'(\d+)\s+\d+(?:\.\d+)?\s*[x×]\s*\d+(?:\.\d+)?(?:\s*(?:in|inch|inches|cm|mm|["″]))?', source, re.I)
    if panel:
        count = int(panel.group(1))
        return (count if 1 <= count <= 500 else None), []
    # Physical subdivisions, each registered as its own stack: '3 Warp, 3 Fill', '3 Contact, 3 Spaced'.
    # Any word works in a list of two or more; alone, only the known ones (so '24 hours' is not a group).
    pieces = re.split(r"\s*(?:,|\+|;|\band\b)\s*", source, flags=re.I)
    groups = []
    for piece in pieces:
        word = r"[A-Za-z][A-Za-z /-]*?" if len(pieces) > 1 else "Warp|Fill|Contact|Spaced|Length|Width"
        match = re.fullmatch(rf"(\d+)\s*({word})\s*", piece, re.I)
        if not match or not int(match.group(1)):
            return None, []
        groups.append({"count": int(match.group(1)), "label": match.group(2).strip()})
    total = sum(item["count"] for item in groups)
    return (total if 1 <= total <= 500 else None), groups


NUMBER_RANGE = re.compile(r"^(\d+)\s*[-–]\s*(\d+)$")
LETTER_RANGE = re.compile(r"^([A-Za-z])\s*[-–]\s*([A-Za-z])$")


def split_samples(value: str, sheet_count=None) -> list[str]:
    """Sample numbers in a cell. "1-24" means 1, 2, … 24 and "A-X" means A, B, … X. A bare number equal to
    the sheet's "# of samples" (e.g. 24 on a 24-sample row) is that many samples, lettered A to X."""
    items = [item.strip() for item in re.split(r"[,;\n]", value or "") if item.strip()]
    if isinstance(sheet_count, int) and sheet_count > 1 and items == [str(sheet_count)]:
        return lettered(sheet_count)
    samples = []
    for item in items:
        letters = LETTER_RANGE.match(item)
        if letters and letters[1].upper() <= letters[2].upper():
            samples.extend(chr(c) for c in range(ord(letters[1].upper()), ord(letters[2].upper()) + 1))
            continue
        match = NUMBER_RANGE.match(item)
        first, last = (int(match[1]), int(match[2])) if match else (0, -1)
        if match and first <= last and last - first < 500:
            samples.extend(str(n) for n in range(first, last + 1))
        else:
            samples.append(item)
    return samples


def sample_letter(n: int) -> str:
    """1 → A, 26 → Z, 27 → AA, like spreadsheet columns."""
    letters = ""
    while n:
        n, rest = divmod(n - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def lettered(count: int) -> list[str]:
    return [sample_letter(n) for n in range(1, count + 1)]


def numbered_samples(count: int) -> str:
    """Samples the sheet only counts are lettered A, B, C … so they never read like specimen numbers."""
    return ", ".join(lettered(count))


def header_project(header: dict) -> str:
    """The stack's project number, printed at the top of every label: the LabWare #, never the Oracle project."""
    return (header.get("labware_number") or "").strip()


def resolve(headers: dict, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (stacks to register, problems). Each problem names the sheet row and column to fix."""
    stacks, problems = [], []
    previous_test: dict[str, str] = {}
    for index, row in enumerate(rows):
        sheet = row.get("sheet") or "Preparation"
        header = headers.get(sheet) or {}
        test = (row.get("test") or "").strip() or previous_test.get(sheet, "")
        if (row.get("test") or "").strip():
            previous_test[sheet] = test
        project = header_project(header)
        treatment = (row.get("conditions") or "").strip()
        count, groups = conditioning_count(row.get("conditioning"))
        samples = split_samples(row.get("sample", ""), (row.get("metadata") or {}).get("sample_count"))

        def problem(column, message):
            problems.append({"row": index, "sheet": sheet, "column": column, "message": message})
        if not project:
            problem("labware_number", "Enter the LabWare # for this sheet.")
        if not test:
            problem("test", "Enter the test.")
        if not treatment:
            problem("conditions", "Enter the conditions (treatment).")
        if count is None:
            problem("conditioning", "Enter the pieces per sample, e.g. 6 or 5 Warp, 5 Fill.")
        if not samples:
            problem("sample", "Enter the sample number.")
        # The sheet's "# of samples" is shown next to the cell as a hint only: staff may register fewer or
        # more samples than it lists (spares, shared samples, a partial delivery).
        if len(set(samples)) != len(samples):
            problem("sample", "A sample number is repeated in this row.")
        if problems and problems[-1]["row"] == index:
            continue
        for sample in samples:
            for group in groups or [{"count": count, "label": ""}]:   # '3 Warp, 3 Fill': a Warp and a Fill stack
                stacks.append({
                    "project_number": project, "material_ref": sample, "test_code": test,
                    "preconditioning_code": treatment, "specimen_count": group["count"],
                    "metadata": {"piece_group": group["label"], **{key: value for key, value in row.get("metadata", {}).items() if key != "warnings"},
                                 "sheet": sheet, "sheet_row": index, "labware_number": header.get("labware_number", ""),
                                 "oracle_project_number": header.get("project_number", ""),
                                 "standard": header.get("standard", ""), "project_regime": header.get("regime", ""),
                                 "sample_type": row.get("sample_type", ""), "raw_tested_count": row.get("tested_count", ""),
                                 "raw_conditioning_count": row.get("conditioning", ""), "piece_groups": groups}})
    return stacks, problems
