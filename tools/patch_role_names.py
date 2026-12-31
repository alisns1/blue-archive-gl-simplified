#!/usr/bin/env python3
"""Replace the old Traditional-Chinese student names in structured character-name
fields of ExcelDB.db with the official Simplified-Chinese (CN server) names.

Why a second name tool
----------------------
``patch_names.py`` rewrites the student's *profile* (full name / surname / given
name in ``LocalizeCharProfileDBSchema``).  Two other tables also hold the
character's display name as its own FlatBuffer string field:

    ScenarioCharacterNameDBSchema  slot 8   the name shown on the story name plate
    LocalizeEtcDBSchema            slot 7   speaker / item names such as
                                            "阳奈(泳装)" or
                                            "特别神名文字组合包 (仁耶)"

They still carried the localisation team's old names after the profile patch,
so the name plate said one thing and the profile another.  This tool updates
those two slots as well.

Free text is deliberately *not* touched
---------------------------------------
Dialogue, item descriptions and UI sentences embed the old names in running
text alongside ordinary words (希望 = "hope", 季 = "season", 紫 = "purple",
莉 inside 克莉斯缇娜, Kei inside "Kei.sav").  A whole-text substitution would
rewrite thousands of ordinary words, so this tool only edits a string field
when the *structure* of the field proves it is a name:

  1. exact match      whole field (whitespace-trimmed) equals an old name
  2. name + suffix    field starts with  "<old name>("  or "<old name>（"
                      (optional spaces before the paren); only the name is
                      replaced, the suffix is kept verbatim
  3. "&" compounds     field split on '&' / '＆'; each segment is trimmed and
                      an exact old name is replaced; other segments stay
  4. name in brackets  field is  "<label> (<name>)" / "<label>（<name>）";
                      only what is inside the brackets is handled by rules 1-3
                      (recursively, e.g. "(宁瑠(制服))")

Anything else is left byte-for-byte alone: "紫色", "紫罗兰多人沙发",
"喜美的拨片", "[赛季1] 战斗通行证积分" or "知世的粉丝A" are not names.

How strings are replaced
------------------------
Like ``patch_names.py``, new strings are *appended* at the end of the row's
blob (4-byte aligned) and only the field's u32 offset is repointed.  No
pre-existing byte moves, because some rows contain zero-length vectors whose
offsets point into the string area.

Where the old -> new map comes from
-----------------------------------
It is derived from the database being patched, not from a separate table: each
``LocalizeCharProfileDBSchema`` row still holds the old (Simplified-converted)
full / surname / given name before it is replaced, and ``--names``
(``tools/cn_student_names.json``) gives the new CN name for the same row.  The
mapping is therefore exactly the set of renames the profile patch made.
A value that maps to two different new names is reported and dropped.

Because the map is read from those old profile names, this tool must run
BEFORE ``patch_names.py`` replaces them:

    patch_db.py  ->  patch_role_names.py  ->  patch_names.py  ->  patch_catalog.py

The tool is idempotent: on a database it has already processed it changes
nothing.  If the profile table no longer contains any old names (i.e. it ran
after ``patch_names.py``) it says so and exits 0 without writing anything.

Usage
-----
    python tools/patch_role_names.py --in ExcelDB.cn.db --out ExcelDB.roles.db
    python tools/patch_role_names.py --in ... --out ... --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

_BUNDLED = os.path.join(os.path.dirname(HERE), "libs")
if os.path.isdir(_BUNDLED):
    sys.path.insert(0, _BUNDLED)

import sqlcipher3 as sqlite3  # noqa: E402

import patch_db as PD  # noqa: E402
import patch_names as PN  # noqa: E402

PROFILE_TABLE = "LocalizeCharProfileDBSchema"
# table -> slot holding the Traditional-Chinese display name
NAME_TABLES = {
    "ScenarioCharacterNameDBSchema": 8,
    "LocalizeEtcDBSchema": 7,
}

DEFAULT_NAMES = os.path.join(HERE, "cn_student_names.json")

_RE_PREFIX = re.compile(r"^(\s*)([^()（）]+?)(\s*)([（(].*)$")
_RE_SEP = re.compile(r"([&＆])")


# --------------------------------------------------------------------- mapping
def build_old_to_new(cur, names):
    """old (Simplified-converted) name -> new CN name, from the profile rows.

    Returns (mapping, conflicts).  Only the three Traditional name slots are
    consulted, and the profile rows are expected to still be in their
    pre-``patch_names.py`` state.  On an already-patched database old == new
    for every row, so the mapping is empty.
    """
    mapping = {}
    conflicts = {}
    rows = cur.execute(
        f"SELECT CharacterId, Bytes FROM [{PROFILE_TABLE}]").fetchall()
    for cid, blob in rows:
        if not isinstance(blob, (bytes, bytearray)) or len(blob) < 16:
            continue
        cid = int(cid)
        entry = names.get(cid) or names.get(cid // 10000)
        if not entry:
            continue
        b = bytes(blob)
        try:
            root = PN._u32(b, 0)
            vt, vsize, _ = PN._vtable(b, root)
            slots = PN._slots(b, vt, vsize)
        except (ValueError, struct.error):
            continue
        for slot, key in ((PN.SLOT_FULL, "full"),
                          (PN.SLOT_SURNAME, "surname"),
                          (PN.SLOT_GIVEN, "given")):
            if slot >= len(slots) or not slots[slot]:
                continue
            got = PN._read_string(b, root + slots[slot])
            if not got:
                continue
            old = (got[2] or "").strip()
            new = entry.get(key) or ""
            if not old or not new or old == new:
                continue
            if old in mapping and mapping[old] != new:
                conflicts.setdefault(old, {mapping[old]}).add(new)
            else:
                mapping[old] = new
    for old in conflicts:
        mapping.pop(old, None)
    return mapping, conflicts


# ---------------------------------------------------------------- text rewrite
def _replace_token(token, mapping):
    """Rule 1 + 2 on one token: whole token, or token followed by a bracket.

    Returns (new_token, changed).  No substring matching beyond that.
    """
    stripped = token.strip()
    if stripped in mapping:
        return token.replace(stripped, mapping[stripped], 1), True
    m = _RE_PREFIX.match(token)
    if m and m.group(2) in mapping:
        lead, name, gap, rest = m.groups()
        return lead + mapping[name] + gap + rest, True
    return token, False


def _last_paren_group(s):
    """Index of the '(' / '（' matching the final ')' / '）', or -1."""
    if not (s.endswith(")") or s.endswith("）")):
        return -1
    depth = 0
    for i in range(len(s) - 1, -1, -1):
        c = s[i]
        if c in ")）":
            depth += 1
        elif c in "(（":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _replace_paren_inner(s, mapping):
    """Rule 4: '<label> (<name>)' -> rewrite only inside the brackets."""
    oi = _last_paren_group(s)
    if oi < 0 or oi >= len(s) - 1:
        return s, False
    inner = s[oi + 1:-1]
    new_inner, kind = transform(inner, mapping)
    if new_inner == inner:
        return s, False
    return s[:oi + 1] + new_inner + s[-1], True


def transform(s, mapping):
    """Apply rules 1-4 to one display-name string.

    Returns (new_text, kind) where kind is one of 'exact', 'prefix', 'amp',
    'paren' or 'none'.  The text is never changed unless one of the rules
    proves the whole token is an old name.
    """
    if not s:
        return s, "none"

    new, changed = _replace_token(s, mapping)
    if changed:
        kind = "exact" if s.strip() in mapping else "prefix"
        return new, kind

    new, changed = _replace_paren_inner(s, mapping)
    if changed:
        return new, "paren"

    if "&" in s or "＆" in s:
        parts = _RE_SEP.split(s)
        out = []
        changed = False
        for part in parts:
            if _RE_SEP.fullmatch(part):
                out.append(part)
                continue
            new_part, c = _replace_token(part, mapping)
            out.append(new_part)
            changed = changed or c
        if changed:
            return "".join(out), "amp"

    return s, "none"


# ---------------------------------------------------------------- flatbuffer
def rewrite_slot(blob, slot, new_text):
    """Return blob with one string field repointed at an appended new string.

    Same append-only strategy as patch_names.rewrite_names; reused here so
    both tools share one implementation.
    """
    return PN.rewrite_names(blob, {slot: new_text})


# ---------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="src", required=True,
                    help="database after patch_db.py, BEFORE patch_names.py")
    ap.add_argument("--out", dest="dst", required=True, help="output database")
    ap.add_argument("--names", default=DEFAULT_NAMES,
                    help="characterId -> CN name map (JSON, same as patch_names.py)")
    ap.add_argument("--key", default=PD.DEFAULT_KEY, help="SQLCipher key (hex)")
    ap.add_argument("--dry-run", action="store_true",
                    help="write to <out>.dryrun and report, like patch_names.py")
    args = ap.parse_args()

    if not os.path.isfile(args.src):
        print(f"input not found: {args.src}")
        return 1
    if not os.path.isfile(args.names):
        print(f"name map not found: {args.names} (run patch_names.py --fetch once)")
        return 1

    names = PN.load_names(args.names)
    target = args.dst + ".dryrun" if args.dry_run else args.dst
    shutil.copy2(args.src, target)

    con = sqlite3.connect(target)
    cur = con.cursor()
    cur.execute(f"PRAGMA key = \"x'{args.key}'\"")
    try:
        cur.execute("SELECT count(*) FROM sqlite_master")
    except Exception as exc:                                    # pragma: no cover
        print(f"could not open database (wrong key?): {exc}")
        return 1

    mapping, conflicts = build_old_to_new(cur, names)
    print(f"old -> CN name pairs: {len(mapping)}"
          + (f"  (dropped {len(conflicts)} ambiguous: {sorted(conflicts)})"
             if conflicts else ""))
    if not mapping:
        # The map is read from the *old* names still in the profile table, so
        # this tool has to run BEFORE patch_names.py replaces them.
        print("  no old names left in the profile table - this tool must run "
              "BEFORE patch_names.py (order: patch_db -> patch_role_names -> "
              "patch_names -> patch_catalog); nothing to do.")
        con.close()
        return 0

    grand_rows = grand_fields = 0
    for table, slot in NAME_TABLES.items():
        try:
            rows = cur.execute(
                f'SELECT rowid, Bytes FROM [{table}]').fetchall()
        except Exception as exc:
            print(f"  [{table}] skipped: {exc}")
            continue
        updates = []
        kinds = {"exact": 0, "prefix": 0, "amp": 0, "paren": 0}
        for rowid, blob in rows:
            if not isinstance(blob, (bytes, bytearray)) or len(blob) < 16:
                continue
            b = bytes(blob)
            try:
                root = PN._u32(b, 0)
                vt, vsize, _ = PN._vtable(b, root)
                slots = PN._slots(b, vt, vsize)
            except Exception:
                continue
            if slot >= len(slots) or not slots[slot]:
                continue
            cur_str = PN._read_string(b, root + slots[slot])
            if cur_str is None:
                continue
            new_text, kind = transform(cur_str[2], mapping)
            if new_text == cur_str[2]:
                continue
            try:
                new_blob = rewrite_slot(b, slot, new_text)
            except ValueError as exc:
                print(f"  [{table}] rowid={rowid} skipped: {exc}")
                continue
            kinds[kind] += 1
            updates.append((new_blob, rowid))
        if updates:
            cur.executemany(
                f"UPDATE [{table}] SET Bytes=? WHERE rowid=?", updates)
            con.commit()
        n = len(updates)
        grand_rows += n
        grand_fields += n
        print(f"  [{table}] slot {slot}: rows={len(rows)} changed={n} "
              f"({', '.join(f'{k}={v}' for k, v in kinds.items() if v) or 'none'})")

    con.close()
    print(f"rows scanned -> changed={grand_rows} fields={grand_fields}")
    if args.dry_run:
        print(f"[dry-run] output left at {target}")
    else:
        print(f"output: {target} "
              f"({os.path.getsize(target) / 1048576:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
