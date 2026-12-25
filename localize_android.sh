#!/usr/bin/env bash
# Blue Archive GL: Traditional Chinese -> Simplified Chinese, run ON the Android device.
#
# The other scripts (localize_phone.ps1 / localize_phone.sh) drive a phone over adb from a
# computer.  This one is the opposite: it runs on the device itself and edits the resource
# directory directly, so no computer and no adb are required.
#
# Requirements:
#   * a shell that can read+write the resource directory below.
#     Normal apps cannot touch Android/data on Android 11+, so you need root (KernelSU /
#     Magisk), `adb shell` (uid 2000), or a rooted Termux / proot environment.
#   * python3 with `pip install -r requirements.txt`.
#     On arm64 UnityPy builds a small C++ extension: if pip fails with
#     "Python.h: No such file or directory", install python3-dev first
#     (Debian/Ubuntu: apt install python3-dev, Termux: pkg install clang).
#
# Usage:
#   ./localize_android.sh                        # text + font unification
#   DRY_RUN=1 ./localize_android.sh              # build the patched files, do not push
#   SKIP_FONT=1 ./localize_android.sh            # text only
#   BA_RESOURCE_DIR=/path ./localize_android.sh  # override the resource directory
#   BA_KEY=<64-hex> ./localize_android.sh        # override the SQLCipher key
#   PYTHON=/path/to/python3 ./localize_android.sh
#   FONT_REGULAR=<otf> FONT_BOLD=<otf> ./localize_android.sh  # use your own fonts
set -euo pipefail

PKG=com.nexon.bluearchive
BASE="${BA_RESOURCE_DIR:-/sdcard/Android/data/$PKG/files/PUB/Resource}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$ROOT/work"
PY="${PYTHON:-python3}"
DRY_RUN="${DRY_RUN:-0}"
SKIP_FONT="${SKIP_FONT:-0}"
FONT_RELEASE="https://github.com/alisns1/blue-archive-gl-simplified/releases/download/1.1.0"
MIN_FONT_BYTES=6000000

msg()  { printf '%s\n' "$*"; }
warn() { printf '  [!!] %s\n' "$*" >&2; }

command -v "$PY" >/dev/null 2>&1 || { warn "python3 not found (set PYTHON=...)"; exit 1; }
[ -d "$BASE" ] || { warn "resource directory not found: $BASE"; msg '     set BA_RESOURCE_DIR=/path/to/.../files/PUB/Resource'; exit 1; }

# Copy one file over the game's original, keeping the original owner and mode.
# (Android's /sdcard is a FUSE filesystem; a plain cp can otherwise leave the file
#  owned by the wrong uid and the game then cannot read it.)
push_file() {
    local src="$1" dst="$2" uid="" gid="" mode="" a b
    if [ -e "$dst" ]; then
        uid=$(stat -c '%u' "$dst" 2>/dev/null || true)
        gid=$(stat -c '%g' "$dst" 2>/dev/null || true)
        mode=$(stat -c '%a' "$dst" 2>/dev/null || true)
    fi
    cp -f "$src" "$dst"
    [ -n "$uid" ] && chown "$uid:$gid" "$dst" 2>/dev/null || true
    [ -n "$mode" ] && chmod "$mode" "$dst" 2>/dev/null || true
    a=$(md5sum "$src" | awk '{print $1}')
    b=$(md5sum "$dst" | awk '{print $1}')
    [ "$a" = "$b" ] || { warn "md5 mismatch after copy: $dst"; return 1; }
    msg "  [ok] pushed $(basename "$dst") (md5 $b)"
}

msg '=== stopping the game ==='
if command -v am >/dev/null 2>&1; then
    am force-stop "$PKG" >/dev/null 2>&1 || true
    msg "  [ok] am force-stop $PKG"
else
    msg "  [--] 'am' not found - make sure the game is closed"
fi

mkdir -p "$WORK"
ORIG_DB="$WORK/ExcelDB.orig.db"
ORIG_CAT="$WORK/TableCatalog.orig.bytes"
CN_DB="$WORK/ExcelDB.cn.db"
CN_CAT="$WORK/TableCatalog.cn.bytes"

msg '=== backing up the original files ==='
cp -f "$BASE/Preload/TableBundles/ExcelDB.db" "$ORIG_DB"
cp -f "$BASE/Catalog/TableBundles/TableCatalog.bytes" "$ORIG_CAT"
msg "  [ok] backups: $ORIG_DB"
msg "               $ORIG_CAT"

