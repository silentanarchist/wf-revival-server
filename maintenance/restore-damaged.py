"""Finds data files that were damaged on disk and puts back their copies from the nightly backups.

Written after 2026-12-24, when the server's drive started dropping out: files the server saved came out the
right size but filled with zero bytes (five player saves, sessions.json, match-tickets.json) or could not be
read at all (logs/playfab.jsonl).

    python maintenance/restore-damaged.py                  only lists what is damaged and what would be restored
    python maintenance/restore-damaged.py --apply          restores
    python maintenance/restore-damaged.py --apply "E:\\some backups"     backups in another folder (default C:\\WarpforgeRevival-backups)

STOP THE SERVER FIRST: a running server keeps writing these files.

What counts as damaged, under data\\ and for the settings file:
  - a file that cannot be read;
  - an empty file, or one that holds only zero bytes;
  - a .json file that is not valid JSON.
A .jsonl file (chat, match records) with zero bytes in it is only reported: restoring it whole would drop the
lines written since the backup, so that is left to a person.

For each damaged file the backups are searched from the newest to the oldest for a copy that is itself sound
(the backup script already refuses to make a backup holding a broken .json, so normally the newest has it).
Nothing is deleted: the damaged file is kept beside the restored one as <name>.damaged-<date>-<time>, and each
restored file is read back and compared before it takes the old one's place.
A player save goes back to how it was at that backup: what the player did since then is lost.
The scripts in the server folder are checked too (they must still be valid Python), but never restored from
here: take those from the repository.
"""
import datetime
import json
import os
import sys
import zipfile

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(SERVER, "data")
SETTINGS = os.path.join(SERVER, "content", "files", "revival-settings.json")
args = [a for a in sys.argv[1:] if a != "--apply"]
APPLY = "--apply" in sys.argv[1:]
BACKUPS = args[0] if args else r"C:\WarpforgeRevival-backups"
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def problem(path, data=None):
    """Why a file is damaged, or None when it looks sound. data: its bytes, when already read."""
    if data is None:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            return "cannot be read (%s)" % e
    if len(data) == 0:
        return "empty"
    if data.count(b"\0") == len(data):
        return "only zero bytes"
    lower = path.lower()
    if lower.endswith(".json"):
        try:
            json.loads(data.decode("utf-8"))
        except ValueError:
            return "not valid JSON" + (" (%d zero bytes in it)" % data.count(b"\0") if b"\0" in data else "")
    elif lower.endswith(".jsonl") and b"\0" in data:
        return "REPORT ONLY: %d zero bytes in it" % data.count(b"\0")
    return None


def backups():
    """The backup zips, newest first."""
    if not os.path.isdir(BACKUPS):
        return []
    found = [os.path.join(BACKUPS, f) for f in os.listdir(BACKUPS) if f.startswith("warpforge-data-") and f.endswith(".zip")]
    return sorted(found, key=os.path.getmtime, reverse=True)


def in_backup(zips, key):
    """(zip path, bytes) of the newest sound copy of the file a backup calls `key`, or (None, None)."""
    for path in zips:
        try:
            with zipfile.ZipFile(path) as z:
                names = {n.replace("\\", "/"): n for n in z.namelist()}       # made on Windows: backslashes in the names
                if key not in names:
                    continue
                data = z.read(names[key])
        except (OSError, zipfile.BadZipFile):
            continue
        if problem(key, data) is None:
            return path, data
    return None, None


def name_of(data):
    try:
        return str(json.loads(data.decode("utf-8")).get("DisplayName") or "")
    except (ValueError, AttributeError):
        return ""


def restore(path, data):
    kept = "%s.damaged-%s" % (path, STAMP)
    tmp = path + ".restore-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    with open(tmp, "rb") as f:
        if f.read() != data:
            raise OSError("the restored copy did not read back the same - is the drive still failing?")
    os.replace(path, kept)              # the damaged file is kept under another name
    os.replace(tmp, path)
    with open(path, "rb") as f:
        if f.read() != data:
            raise OSError("the file did not read back the same after it was put in place")
    return kept


def main():
    zips = backups()
    print("Server folder: %s" % SERVER)
    print("Backups: %d in %s%s" % (len(zips), BACKUPS, (", newest " + os.path.basename(zips[0])) if zips else ""))
    print("Mode: %s\n" % ("RESTORING" if APPLY else "list only (add --apply to restore)"))
    targets = []                        # (path on disk, name in the backups)
    for root, dirs, names in os.walk(DATA):
        dirs.sort()
        for name in sorted(names):
            if ".damaged-" in name or name.endswith((".tmp", ".restore-tmp")):
                continue
            full = os.path.join(root, name)
            targets.append((full, "data/" + os.path.relpath(full, DATA).replace("\\", "/")))
    targets.append((SETTINGS, "revival-settings.json"))
    checked = damaged = restored = failed = reported = 0
    for path, key in targets:
        if not os.path.isfile(path):
            continue
        checked += 1
        why = problem(path)
        if why is None:
            continue
        shown = os.path.relpath(path, SERVER)
        if why.startswith("REPORT ONLY"):
            reported += 1
            print("LOOK AT   %s: %s (not restored: a backup copy would lose the lines added since)" % (shown, why[13:]))
            continue
        damaged += 1
        source, data = in_backup(zips, key)
        who = name_of(data) if data and key.startswith("data/players/") else ""
        label = shown + ((" (player " + who + ")") if who else "")
        if source is None:
            failed += 1
            print("NO BACKUP %s: %s, and no sound copy in any backup" % (label, why))
            continue
        if not APPLY:
            print("DAMAGED   %s: %s -> would be restored from %s" % (label, why, os.path.basename(source)))
            continue
        try:
            kept = restore(path, data)
            restored += 1
            print("RESTORED  %s: %s; from %s; damaged file kept as %s" % (label, why, os.path.basename(source), os.path.basename(kept)))
        except OSError as e:
            failed += 1
            print("FAILED    %s: %s; %s" % (label, why, e))
    # the server's own scripts: only checked
    for name in sorted(os.listdir(SERVER)):
        if name.endswith(".py"):
            try:
                with open(os.path.join(SERVER, name), "rb") as f:
                    compile(f.read(), name, "exec")
            except (OSError, SyntaxError, ValueError) as e:
                failed += 1
                print("SCRIPT    %s is damaged (%s): take it from the repository" % (name, type(e).__name__))
    print("\n%d file(s) checked, %d damaged, %d restored, %d to look at by hand, %d not restorable or failed."
          % (checked, damaged, restored, reported, failed))
    if damaged and not APPLY:
        print("Nothing was changed. Run again with --apply to restore.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
