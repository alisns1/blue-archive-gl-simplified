#!/usr/bin/env python3
"""Replace the Traditional-Chinese student names inside ExcelDB.db with the
official Simplified-Chinese (CN server) names.

Why a separate tool
-------------------
``patch_db.py`` only does *equal-length* byte swaps so every FlatBuffer offset
stays valid.  That is fine for dialogue, but not for names: the CN server uses
different translations, and plenty of them change length --

    黑舘羽留奈 -> 黑馆晴奈      (15 -> 12 bytes)
    秤敦子     -> 秤亚津子      ( 9 -> 12 bytes)
    Kei        -> 柯伊          ( 3 ->  6 bytes)

So this tool parses each row's FlatBuffer and repoints the three Traditional
name fields at new strings appended to the end of the blob (4-byte aligned).
Every pre-existing byte stays where it was -- including old strings and empty
vectors that happen to point into the string area -- so nothing else in the
blob (scalars, vectors, the table/vtable, every other string) is disturbed.

Name fields (LocalizeCharProfileDBSchema, all rows share one schema)
--------------------------------------------------------------------
    slot  9  full_tw     "陸八魔亞瑠"
    slot 23  surname_tw  "陸八魔"
    slot 25  given_tw    "亞瑠"

The Japanese-kanji surname (slot 15), kana, Korean/Thai/English names and the
rest of the profile (club, year, hobbies, weapon text, ...) are left as-is: this
tool is about the *student name*, not general vocabulary.

Where the CN names come from
----------------------------
A JSON map ``--names`` (default: ``tools/cn_student_names.json``) of
``characterId -> {"full","surname","given"}``.  Regenerate it from SchaleDB's CN
data with ``--fetch`` (needs network) or pass a map produced elsewhere.  Rows
whose id has no entry (NPC placeholders such as 19002-19006) are skipped.

Usage
-----
    python tools/patch_names.py --in ExcelDB.db --out ExcelDB.names.db
    python tools/patch_names.py --in ExcelDB.db --out ... --fetch
    python tools/patch_names.py --in ... --out ... --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

_BUNDLED = os.path.join(os.path.dirname(HERE), "libs")
if os.path.isdir(_BUNDLED):
    sys.path.insert(0, _BUNDLED)

import sqlcipher3 as sqlite3  # noqa: E402

import patch_db as PD  # noqa: E402

TABLE = "LocalizeCharProfileDBSchema"
SLOT_FULL = 9
SLOT_SURNAME = 23
SLOT_GIVEN = 25
NAME_SLOTS = (SLOT_FULL, SLOT_SURNAME, SLOT_GIVEN)

DEFAULT_NAMES = os.path.join(HERE, "cn_student_names.json")
SCHALE_CN_URL = "https://schaledb.com/data/cn/students.min.json"


# ----------------------------------------------------------------- flatbuffer
def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _i32(b, o):
    return struct.unpack_from("<i", b, o)[0]


def _u16(b, o):
    return struct.unpack_from("<H", b, o)[0]


def _vtable(b, table):
    vt = table - _i32(b, table)
    return vt, _u16(b, vt), _u16(b, vt + 2)


def _slots(b, vt, vsize):
    return [_u16(b, vt + i) for i in range(4, vsize, 2)]


def _read_string(b, field_pos):
    """Return (target, length, text) when the u32 at field_pos offsets to a string."""
    if field_pos + 4 > len(b):
        return None
    target = field_pos + _u32(b, field_pos)
    if target + 4 > len(b):
        return None
    length = _u32(b, target)
    if length == 0 or length > 100000:
        return None
    end = target + 4 + length
    if end >= len(b) or b[end] != 0:
        return None
    try:
        text = b[target + 4:end].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not all(c.isprintable() or c in "\n\r\t" for c in text):
        return None
    return target, length, text


def rewrite_names(blob, replacements):
    """Return a new blob with the string fields in ``replacements`` swapped.

    ``replacements`` maps slot index -> new text.  New strings are *appended*
    after the existing data (each 4-byte aligned, length prefix + UTF-8 + NUL)
    and only the three field offsets are repointed; every pre-existing byte is
    left exactly where it was.  That matters because some rows contain empty
    vectors whose offsets point into the middle of the string area -- moving
    existing strings would silently corrupt them.  Unreferenced old strings
    simply stay in the blob.

    Raises ValueError if the layout does not match what this tool knows how to
    rebuild safely.
    """
    b = bytes(blob)
    root = _u32(b, 0)
    vt, vsize, tsize = _vtable(b, root)
    slots = _slots(b, vt, vsize)

    field_pos = {}
    for slot in replacements:
        if slot >= len(slots) or not slots[slot]:
            raise ValueError(f"slot {slot} missing in this row")
        pos = root + slots[slot]
        if not _read_string(b, pos):
            raise ValueError(f"slot {slot} is not a string field")
        field_pos[slot] = pos

    out = bytearray(b)
    table_end = root + tsize
    for slot in sorted(replacements):
        payload = replacements[slot].encode("utf-8")
        while len(out) % 4:
            out.append(0)
        pos = len(out)
        out += struct.pack("<I", len(payload)) + payload + b"\x00"
        struct.pack_into("<I", out, field_pos[slot], pos - field_pos[slot])

    # The table, vtable and every scalar must be byte-identical.  Only the u32
    # offsets in the replaced slots may differ inside the table region.
    allowed = set(field_pos.values())
    for pos in range(0, table_end, 4):
        if pos in allowed:
            continue
        if out[pos:pos + 4] != b[pos:pos + 4]:
            raise ValueError(f"table region changed unexpectedly at {pos}")
    return bytes(out)


# --------------------------------------------------------------- name source
def load_names(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    names = {}
    for key, val in raw.items():
        try:
            cid = int(key)
        except ValueError:
            continue
        if isinstance(val, dict) and val.get("full"):
            names[cid] = {
                "full": val["full"],
                "surname": val.get("surname") or "",
                "given": val.get("given") or "",
            }
    return names


def _simplify(text):
    """Character-level Traditional -> Simplified, so CN data that still carries
    Japanese-kanji glyphs (e.g. 小鳥遊) matches the rest of the CN text."""
    if not text:
        return text
    from t2s import Converter
    return _T2S.convert(text)


_T2S = None


def fetch_names(url=SCHALE_CN_URL, gl_ids=None, gl_has_surname=None):
    """Build the name map from SchaleDB's CN students.json.

    ``gl_ids`` / ``gl_has_surname`` (from the GL profile table) let the map
    follow the GL row's own shape: a GL row without a surname (10135 "Kei")
    must not gain one, and CN machine-name variants are collapsed onto the GL
    row that actually exists.  Without them the raw CN data is used.
    """
    global _T2S
    if _T2S is None:
        from t2s import Converter
        _T2S = Converter("t2s")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    items = data.items() if isinstance(data, dict) else enumerate(data)
    raw = {}
    for key, val in items:
        if not isinstance(val, dict):
            continue
        cid = val.get("Id", key)
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        fam = (val.get("FamilyNameChange") or val.get("FamilyName") or "").strip()
        per = (val.get("PersonalNameChange") or val.get("PersonalName") or "").strip()
        if per:
            raw[cid] = {"full": _simplify(fam + per),
                        "surname": _simplify(fam),
                        "given": _simplify(per)}
    if not gl_ids:
        return raw
    # Keep only ids the GL build has, and respect the GL row's surname presence.
    names = {}
    for cid in gl_ids:
        entry = raw.get(cid) or raw.get(cid // 10000)
        if not entry:
            continue
        if gl_has_surname is not None and not gl_has_surname.get(cid, True):
            entry = {"full": entry["given"], "surname": "", "given": entry["given"]}
        names[cid] = entry
    return names


# ---------------------------------------------------------------------- main
def open_db(path, key):
    con = sqlite3.connect(path)
    con.execute(f'PRAGMA key = "x\'{key}\'"')
    return con


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="src", required=True, help="original (or already simplified) ExcelDB.db")
    ap.add_argument("--out", dest="dst", required=True, help="output database")
    ap.add_argument("--names", default=DEFAULT_NAMES, help="characterId -> CN name map (JSON)")
    ap.add_argument("--fetch", action="store_true", help="(re)build --names from SchaleDB CN data")
    ap.add_argument("--key", default=PD.DEFAULT_KEY, help="SQLCipher key (hex)")
    ap.add_argument("--dry-run", action="store_true", help="report changes without writing --out")
    args = ap.parse_args()

    if not os.path.isfile(args.src):
        print(f"input not found: {args.src}")
        return 1

    if not args.dry_run:
        shutil.copy2(args.src, args.dst)
    target = args.dst if not args.dry_run else args.dst + ".dryrun"
    if args.dry_run:
        shutil.copy2(args.src, target)

    con = open_db(target, args.key)
    cur = con.cursor()
    try:
        cur.execute("SELECT count(*) FROM sqlite_master")
    except Exception as exc:                                  # pragma: no cover
        print(f"could not open database (wrong key?): {exc}")
        return 1

    rows = cur.execute(f'SELECT rowid, CharacterId, Bytes FROM [{TABLE}]').fetchall()

    if args.fetch:
        gl_ids = set()
        gl_has_surname = {}
        for _rowid, cid, blob in rows:
            if not isinstance(blob, (bytes, bytearray)) or len(blob) < 16:
                continue
            cid = int(cid)
            gl_ids.add(cid)
            try:
                b = bytes(blob)
                root = _u32(b, 0)
                vt, vsize, _ = _vtable(b, root)
                slots = _slots(b, vt, vsize)
                gl_has_surname[cid] = bool(slots[SLOT_SURNAME] and _read_string(b, root + slots[SLOT_SURNAME]))
            except (struct.error, ValueError):
                gl_has_surname[cid] = True
        names = fetch_names(gl_ids=gl_ids, gl_has_surname=gl_has_surname)
        with open(args.names, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in sorted(names.items())},
                      f, ensure_ascii=False, indent=1)
        print(f"wrote {len(names)} CN names to {args.names}")
    if not os.path.isfile(args.names):
        print(f"name map not found: {args.names} (pass --fetch once, or --names)")
        return 1
    names = load_names(args.names)
    print(f"names: {len(names)} entries from {os.path.basename(args.names)}")

    rows_changed = fields_changed = skipped = 0
    updates = []
    for rowid, cid, blob in rows:
        if not isinstance(blob, (bytes, bytearray)) or len(blob) < 16:
            continue
        cid = int(cid)
        entry = names.get(cid)
        if entry is None:
            entry = names.get(cid // 10000)
            if entry is not None:
                print(f"  [{cid}] using the base id {cid // 10000} for its name")
        if not entry:
            skipped += 1
            continue
        b = bytes(blob)
        try:
            root = _u32(b, 0)
            vt, vsize, _ = _vtable(b, root)
            slots = _slots(b, vt, vsize)
        except (struct.error, ValueError):
            skipped += 1
            continue

        replacements = {}
        writable = False
        for slot, want in ((SLOT_FULL, "full"), (SLOT_SURNAME, "surname"), (SLOT_GIVEN, "given")):
            new = entry[want]
            if not new or slot >= len(slots) or not slots[slot]:
                continue
            cur_str = _read_string(b, root + slots[slot])
            if cur_str is None:
                continue
            writable = True
            if cur_str[2] != new:
                replacements[slot] = new
        if not replacements:
            if not writable:
                print(f"  [{cid}] has a CN name but no readable name slot in this row")
            continue
        try:
            new_blob = rewrite_names(b, replacements)
        except ValueError as exc:
            print(f"  [{cid}] skipped: {exc}")
            skipped += 1
            continue
        rows_changed += 1
        fields_changed += len(replacements)
        updates.append((new_blob, rowid))

    if updates:
        cur.executemany(f"UPDATE [{TABLE}] SET Bytes=? WHERE rowid=?", updates)
        con.commit()
    con.close()

    print(f"rows scanned={len(rows)} changed={rows_changed} "
          f"fields={fields_changed} skipped={skipped}")
    if args.dry_run:
        print(f"[dry-run] output left at {target}")
    else:
        print(f"output: {target} ({os.path.getsize(target) / 1048576:.1f} MB)")
    return 0



if __name__ == "__main__":
    sys.exit(main())
