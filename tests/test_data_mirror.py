"""Tests of data_mirror.py with a simulated failing drive.

    python tests/test_data_mirror.py

Each test makes two temporary folders (the "data drive" and the "mirror") and uses the module the way the server
does: its open / os / shutil in place of Python's. A failing drive is simulated by replacing the module's raw file
functions with ones that misbehave for paths on one of the two folders, in the ways seen on 2026-12-24:
  zeros      a file written "successfully" reads back as zero bytes of the right size
  refuse     opening a file fails with OSError 22
  missing    files that exist are reported as not existing
  stale      a file reads back as it was before the last write
"""
import builtins
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import data_mirror as dm  # noqa: E402

PASSED = []


class Drive:
    """Fault injection for every raw call whose path is under `root`."""

    def __init__(self, root):
        self.root, self.fault, self.old = os.path.abspath(root), None, {}

    def on(self, path):
        try:
            return os.path.abspath(os.fspath(path)).startswith(self.root + os.sep)
        except TypeError:
            return False

    def install(self):
        real = dm._Raw
        drive = self

        class Faulty:
            @staticmethod
            def open(path, mode="r", *a, **k):
                if drive.on(path) and drive.fault == "refuse":
                    raise OSError(22, "Invalid argument")
                if drive.on(path) and drive.fault == "missing" and "r" in mode:
                    raise FileNotFoundError(2, "No such file", str(path))
                if drive.on(path) and drive.fault == "zeros" and "r" in mode and "b" in mode:
                    size = os.path.getsize(path)
                    import io
                    return io.BytesIO(b"\0" * size)
                if drive.on(path) and drive.fault == "stale" and "r" in mode and "b" in mode and os.fspath(path) in drive.old:
                    import io
                    return io.BytesIO(drive.old[os.fspath(path)])
                return real.open(path, mode, *a, **k)

            @staticmethod
            def replace(a, b):
                if drive.on(b) and drive.fault == "stale" and os.path.isfile(b):
                    drive.old[os.fspath(b)] = builtins.open(b, "rb").read()
                if drive.on(b) and drive.fault == "refuse":
                    raise OSError(22, "Invalid argument")
                return real.replace(a, b)

        def passes(name, missing_value):
            def call(path, *a, **k):
                if drive.on(path) and drive.fault == "refuse":
                    raise OSError(22, "Invalid argument")
                if drive.on(path) and drive.fault == "missing":
                    if missing_value is FileNotFoundError:
                        raise FileNotFoundError(2, "No such file", str(path))
                    return missing_value
                return getattr(real, name)(path, *a, **k)
            return staticmethod(call)

        for name, missing in (("exists", False), ("isfile", False), ("isdir", False), ("getmtime", FileNotFoundError),
                              ("getsize", FileNotFoundError), ("stat", FileNotFoundError), ("listdir", FileNotFoundError),
                              ("scandir", FileNotFoundError)):
            setattr(Faulty, name, passes(name, missing))
        for name in ("remove", "rmdir", "makedirs", "walk", "utime", "rmtree"):
            setattr(Faulty, name, staticmethod(getattr(real, name)))
        dm.raw = Faulty()


class Case:
    def __init__(self, mirror=True):
        self.tmp = tempfile.mkdtemp(prefix="mirror-test-")
        self.d = os.path.join(self.tmp, "D", "data")
        self.c = os.path.join(self.tmp, "C", "mirror")
        os.makedirs(os.path.join(self.d, "players"))
        dm._mode, dm._primary, dm._mirror, dm._reason = "off", None, None, ""
        dm._written.clear()
        dm.raw = dm._Raw()
        self.drive_d, self.drive_c = Drive(os.path.join(self.tmp, "D")), Drive(os.path.join(self.tmp, "C"))
        self.mirror = mirror

    def start(self):
        return dm.configure(self.d, self.c if self.mirror else "")

    def path(self, name):
        return dm.os.path.join(self.d, name)

    def save(self, name, obj):
        """As the server saves a player: tmp, then replace."""
        p = self.path(name)
        with dm.open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(json.dumps(obj))
        dm.os.replace(p + ".tmp", p)

    def load(self, name):
        with dm.open(self.path(name), encoding="utf-8") as f:
            return json.load(f)

    def on_d(self, name):
        return builtins.open(os.path.join(self.d, name), "rb").read()

    def on_c(self, name):
        return builtins.open(os.path.join(self.c, name), "rb").read()

    def close(self):
        dm.raw = dm._Raw()
        shutil.rmtree(self.tmp, ignore_errors=True)


