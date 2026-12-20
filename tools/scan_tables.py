#!/usr/bin/env python3
"""Report which tables hold player-visible text, and which of them the default
table-name regex in patch_db.py would miss.

Why this exists
---------------
patch_db.py picks the tables to convert from their *names*
(DEFAULT_TABLE_PATTERN).  That is fast and safe, but it silently misses a text
table that shows up under a new name: in the 2026-12 GL build every MomoTalk
message body lives in AcademyMessangerDBSchema (16575 rows, 26086 runs, 53195
convertible characters), which the regex never matched.  The result was a game
that was Simplified everywhere except the MomoTalk list.

This tool looks at the *content* instead: a table counts as text when it holds
at least --min-runs runs (default 3) of --min-len (default 3) consecutive CJK
characters.  A single byte can look like the start of a CJK sequence by
accident, but a run of three or more is essentially always real text, so binary
blobs and numeric tables never qualify.

Usage
-----
    python tools/scan_tables.py --in ExcelDB.db
    python tools/scan_tables.py --in ExcelDB.db --json report.json
    python tools/scan_tables.py --in ExcelDB.db --min-runs 5 --quiet
    python tools/scan_tables.py --in ExcelDB.db --strict     # exit 1 on a miss

Output is ASCII only, like the other tools here: it is often run from a cmd.exe
or PowerShell window whose code page would mangle CJK table text.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Allow running straight from a checkout that bundles the wheels in ../libs.
_BUNDLED = os.path.join(os.path.dirname(HERE), "libs")
if os.path.isdir(_BUNDLED):
    sys.path.insert(0, _BUNDLED)

import sqlcipher3 as sqlite3  # noqa: E402  (SQLCipher build of sqlite3)

import patch_db as PD  # noqa: E402
from t2s import Converter  # noqa: E402


class ContentProbe:
    """Count what a blob walk sees, without ever changing the text.

    patch_db.convert_blob hands every maximal run of 3-byte CJK characters to
    conv.convert(); returning the text unchanged turns it into a pure reader
    that still exercises the exact same byte-walking logic.
    """

    def __init__(self, mode: str):
        self._conv = Converter(mode)
        self.runs = 0
        self.long_runs = 0
        self.chars = 0
        self.changed = 0
        self.min_len = 3

    def convert(self, text: str) -> str:
        if len(text) >= self.min_len:
            self.long_runs += 1
        self.runs += 1
        self.chars += len(text)
        new = self._conv.convert(text)
        if new != text:
            self.changed += sum(1 for a, b in zip(text, new) if a != b)
        return text


def main() -> int:
    ap = argparse.ArgumentParser(
        description="List the tables that contain text, and flag the ones the "
                    "default table-name regex would miss.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="src", required=True, help="ExcelDB.db (original or converted)")
    ap.add_argument("--key", default=PD.DEFAULT_KEY, help="32-byte SQLCipher key as hex")
    ap.add_argument("--mode", default="tw2sp", choices=["tw2sp", "t2s"],
                    help="which dictionary chain decides 'convertible'")
    ap.add_argument("--min-len", type=int, default=3,
                    help="a run must be at least this many CJK characters (default 3)")
    ap.add_argument("--min-runs", type=int, default=3,
                    help="a table must hold at least this many such runs (default 3)")
    ap.add_argument("--json", dest="json_out", default=None, help="write the full report here")
    ap.add_argument("--quiet", action="store_true", help="only print the misses and the summary")
    ap.add_argument("--strict", action="store_true", help="exit 1 if a text table is missed")
    args = ap.parse_args()

    if not os.path.isfile(args.src):
        print("input not found: %s" % args.src)
        return 1

    con = sqlite3.connect(args.src)
    cur = con.cursor()
    cur.execute('PRAGMA key = "x\'' + args.key + '\'"')
    try:
        cur.execute("SELECT count(*) FROM sqlite_master")
    except Exception as exc:
        print("could not open database (wrong key?): %s" % exc)
        return 1

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")
    tables = [r[0] for r in cur.fetchall()]
    pat = re.compile(PD.DEFAULT_TABLE_PATTERN, re.I)

    print("scanning %d tables in %s ..." % (len(tables), os.path.basename(args.src)))
    print()
    if not args.quiet:
        print("%-44s %8s %10s %10s %8s  %s"
              % ("table", "rows", "cjk-chars", "changed", "runs", "regex"))
        print("-" * 96)

    report = []
    for table in tables:
        probe = ContentProbe(args.mode)
        probe.min_len = args.min_len
        rows = blob_bytes = 0
        try:
            for (blob,) in cur.execute('SELECT Bytes FROM "%s"' % table):
                if not blob or not isinstance(blob, (bytes, bytearray)):
                    continue
                rows += 1
                blob_bytes += len(blob)
                if len(blob) >= 16:
                    PD.convert_blob(bytes(blob), probe)
        except Exception as exc:
            print("%-44s  skipped: %s" % (table, exc))
            continue

        matched = bool(pat.search(table))
        is_text = probe.long_runs >= args.min_runs
        entry = {
            "table": table,
            "rows": rows,
            "bytes": blob_bytes,
            "cjk_chars": probe.chars,
            "changed": probe.changed,
            "runs": probe.runs,
            "long_runs": probe.long_runs,
            "cjk_ratio": round((probe.chars * 3.0 / blob_bytes) if blob_bytes else 0.0, 4),
            "text": is_text,
            "regex": matched,
            "missed": is_text and not matched,
        }
        report.append(entry)
        if args.quiet and not entry["missed"]:
            continue
        if is_text or entry["changed"]:
            print("%-44s %8d %10d %10d %8d  %s"
                  % (table, rows, probe.chars, probe.changed, probe.long_runs,
                     "ok" if matched else "MISS"))
    con.close()

    text_tables = [r for r in report if r["text"]]
    missed = [r for r in report if r["missed"]]
    leftover = [r for r in report if not r["text"] and r["changed"] > 0]

    print()
    print("tables=%d  text-tables=%d  matched-by-name=%d  missed=%d"
          % (len(report), len(text_tables),
             sum(1 for r in text_tables if r["regex"]), len(missed)))
    if missed:
        print()
        print("MISSED by DEFAULT_TABLE_PATTERN (add these to the regex):")
        for r in sorted(missed, key=lambda x: -x["changed"]):
            print("  %-44s rows=%-7d changed=%-8d runs=%d"
                  % (r["table"], r["rows"], r["changed"], r["long_runs"]))
    if leftover:
        print()
        print("contains convertible characters but is not a text table "
              "(isolated 1-2 char runs, most likely coincidental binary bytes):")
        for r in sorted(leftover, key=lambda x: -x["changed"])[:10]:
            print("  %-44s changed=%d" % (r["table"], r["changed"]))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print()
        print("report written to %s" % args.json_out)

    if args.strict and missed:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # pragma: no cover
        sys.exit(1)
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(130)