msg '=== converting Traditional -> Simplified ==='
KEY_ARGS=()
[ -n "${BA_KEY:-}" ] && KEY_ARGS=(--key "$BA_KEY")
"$PY" -u "$ROOT/tools/patch_db.py" --in "$ORIG_DB" --out "$CN_DB" "${KEY_ARGS[@]}"

msg '=== applying the CN server student names to role-name fields ==='
"$PY" -u "$ROOT/tools/patch_role_names.py" --in "$CN_DB" --out "$CN_DB.roles" "${KEY_ARGS[@]}"
mv -f "$CN_DB.roles" "$CN_DB"

msg '=== applying the CN server student names ==='
"$PY" -u "$ROOT/tools/patch_names.py" --in "$CN_DB" --out "$CN_DB.names" "${KEY_ARGS[@]}"
mv -f "$CN_DB.names" "$CN_DB"

msg '=== patching the catalog CRC32 ==='
"$PY" -u "$ROOT/tools/patch_catalog.py" --catalog "$ORIG_CAT" --db "$CN_DB" \
      --out "$CN_CAT" --expect-crc-db "$ORIG_DB"

if [ "$DRY_RUN" != "0" ]; then
    msg '=== dry run: nothing pushed ==='
    exit 0
fi

msg '=== pushing the patched files back ==='
push_file "$CN_DB"  "$BASE/Preload/TableBundles/ExcelDB.db"
push_file "$CN_CAT" "$BASE/Catalog/TableBundles/TableCatalog.bytes"

# ---------------------------------------------------------------- bundled font (optional)
# Same fix as localize_phone.ps1: the built-in NotoSansTC subset lacks many Simplified
# glyphs, so Unity falls back to a system font per character and weights look mixed.
# tools/patch_font.py swaps the two Font assets for Noto Sans SC and restores the
# bundle CRC32.  This stage is optional: any failure only prints [!!] and is skipped.

valid_font() {
    [ -f "$1" ] || return 1
    local size
    size=$(wc -c < "$1" | tr -d ' ')
    [ "$size" -ge "$MIN_FONT_BYTES" ] || { warn "font looks truncated: $(basename "$1") ($size bytes)"; return 1; }
    [ "$(head -c 4 "$1")" = 'OTTO' ] || { warn "not an OpenType/CFF font: $(basename "$1")"; return 1; }
    return 0
}

download_font() {
    local name="$1" dest="$ROOT/fonts/$1"
    mkdir -p "$ROOT/fonts"
    msg "  downloading $name ..." >&2
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 2 -o "$dest" "$FONT_RELEASE/$name" || true
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$dest" "$FONT_RELEASE/$name" || true
    else
        warn "no curl/wget to download $name"
        return 1
    fi
    if valid_font "$dest"; then msg "  [ok] $dest" >&2; printf '%s\n' "$dest"; return 0; fi
    rm -f "$dest"
    return 1
}