def test(fn):
    c = None
    try:
        c = fn()
        PASSED.append(fn.__name__)
        print("ok    " + fn.__name__ + ": " + (fn.__doc__ or "").strip().split("\n")[0])
    finally:
        if isinstance(c, Case):
            c.close()
    return fn


@test
def off_is_untouched():
    """With no mirror set, files are read and written exactly as before."""
    c = Case(mirror=False)
    assert c.start() == "off"
    c.save("players/A.json", {"n": 1})
    assert c.load("players/A.json") == {"n": 1}
    assert not os.path.exists(c.c)
    return c


@test
def normal_writes_both_reads_primary():
    """Saves, appends, renames and removals land in both folders; reads come from the data drive."""
    c = Case()
    builtins.open(os.path.join(c.d, "players", "OLD.json"), "w").write('{"old": true}')
    assert c.start() == "normal"
    assert c.on_c("players/OLD.json") == b'{"old": true}', "the start-up comparison copies what the mirror lacks"
    c.save("players/A.json", {"n": 1})
    assert c.on_d("players/A.json") == c.on_c("players/A.json") == b'{"n": 1}'
    assert not os.path.exists(os.path.join(c.c, "players", "A.json.tmp"))
    with dm.open(c.path("chat.jsonl"), "a", encoding="utf-8") as f:
        f.write('{"m": 1}\n')
    with dm.open(c.path("chat.jsonl"), "a", encoding="utf-8") as f:
        f.write('{"m": 2}\n')
    assert c.on_d("chat.jsonl") == c.on_c("chat.jsonl") and c.on_d("chat.jsonl").count(b"\n") == 2
    dm.os.makedirs(c.path("alliances"), exist_ok=True)
    dm.os.makedirs(c.path("alliances"), exist_ok=True)
    assert os.path.isdir(os.path.join(c.c, "alliances"))
    dm.os.replace(c.path("players/A.json"), c.path("players/A.removed.json"))
    assert not os.path.exists(os.path.join(c.c, "players", "A.json")) and c.on_c("players/A.removed.json") == b'{"n": 1}'
    dm.os.remove(c.path("players/A.removed.json"))
    assert not os.path.exists(os.path.join(c.c, "players", "A.removed.json")) and not os.path.exists(os.path.join(c.d, "players", "A.removed.json"))
    assert sorted(dm.os.listdir(c.path("players"))) == ["OLD.json"]
    assert dm.os.path.exists(c.path("players/OLD.json")) and not dm.os.path.exists(c.path("players/NOPE.json"))
    try:
        dm.open(c.path("players/NOPE.json"))
        raise AssertionError("a file that is nowhere must still raise FileNotFoundError")
    except FileNotFoundError:
        pass
    builtins.open(os.path.join(c.c, "players", "OLD.json"), "w").write('{"mirror": "edited by hand"}')
    assert c.load("players/OLD.json") == {"old": True}, "reads come from the data drive"
    assert dm.mode() == "normal"
    return c


@test
def zeros_after_a_save_switch_to_the_mirror():
    """2026-12-24: a save that reads back as zeros switches to the mirror, and the player's data survives."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 100})
    c.drive_d.install()
    c.drive_d.fault = "zeros"
    c.save("players/A.json", {"gold": 150})
    assert dm.mode() == "failover", dm.status()
    assert c.load("players/A.json") == {"gold": 150}, "the save itself is in the mirror"
    assert os.path.isfile(os.path.join(c.c, dm.STATE_FILE))
    c.save("players/A.json", {"gold": 200})
    assert c.on_c("players/A.json") == b'{"gold": 200}'
    assert c.on_d("players/A.json") == b'{"gold": 100}', "the data drive is left alone from the moment of the switch"
    return c


@test
def a_refused_write_switches_and_lands_in_the_mirror():
    """OSError 22 on opening a file for writing: the write goes to the mirror instead of failing."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 1})
    c.drive_d.install()
    c.drive_d.fault = "refuse"
    c.save("players/A.json", {"gold": 2})
    assert dm.mode() == "failover"
    assert c.load("players/A.json") == {"gold": 2}
    with dm.open(c.path("chat.jsonl"), "a", encoding="utf-8") as f:
        f.write("x\n")
    assert c.on_c("chat.jsonl") == b"x\n"
    return c


