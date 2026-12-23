#!/usr/bin/env bash
# Put back the databases and settings a deploy backed up — and nothing else.
#
#   scripts/lib/restore-data.sh [--check] <ASTRO_DATA> <backup> [<project schema> <library schema>]
#
# <backup> is what scripts/deploy.sh recorded in last-backup: a ZFS snapshot
# ("pool/astro@astrostack-pre-v…") of the dataset mounted at ASTRO_DATA, or a
# .tar.gz of the databases and settings under library/ and state/.
#
# Only files under library/ and state/ are written, and only the ones the backup
# holds: the databases (*.sqlite*), config.json, the calibration registry
# (library/calibration/masters.json) and the app's other state/*.json — never
# state/updater/, the update helper's own queue. The same set as deploy.sh's
# tar backup (a test pins that they agree). It NEVER runs `zfs rollback`:
# incoming/ lives in the same dataset, so rolling the dataset back deletes every
# raw sub copied in since the snapshot — and incoming/ holds the only copy of
# those subs (AGENTS.md §10). The snapshot is read through its own read-only view,
# <mountpoint>/.zfs/snapshot/<name>/, which works whether or not `snapdir` is
# visible.
#
# With the two schema numbers (the SCHEMA_VERSION / LIBRARY_SCHEMA_VERSION of the
# version being rolled back TO), a backup whose databases are newer than that
# version can read is refused before anything is written: restoring it would
# leave an app that cannot open its own library (full audit 2026-11-26,
# backend.md finding 17 — `rollback.sh <older tag> --restore-data` always
# restores the LAST deploy's backup). --check does only that test, and writes
# nothing.
#
# Called by scripts/rollback.sh with the app stopped (and with --check before it
# stops the app).
set -euo pipefail

die() { echo "ERROR: $*" >&2; exit 1; }
CHECK=0
[ "${1:-}" = --check ] && { CHECK=1; shift; }
{ [ "$#" -eq 2 ] || [ "$#" -eq 4 ]; } \
  || die "usage: $0 [--check] <ASTRO_DATA> <backup> [<project schema> <library schema>]"
DATA="$1"; BACKUP="$2"; MAX_PROJECT="${3:-}"; MAX_LIBRARY="${4:-}"
[ -d "$DATA" ] || die "data folder '$DATA' does not exist."

TMP=""
trap '[ -n "$TMP" ] && rm -rf "$TMP"' EXIT
case "$BACKUP" in
  *@*)
    SRC="$DATA/.zfs/snapshot/${BACKUP#*@}"
    [ -d "$SRC" ] || die "snapshot $BACKUP is not readable at $SRC."
    ;;
  *.tar.gz)
    [ -f "$BACKUP" ] || die "backup file $BACKUP is missing."
    TMP="$(mktemp -d)"
    tar -xzf "$BACKUP" -C "$TMP"
    SRC="$TMP"
    ;;
  *) die "don't know how to restore '$BACKUP'." ;;
esac

# BACKUP-FILES: the same expression as deploy.sh's tar backup.
FILES=()
for top in library state; do
  [ -d "$SRC/$top" ] || continue
  while IFS= read -r -d '' f; do FILES+=("$f"); done \
    < <(cd "$SRC" && find "$top" -path state/updater -prune -o -type f \( -name '*.sqlite*' -o -name 'config.json' \
          -o -path library/calibration/masters.json -o -path 'state/*.json' \) -print0)
done
[ "${#FILES[@]}" -gt 0 ] || die "the backup holds no databases — nothing restored."

# The schema a SQLite file was written with (its header's user_version), or
# nothing when the file is not a SQLite database. Read from the header bytes so
# the NAS needs no sqlite3 program.
user_version() {
  [ "$(head -c 15 "$1" 2>/dev/null)" = "SQLite format 3" ] || return 0
  od -An -tu1 -j60 -N4 "$1" | awk '{print $1*16777216 + $2*65536 + $3*256 + $4}'
}
if [ -n "$MAX_PROJECT" ] || [ -n "$MAX_LIBRARY" ]; then
  for f in "${FILES[@]}"; do
    case "$f" in
      library/library.sqlite) max="$MAX_LIBRARY"; what="library" ;;
      library/targets/*/project.sqlite) max="$MAX_PROJECT"; what="target" ;;
      *) continue ;;
    esac
    v="$(user_version "$SRC/$f")"
    if [ -n "$v" ] && [ -n "$max" ] && [ "$v" -gt "$max" ]; then
      die "this backup ($BACKUP) was made by a newer version: its $what database ($f) has format $v, and the version you are going back to reads up to $max. Restoring it would leave an app that cannot open your library, so nothing was restored. Go back to a version at least as new as the one that made this backup instead."
    fi
  done
fi
if [ "$CHECK" = 1 ]; then
  echo "The backup $BACKUP can be read by the version you are going back to."
  exit 0
fi

# Everything under DATA was written by the app, and this runs as root: a folder the
# app replaced with a link (library/ -> /etc) must stop the restore, not be followed.
# The app is stopped for the whole restore, so checking first is enough.
no_links() {
  local d="$DATA" part
  IFS=/ read -r -a parts <<< "$1"
  for part in "${parts[@]}"; do
    d="$d/$part"
    [ -L "$d" ] && die "$d is a link, not a folder — refusing to restore through it."
  done
  return 0
}
for f in "${FILES[@]}"; do no_links "$f"; done

# An older database next to a newer write-ahead log is how SQLite corrupts one, so
# the current logs go first; the backup's own (taken with the app stopped) come back
# with it below.
for top in library state; do
  [ -d "$DATA/$top" ] && [ ! -L "$DATA/$top" ] || continue
  find "$DATA/$top" -type f \( -name '*.sqlite-wal' -o -name '*.sqlite-shm' -o -name '*.sqlite-journal' \) -delete
done

for f in "${FILES[@]}"; do
  mkdir -p "$DATA/$(dirname "$f")"
  cp -p --remove-destination "$SRC/$f" "$DATA/$f"
done
echo "Restored ${#FILES[@]} files from $BACKUP (library/ and state/ only; incoming/ untouched)."
echo "Next: once the app is up, re-scan and check History. Stacks and edits made after this backup are not listed any more; their files are still on disk."
