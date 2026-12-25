"""The second copy of the data folder (data_mirror.py): look at it, make it, and go back to the data drive.

    python maintenance/mirror.py status  [mirror folder]
    python maintenance/mirror.py seed    [mirror folder]      make or refresh the mirror from the data folder
    python maintenance/mirror.py resync  [mirror folder]      after a failover: copy what changed back to the data drive

The mirror folder is read from "dataMirror" in content/files/revival-settings.json when it is not given.

STOP THE SERVER for seed and resync: both compare the two folders file by file.

seed     Copies every data file the mirror does not have, or has differently, from the data folder to the mirror.
         A data file that is damaged on the face of it (only zeros, or a .json that is not JSON) is never copied
         over a sound mirror copy: the run stops and says so. Mirror files the data folder does not have are moved
         to _not-on-primary\\<time> inside the mirror. This is the same comparison the server makes at every start.
resync   For when the server has been running from the mirror (the mirror holds _mirror-state.json saying so).
         Copies every mirror file the data folder does not have, or has differently, back to the data folder, reading
         each one back; data-folder files the mirror no longer has are moved to _removed-while-on-mirror\\<time> in
         the data folder. Then the state file is renamed (kept), so the next start reads the data drive again.
         If anything cannot be written or does not read back, it stops and the server stays on the mirror.
Nothing is ever deleted by either command.
"""
import json
import os
import sys
import time

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER)
import data_mirror as dm  # noqa: E402

DATA = os.path.join(SERVER, "data")
SETTINGS = os.path.join(SERVER, "content", "files", "revival-settings.json")


def mirror_folder(args):
    if args:
        return os.path.abspath(args[0])
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            value = str(json.load(f).get("dataMirror") or "").strip()
    except (OSError, ValueError):
        value = ""
    if not value:
        sys.exit('No mirror folder: give one, or set "dataMirror" in content/files/revival-settings.json.')
    return os.path.abspath(value)


def files(root, skip_top):
    """Relative paths of the files under root (without the excluded top-level names)."""
    out = []
    for folder, dirs, names in os.walk(root):
        rel = os.path.relpath(folder, root)
        rel = "" if rel == "." else rel
        if not rel:
            dirs[:] = [d for d in dirs if d.lower() not in skip_top]
            names = [n for n in names if n.lower() not in skip_top and not n.startswith(dm.STATE_FILE)]
        dirs.sort()
        out += [os.path.join(rel, n) for n in sorted(names)]
    return out


def read(path):
    with open(path, "rb") as f:
        return f.read()


def state_of(mirror):
    try:
        return json.loads(read(os.path.join(mirror, dm.STATE_FILE)).decode("utf-8"))
    except (OSError, ValueError):
        return {}


def compare(mirror):
    skip = set(dm.DEFAULT_EXCLUDE) | {dm.ASIDE.lower(), dm.REMOVED}
    d, m = set(files(DATA, skip)), set(files(mirror, skip)) if os.path.isdir(mirror) else set()
    differ = []
    for rel in sorted(d & m):
        try:
            if read(os.path.join(DATA, rel)) != read(os.path.join(mirror, rel)):
                differ.append(rel)
        except OSError:
            differ.append(rel)
    return sorted(d - m), sorted(m - d), differ


def status(mirror):
    st = state_of(mirror)
    print("Data folder:   %s" % DATA)
    print("Mirror folder: %s%s" % (mirror, "" if os.path.isdir(mirror) else "  (does not exist yet)"))
    if st.get("mode") == "failover":
        print("STATE: the server is running FROM THE MIRROR since %s (%s)." % (st.get("since"), st.get("reason")))
        print("       When the data drive is fixed: stop the server, then: python maintenance/mirror.py resync")
    else:
        print("State: normal (the server reads the data folder and writes both).")
    only_data, only_mirror, differ = compare(mirror)
    print("Files only in the data folder: %d; only in the mirror: %d; different: %d" % (len(only_data), len(only_mirror), len(differ)))
    for label, items in (("only in the data folder", only_data), ("only in the mirror", only_mirror), ("different", differ)):
        for rel in items[:10]:
            print("   %s: %s" % (label, rel))
        if len(items) > 10:
            print("   ... and %d more" % (len(items) - 10))
    return 0