@test
def a_file_that_reads_back_as_zeros_later_switches():
    """A file this server wrote that later reads as zeros is taken from the mirror (the second sign-in of 21:23)."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 7})
    c.drive_d.install()
    c.drive_d.fault = "zeros"
    assert c.load("players/A.json") == {"gold": 7}
    assert dm.mode() == "failover"
    return c


@test
def a_stale_read_switches():
    """The drive hands back the file as it was before the last save: taken from the mirror."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 1})
    c.drive_d.install()
    c.drive_d.fault = "stale"
    c.save("players/A.json", {"gold": 2})
    assert c.load("players/A.json") == {"gold": 2}
    assert dm.mode() == "failover"
    return c


@test
def a_missing_file_never_becomes_a_new_empty_player():
    """"The file does not exist" from a failing drive must not look like a new player (get_or_create)."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 9, "decks": [1, 2]})
    c.drive_d.install()
    c.drive_d.fault = "missing"
    # what Store.load does: exists? then read
    assert dm.os.path.exists(c.path("players/A.json")) is True
    assert dm.mode() == "failover"
    assert c.load("players/A.json") == {"gold": 9, "decks": [1, 2]}
    assert dm.os.path.isfile(c.path("players/B.json")) is False, "a file that is nowhere is still not there"
    assert "A.json" in dm.os.listdir(c.path("players"))
    return c


@test
def a_missing_file_on_open_switches():
    """open() raising "no such file" for a file the mirror has: read from the mirror."""
    c = Case()
    c.start()
    c.save("sessions.json", {"s": 1})
    c.drive_d.install()
    c.drive_d.fault = "missing"
    assert c.load("sessions.json") == {"s": 1}
    assert dm.mode() == "failover"
    return c


@test
def a_refused_listing_switches():
    """Listing a folder fails with an error: the listing comes from the mirror."""
    c = Case()
    c.start()
    c.save("players/A.json", {})
    c.drive_d.install()
    c.drive_d.fault = "refuse"
    assert dm.os.listdir(c.path("players")) == ["A.json"]
    assert dm.os.stat(c.path("players/A.json")).st_size == 2
    assert dm.mode() == "failover"
    return c


@test
def a_failing_mirror_does_not_stop_the_server():
    """When the MIRROR fails, the server carries on with the data drive alone."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 1})
    c.drive_c.install()
    c.drive_c.fault = "refuse"
    c.save("players/A.json", {"gold": 2})
    assert dm.mode() == "primary-only", dm.status()
    assert c.load("players/A.json") == {"gold": 2}
    c.save("players/A.json", {"gold": 3})
    assert c.on_d("players/A.json") == b'{"gold": 3}'
    return c


@test
def failover_survives_a_restart_and_resync_goes_back():
    """After a restart the server stays on the mirror; resync copies the changes back and the next start is normal."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 1})
    c.save("players/GONE.json", {"x": 1})
    c.drive_d.install()
    c.drive_d.fault = "zeros"
    c.save("players/A.json", {"gold": 2})
    assert dm.mode() == "failover"
    c.save("players/NEW.json", {"new": True})
    dm.os.remove(c.path("players/GONE.json"))
    # "restart": the drive is healthy again, the module starts fresh
    dm.raw = dm._Raw()
    dm._mode, dm._primary, dm._mirror = "off", None, None
    assert c.start() == "failover", "the state file keeps the server on the mirror"
    assert c.load("players/A.json") == {"gold": 2}
    c.save("players/A.json", {"gold": 3})
    assert c.on_d("players/A.json") == b'{"gold": 1}', "stale, untouched"
    # the tool, as the owner runs it with the server stopped
    env = dict(os.environ)
    server = os.path.join(c.tmp, "D")
    os.makedirs(os.path.join(server, "maintenance"))
    shutil.copy(os.path.join(os.path.dirname(HERE), "maintenance", "mirror.py"), os.path.join(server, "maintenance"))
    shutil.copy(os.path.join(os.path.dirname(HERE), "data_mirror.py"), server)
    out = subprocess.run([sys.executable, os.path.join(server, "maintenance", "mirror.py"), "resync", c.c], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stdout + out.stderr
    assert c.on_d("players/A.json") == b'{"gold": 3}' and c.on_d("players/NEW.json") == b'{"new": true}'
    assert not os.path.exists(os.path.join(c.d, "players", "GONE.json")), "removed while on the mirror: moved aside"
    kept = [os.path.join(r, n) for r, _, ns in os.walk(os.path.join(c.d, dm.REMOVED)) for n in ns]
    assert any(k.endswith("GONE.json") for k in kept) and any(k.endswith("A.json") for k in kept), kept
    assert not os.path.exists(os.path.join(c.c, dm.STATE_FILE))
    dm._mode, dm._primary, dm._mirror = "off", None, None
    assert c.start() == "normal"
    assert not os.path.exists(os.path.join(c.c, dm.REMOVED)), "the set-aside folder is not mirrored"
    return c


@test
def a_damaged_file_at_start_is_not_copied_over_a_good_mirror():
    """Start-up: a zeroed data file with a sound mirror copy means failover, never a zeroed mirror."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 5})
    builtins.open(os.path.join(c.c, "players", "EXTRA.json"), "w").write("{}")
    builtins.open(os.path.join(c.d, "players", "A.json"), "wb").write(b"\0" * 12)
    os.utime(os.path.join(c.d, "players", "A.json"), (1, 1))
    dm._mode, dm._primary, dm._mirror = "off", None, None
    assert c.start() == "failover"
    assert c.on_c("players/A.json") == b'{"gold": 5}'
    assert c.load("players/A.json") == {"gold": 5}
    return c