font_stage() {
    local patch_tool="$ROOT/tools/patch_font.py"
    [ -f "$patch_tool" ] || { warn "missing $patch_tool"; return 0; }

    if ! "$PY" -c 'import UnityPy, lz4' >/dev/null 2>&1; then
        msg '=== installing the font dependencies (one time): UnityPy + lz4 ==='
        "$PY" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple 'UnityPy==1.25.2' lz4 || \
            "$PY" -m pip install --disable-pip-version-check 'UnityPy==1.25.2' lz4 || true
    fi
    if ! "$PY" -c 'import UnityPy, lz4' >/dev/null 2>&1; then
        warn 'the font stage needs UnityPy + lz4, which this Python cannot import - skipping.'
        msg  '     pip install "UnityPy==1.25.2" lz4   (arm64: install python3-dev first)'
        return 0
    fi

    local reg="${FONT_REGULAR:-$ROOT/fonts/NotoSansSC-Regular.otf}"
    local bold="${FONT_BOLD:-$ROOT/fonts/NotoSansSC-Bold.otf}"
    if ! valid_font "$reg"; then reg=$(download_font 'NotoSansSC-Regular.otf') || reg=''; fi
    if ! valid_font "$bold"; then bold=$(download_font 'NotoSansSC-Bold.otf') || bold=''; fi
    if [ -z "$reg" ] || [ -z "$bold" ]; then
        warn 'no usable Noto Sans SC fonts - skipping the optional font stage.'
        return 0
    fi
    msg "  fonts: $(basename "$reg") + $(basename "$bold")"

    local remote_dir="$BASE/Preload/Android"
    [ -d "$remote_dir" ] || { warn "no $remote_dir - skipping the font stage."; return 0; }

    local font_dir="$WORK/font" cand_dir="$WORK/font/cand" orig_dir="$WORK/font/orig"
    local out="$font_dir/patched.bundle" log="$font_dir/patch.log"
    mkdir -p "$cand_dir" "$orig_dir"

    try_patch() {
        rm -f "$out"
        "$PY" -u "$patch_tool" --find "$cand_dir" --regular "$reg" --bold "$bold" --out "$out" > "$log" 2>&1 && [ -f "$out" ]
    }

    # The two Font assets live in ONE bundle whose name contains -uis-_mxcommon-.
    # Only scan that one first (a symlink, so nothing is copied); if the naming ever
    # changes, fall back to every bundle in the directory.
    local f
    rm -f "$cand_dir"/*.bundle 2>/dev/null || true
    for f in "$remote_dir"/prologdepengroup*-uis-_mxcommon-*.bundle; do
        [ -e "$f" ] && ln -sf "$f" "$cand_dir/$(basename "$f")"
    done
    if [ -z "$(ls -A "$cand_dir" 2>/dev/null)" ]; then
        for f in "$remote_dir"/*.bundle; do
            [ -e "$f" ] && ln -sf "$f" "$cand_dir/$(basename "$f")"
        done
    fi
    if [ -z "$(ls -A "$cand_dir" 2>/dev/null)" ]; then
        warn "no *.bundle under $remote_dir - skipping the font stage."
        return 0
    fi

    if ! try_patch; then
        rm -f "$cand_dir"/*.bundle 2>/dev/null || true
        for f in "$remote_dir"/*.bundle; do
            [ -e "$f" ] && ln -sf "$f" "$cand_dir/$(basename "$f")"
        done
        try_patch || true
    fi
    sed 's/^/  /' "$log" | tail -30
    [ -f "$out" ] || { warn 'patch_font.py failed - the game bundle was NOT modified (text part is unaffected).'; return 0; }
    grep -q 'match=True' "$log" || { warn 'patch_font.py did not confirm the CRC32 match - refusing to push.'; return 0; }

    local hit
    hit=$(grep -oE '[^[:space:]]+\.bundle' "$log" | head -1 || true)
    [ -n "$hit" ] || { warn 'could not tell which bundle was patched - refusing to push.'; return 0; }
    [ -e "$hit" ] || hit="$cand_dir/$(basename "$hit")"
    local name; name=$(basename "$hit")

    # keep the FIRST pristine copy - re-running must not overwrite the only clean backup
    if [ ! -f "$orig_dir/$name" ]; then cp -Lp "$hit" "$orig_dir/$name"; fi

    msg "=== pushing the unified font bundle ($name) ==="
    if push_file "$out" "$remote_dir/$name"; then
        msg "  [ok] fonts unified (restart the game once if it still shows the old font)"
    fi
    msg "  rollback copy: $orig_dir/$name"
}

msg '=== unifying the in-game font (optional) ==='
if [ "$SKIP_FONT" = "1" ]; then
    msg '  [ok] font stage skipped (SKIP_FONT=1)'
else
    font_stage
fi

msg '=== fixing font fallback (app language -> Simplified Chinese) ==='
SDK=0
if command -v getprop >/dev/null 2>&1; then
    SDK=$(getprop ro.build.version.sdk 2>/dev/null || echo 0)
fi
if [ "${SDK:-0}" -ge 33 ] && command -v cmd >/dev/null 2>&1; then
    cmd locale set-app-locales "$PKG" --locales zh-Hans-CN >/dev/null 2>&1 || true
    msg "  app locale = $(cmd locale get-app-locales "$PKG" 2>/dev/null | head -1)"
else
    msg '  skipped (needs Android 13+ and the cmd tool)'
fi

msg ''
msg '=== done ==='
msg 'Launch the game; the UI and story text should now be Simplified Chinese.'
msg ''
msg 'Notes:'
msg '  * Re-run after every game update (the database changes).'
msg '  * Do not use the in-game repair / redownload button; it restores the original files.'
msg "  * Original files are backed up in: $WORK"