def seed(mirror):
    if state_of(mirror).get("mode") == "failover":
        sys.exit("The server has been running from the mirror: the mirror is the newer copy. Use resync, not seed.")
    result = dm.configure(DATA, mirror)
    if result != "normal":
        print("STOPPED: %s" % (dm.status().get("reason") or "the mirror folder could not be used"))
        if result == "failover":
            # a seed must not leave a failover behind: that state is only for a running server
            sf = os.path.join(mirror, dm.STATE_FILE)
            if os.path.isfile(sf):
                os.replace(sf, sf + ".seed-stopped-" + time.strftime("%Y%m%d-%H%M%S"))
            print("A data file is damaged while the mirror's copy is sound. Nothing more was copied.")
        return 1
    only_data, only_mirror, differ = compare(mirror)
    print("Mirror made: %s" % mirror)
    print("Check: only in the data folder %d, only in the mirror %d, different %d (all three should be 0)"
          % (len(only_data), len(only_mirror), len(differ)))
    return 0 if not (only_data or only_mirror or differ) else 1


def resync(mirror):
    st = state_of(mirror)
    if st.get("mode") != "failover":
        sys.exit("The mirror does not say the server has been running from it: nothing to copy back. (status shows the differences.)")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    only_data, only_mirror, differ = compare(mirror)
    todo = only_mirror + differ
    print("Copying %d file(s) from the mirror back to the data folder; moving %d aside." % (len(todo), len(only_data)))
    for rel in todo:
        src, dst = os.path.join(mirror, rel), os.path.join(DATA, rel)
        data = read(src)
        if not dm.sound(src, data) and os.path.isfile(dst) and dm.sound(dst, read(dst)):
            print("LEFT ALONE %s: the mirror's copy is damaged and the data folder's is sound" % rel)
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".resync-tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if read(tmp) != data:
            sys.exit("STOPPED: %s did not read back from the data drive. The server stays on the mirror." % rel)
        if os.path.isfile(dst):
            aside = os.path.join(DATA, dm.REMOVED, stamp, "replaced", rel)
            os.makedirs(os.path.dirname(aside), exist_ok=True)
            os.replace(dst, aside)                  # the stale copy is kept
        os.replace(tmp, dst)
        if read(dst) != data:
            sys.exit("STOPPED: %s did not read back from the data drive. The server stays on the mirror." % rel)
        try:
            s = os.stat(src)
            os.utime(dst, (s.st_atime, s.st_mtime))
        except OSError:
            pass
    for rel in only_data:
        aside = os.path.join(DATA, dm.REMOVED, stamp, rel)
        os.makedirs(os.path.dirname(aside), exist_ok=True)
        os.replace(os.path.join(DATA, rel), aside)
    only_data, only_mirror, differ = compare(mirror)
    left = [r for r in only_mirror + differ]
    if only_data or left:
        print("NOT FINISHED: %d file(s) still differ (see status). The server stays on the mirror." % (len(only_data) + len(left)))
        return 1
    sf = os.path.join(mirror, dm.STATE_FILE)
    os.replace(sf, os.path.join(mirror, dm.STATE_FILE + ".resolved-" + stamp))
    print("Done: the two folders are the same again. Start the server: it reads the data drive and writes both.")
    print("(Stale files were kept in %s)" % os.path.join(DATA, dm.REMOVED, stamp))
    return 0


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("status", "seed", "resync"):
        sys.exit(__doc__)
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    mirror = mirror_folder(sys.argv[2:])
    return {"status": status, "seed": seed, "resync": resync}[sys.argv[1]](mirror)


if __name__ == "__main__":
    sys.exit(main())