@test
def mirror_extras_are_moved_aside_at_start():
    """A mirror file the data folder does not have is moved aside at start, not deleted and not a false alarm."""
    c = Case()
    c.start()
    c.save("players/A.json", {"gold": 5})
    builtins.open(os.path.join(c.c, "players", "EXTRA.json"), "w").write("{}")
    dm._mode, dm._primary, dm._mirror = "off", None, None
    assert c.start() == "normal"
    assert not os.path.exists(os.path.join(c.c, "players", "EXTRA.json"))
    kept = [n for _, _, ns in os.walk(os.path.join(c.c, dm.ASIDE)) for n in ns]
    assert kept == ["EXTRA.json"], kept
    assert dm.os.path.exists(c.path("players/EXTRA.json")) is False and dm.mode() == "normal"
    return c


@test
def excluded_and_outside_paths_pass_through():
    """The code browser's folder and paths outside the data folder are not mirrored."""
    c = Case()
    c.start()
    dm.os.makedirs(c.path("code"), exist_ok=True)
    with dm.open(c.path("code/x.json"), "w") as f:
        f.write("{}")
    assert not os.path.exists(os.path.join(c.c, "code"))
    outside = os.path.join(c.tmp, "D", "logs")
    dm.os.makedirs(outside)
    with dm.open(os.path.join(outside, "server.log"), "a") as f:
        f.write("x")
    assert dm.os.path.getsize(os.path.join(outside, "server.log")) == 1 and dm.mode() == "normal"
    return c


@test
def many_threads_no_false_alarm():
    """Eight threads saving, loading, listing and removing for a while: no false switch, both folders identical."""
    c = Case()
    c.start()
    errors = []

    def work(i):
        try:
            for n in range(150):
                name = "players/P%d.json" % i              # as in the server: one writer per file at a time
                other = "players/P%d.json" % ((i + 1) % 8)  # ... read by others while it is being replaced or removed
                c.save(name, {"i": i, "n": n, "pad": "x" * (n % 50)})
                assert c.load(name)["n"] == n
                try:
                    c.load(other)
                except (FileNotFoundError, PermissionError):
                    pass
                dm.os.path.exists(c.path(other))
                dm.os.listdir(c.path("players"))
                if n % 25 == 0:
                    try:
                        dm.os.remove(c.path(name))
                    except (FileNotFoundError, PermissionError):
                        pass
                with dm.open(c.path("chat.jsonl"), "a", encoding="utf-8") as f:
                    f.write("%d %d\n" % (i, n))
        except Exception as e:      # noqa: BLE001
            errors.append(repr(e))
    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors[:3]
    assert dm.mode() == "normal", dm.status()
    for name in os.listdir(os.path.join(c.d, "players")):
        if not name.endswith(".tmp"):
            assert c.on_d("players/" + name) == c.on_c("players/" + name), name
    assert c.on_d("chat.jsonl") == c.on_c("chat.jsonl") and c.on_d("chat.jsonl").count(b"\n") == 8 * 150
    return c


if __name__ == "__main__":
    print("\n%d tests passed" % len(PASSED))
