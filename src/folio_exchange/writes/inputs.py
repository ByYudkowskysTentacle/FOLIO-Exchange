"""A job's values file: CSV, UTF-8 with or without a byte-order mark, with a header row.

A blank or repeated key, a missing column, or more rows than ``limits.max_records`` stops the preview before FOLIO is
asked anything. The file's SHA-256 goes in the plan, so apply can tell if it changed.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass

from .job import Job, JobError


@dataclass
class Row:
    line: int                   # the line in the file (the header is line 1)
    key: str
    cells: dict[str, str]


@dataclass
class Values:
    rows: list[Row]
    digest: str                 # SHA-256 of the file's bytes
    columns: list[str]


def digest_of(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def norm_key(job: Job, key: str) -> str:
    """The form keys are compared in: IDs ignore case; HRIDs and barcodes are exact."""
    return key.lower() if job.match_key == "id" else key


def read_values(job: Job) -> Values:
    path = job.input_file
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise JobError(f"The values file {path} isn't there (input.file in write-jobs/{job.path.name}).") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise JobError(f"{path.name} isn't UTF-8 (a byte at position {exc.start} doesn't read). Save it as "
                       "CSV UTF-8 and preview again.") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise JobError(f"{path.name} is empty: it needs a header row naming its columns.") from None
    header = [h.strip() for h in header]
    seen: set[str] = set()
    for h in header:
        if h and h in seen:
            raise JobError(f"{path.name} has two columns named {h!r}.")
        seen.add(h)
    missing = [c for c in job.columns() if c not in header]
    if missing:
        raise JobError(f"{path.name} has no column {', '.join(repr(c) for c in missing)} "
                       f"(its columns: {', '.join(h for h in header if h) or 'none'}).")
    limit = job.limits["max_records"]
    rows: list[Row] = []
    keys: dict[str, int] = {}
    while True:
        line_no = reader.line_num + 1                   # where this row starts: a quoted cell may run over lines
        try:
            cells = next(reader)
        except StopIteration:
            break
        if not any(c.strip() for c in cells):
            continue                                    # a blank line, often the last
        if len(cells) > len(header):
            raise JobError(f"{path.name}, line {line_no}: more cells than columns. Check for an unquoted comma.")
        record = {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(header) if h}
        key = record[job.match_column]
        if not key:
            raise JobError(f"{path.name}, line {line_no}: the {job.match_column} column is blank. Every row "
                           "needs a key.")
        k = norm_key(job, key)
        if k in keys:
            raise JobError(f"{path.name}, line {line_no}: {job.match_column} {key!r} is on line {keys[k]} too. "
                           "Each record may be listed once.")
        keys[k] = line_no
        rows.append(Row(line_no, key, record))
        if len(rows) > limit:
            raise JobError(f"{path.name} has more than {limit:,} rows, the job's limits.max_records. Raise the "
                           "limit in the job file if that many is right.")
    if not rows:
        raise JobError(f"{path.name} has a header but no rows.")
    return Values(rows=rows, digest=hashlib.sha256(raw).hexdigest(), columns=[h for h in header if h])
