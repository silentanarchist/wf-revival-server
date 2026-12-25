"""A second copy of the server's data on another drive, used when the first drive fails.

Why (2026-12-24): the drive holding the server stopped taking writes without Windows noticing. Files the server
saved came out the right size but filled with zeros, others could not be opened, some "did not exist"; every
sign-in read a player's good save and wrote an empty one over it. With this module the data folder is kept twice:

  primary   the server's own data folder (D:\\...\\data)
  mirror    a folder on another drive, set as "dataMirror" in revival-settings.json (for example C:\\WarpforgeRevival-mirror)

Normal running: everything is READ from the primary and WRITTEN to both. Each write is checked: the file is read
back from both drives and compared.
The first sign that the primary is failing switches the whole server to the mirror ("failover"):
  - the primary refuses an operation (any error other than "no such file" / "busy");
  - a file just written does not read back as written (zeros, short, different from the mirror's copy);
  - a file this server wrote earlier no longer reads back as it was written;
  - the primary says a file does not exist while the mirror has it.
In failover everything is read from and written to the mirror only; the primary is left alone. The switch is
recorded in the mirror folder (_mirror-state.json), so a restart stays on the mirror. Going back is a deliberate
step with the server stopped: maintenance/mirror.py resync copies what changed back to the primary and checks it.
If the MIRROR fails instead, the server carries on with the primary alone and says so in the log.

How it is wired in: playfab_emu.py and photon_emu.py use this module's open, os and shutil in place of Python's.
Paths outside the data folder, and the excluded sub-folders, pass straight through to Python's own functions, as
does everything while no mirror is set ("off"). Nothing else in the server changes.

Not covered: the program files, logs, game content and settings live on the primary drive only.
"""
import builtins
import hashlib
import io
import json
import logging
import os as _os
import shutil as _shutil
import threading
import time

log = logging.getLogger("warpforge.mirror")

STATE_FILE = "_mirror-state.json"
ASIDE = "_not-on-primary"               # mirror files the primary does not have (moved here at start, never deleted)
REMOVED = "_removed-while-on-mirror"    # in the data folder: what maintenance/mirror.py resync replaced (kept, never mirrored)
DEFAULT_EXCLUDE = ("code", "code-data", "code-data.zip")       # the code browser's index: large, rebuilt from the repository

_lock = threading.RLock()               # one change to the two folders at a time; also guards the mode
_primary = None                         # the data folder, absolute
_mirror = None                          # the mirror folder, absolute
_exclude = DEFAULT_EXCLUDE
_mode = "off"                           # off | normal | failover | primary-only (the mirror failed)
_reason = ""
_written = {}                           # relative path (lower case) -> sha1 of what this process last wrote there
_notify = [None]                        # called with (mode, reason) on a switch; set by the server


# ---------------------------------------------------------------- the raw file system (tests replace these)
class _Raw:
    open = staticmethod(builtins.open)
    replace = staticmethod(_os.replace)
    remove = staticmethod(_os.remove)
    rmdir = staticmethod(_os.rmdir)
    makedirs = staticmethod(_os.makedirs)
    listdir = staticmethod(_os.listdir)
    scandir = staticmethod(_os.scandir)
    walk = staticmethod(_os.walk)
    stat = staticmethod(_os.stat)
    utime = staticmethod(_os.utime)
    exists = staticmethod(_os.path.exists)
    isfile = staticmethod(_os.path.isfile)
    isdir = staticmethod(_os.path.isdir)
    getmtime = staticmethod(_os.path.getmtime)
    getsize = staticmethod(_os.path.getsize)
    rmtree = staticmethod(_shutil.rmtree)


raw = _Raw()


def _is_primary_path(path):
    return _primary is not None and _norm(path).startswith(_norm(_primary) + _os.sep)


def _norm(path):
    return _os.path.normcase(_os.path.abspath(_os.fspath(path)))


def _rel(path):
    """The path inside the data folder ("players\\\\X.json"), or None when it is not mirrored data."""
    if _mode == "off" or path is None or isinstance(path, int):
        return None
    try:
        full = _norm(path)
    except TypeError:
        return None
    for root in (_primary, _mirror):
        base = _norm(root)
        if full == base:
            return ""
        if full.startswith(base + _os.sep):
            rel = _os.path.relpath(_os.path.abspath(_os.fspath(path)), root)
            first = rel.replace("\\", "/").split("/", 1)[0].lower()
            if first in _exclude or first in (STATE_FILE, ASIDE.lower(), REMOVED):
                return None
            return rel
    return None


def _p(rel):
    return _os.path.join(_primary, rel) if rel else _primary


def _m(rel):
    return _os.path.join(_mirror, rel) if rel else _mirror


def _key(rel):
    return rel.replace("\\", "/").lower()


def _read(path):
    with raw.open(path, "rb") as f:
        return f.read()


def _zeros(data):
    return len(data) > 0 and data.count(b"\0") == len(data)


def _quiet(e):
    """Errors that do not mean a failing drive: the file is not there, or Windows has it busy for an instant."""
    return isinstance(e, (FileNotFoundError, NotADirectoryError, PermissionError, FileExistsError, IsADirectoryError))


# ---------------------------------------------------------------- mode
def mode():
    return _mode


def status():
    return {"mode": _mode, "reason": _reason, "primary": _primary, "mirror": _mirror}


def _save_state():
    try:
        tmp = _os.path.join(_mirror, STATE_FILE + ".tmp")
        with raw.open(tmp, "w", encoding="utf-8") as f:
            json.dump({"mode": _mode, "reason": _reason, "since": time.strftime("%Y-%m-%dT%H:%M:%S"), "primary": _primary}, f)
        raw.replace(tmp, _os.path.join(_mirror, STATE_FILE))
    except OSError as e:
        log.error("data mirror: could not record the switch in the mirror folder (%s)", e)


def _fail(reason):
    """The primary is failing: from now on everything uses the mirror."""
    global _mode, _reason
    with _lock:
        if _mode != "normal":
            return _mode == "failover"
        _mode, _reason = "failover", reason
        _save_state()
    log.error("DATA MIRROR: THE DATA DRIVE IS FAILING (%s). The server now reads and writes the mirror (%s) only. "
              "When the drive is fixed: stop the server and run maintenance/mirror.py resync.", reason, _mirror)
    _tell()
    return True


def _degrade(reason):
    """The mirror is failing: carry on with the primary alone."""
    global _mode, _reason
    with _lock:
        if _mode != "normal":
            return
        _mode, _reason = "primary-only", reason
    log.error("DATA MIRROR: the mirror folder is failing (%s). The server carries on with the data drive alone; "
              "nothing is being copied to %s until the server is restarted.", reason, _mirror)
    _tell()


def _tell():
    try:
        if _notify[0]:
            _notify[0](_mode, _reason)
    except Exception:
        log.exception("data mirror: the notice could not be sent")


def configure(primary, mirror, exclude=None):
    """Called by the server at start (and at each reload): mirror is the second folder, or empty for none."""
    global _primary, _mirror, _exclude, _mode, _reason
    with _lock:
        primary = _os.path.abspath(primary)
        mirror = _os.path.abspath(mirror) if mirror else None
        if _mode != "off" and primary == _primary and mirror == _mirror:
            return _mode                                    # a reload of the server's code: nothing changes
        if _mode in ("failover", "primary-only") and mirror != _mirror:
            log.error("data mirror: the setting changed while running on %s; it is taken at the next start", _mode)
            return _mode
        if not mirror:
            _primary, _mirror, _mode, _reason = primary, None, "off", ""
            return _mode
        if _norm(mirror) == _norm(primary) or _norm(mirror).startswith(_norm(primary) + _os.sep) \
                or _norm(primary).startswith(_norm(mirror) + _os.sep):
            log.error("data mirror: %s is not a separate folder from the data folder; no mirror is used", mirror)
            _primary, _mirror, _mode, _reason = primary, None, "off", ""
            return _mode
        _exclude = tuple(x.lower() for x in (exclude if exclude is not None else DEFAULT_EXCLUDE))
        try:
            raw.makedirs(mirror, exist_ok=True)
            state = {}
            sf = _os.path.join(mirror, STATE_FILE)
            if raw.isfile(sf):
                state = json.loads(_read(sf).decode("utf-8"))
        except (OSError, ValueError) as e:
            log.error("data mirror: the mirror folder %s cannot be used (%s); no mirror is used", mirror, e)
            _primary, _mirror, _mode, _reason = primary, None, "off", ""
            return _mode
        _primary, _mirror = primary, mirror
        _written.clear()
        if state.get("mode") == "failover":
            _mode, _reason = "failover", str(state.get("reason") or "")
            log.error("DATA MIRROR: still running from the mirror %s (since %s: %s). When the data drive is fixed, stop "
                      "the server and run maintenance/mirror.py resync.", mirror, state.get("since"), _reason)
            return _mode
        _mode, _reason = "normal", ""
        try:
            n = reconcile()
            log.info("data mirror: on. Data is read from %s and written there and to %s (%d file(s) brought up to date at start)",
                     primary, mirror, n)
        except Exception:
            log.exception("data mirror: the start-up comparison of the two folders failed")
        return _mode


# ---------------------------------------------------------------- start-up comparison
def sound(path, data):
    """False for a file that is damaged on the face of it (only zero bytes, or a .json that is not JSON)."""
    if _zeros(data):
        return False
    if _os.fspath(path).lower().endswith(".json") and data.strip():
        try:
            json.loads(data.decode("utf-8"))
        except ValueError:
            return False
    return True


def _same_stamp(a, b):
    try:
        sa, sb = raw.stat(a), raw.stat(b)
    except OSError:
        return False
    return sa.st_size == sb.st_size and abs(sa.st_mtime - sb.st_mtime) < 2.0


def _copy(src, dst, data=None):
    """dst becomes a checked copy of src, with src's time."""
    if data is None:
        data = _read(src)
    raw.makedirs(_os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".mirror-tmp"
    with raw.open(tmp, "wb") as f:
        f.write(data)
    if _read(tmp) != data:
        raise OSError("the copy did not read back the same")
    raw.replace(tmp, dst)
    try:
        st = raw.stat(src)
        raw.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        pass
    return data


def reconcile():
    """Normal mode, at start: makes the mirror match the primary. Returns how many files were copied.

    A primary file that is damaged on the face of it is never copied over a sound mirror copy: that is a failing
    primary, and the server switches to the mirror instead. Mirror files the primary does not have are moved aside
    inside the mirror (never deleted), so that "the mirror has it and the primary does not" always means trouble.
    """
    copied = 0
    seen = set()
    for root, dirs, names in raw.walk(_primary):
        rel_root = _os.path.relpath(root, _primary)
        rel_root = "" if rel_root == "." else rel_root
        if not rel_root:
            dirs[:] = [d for d in dirs if d.lower() not in _exclude and d != REMOVED]
            names = [n for n in names if n.lower() not in _exclude]
        dirs.sort()
        try:
            raw.makedirs(_os.path.join(_mirror, rel_root), exist_ok=True)
        except OSError as e:
            _degrade("cannot make %s: %s" % (rel_root, e))
            return copied
        for name in names:
            rel = _os.path.join(rel_root, name)
            seen.add(_key(rel))
            p, m = _p(rel), _m(rel)
            if _same_stamp(p, m):
                continue
            try:
                data = _read(p)
            except OSError as e:
                if raw.isfile(m):
                    _fail("at start, %s could not be read from the data drive (%s)" % (rel, e))
                    return copied
                continue
            had = None
            if raw.isfile(m):
                try:
                    had = _read(m)
                except OSError as e:
                    _degrade("cannot read %s: %s" % (rel, e))
                    return copied
                if had == data:
                    try:
                        st = raw.stat(p)
                        raw.utime(m, (st.st_atime, st.st_mtime))
                    except OSError:
                        pass
                    continue
                if not sound(p, data) and sound(m, had):
                    _fail("at start, %s on the data drive is damaged while the mirror's copy is sound" % rel)
                    return copied
            try:
                _copy(p, m, data)
                copied += 1
            except OSError as e:
                _degrade("cannot write %s: %s" % (rel, e))
                return copied
    # mirror files the primary does not have
    aside_root = _os.path.join(_mirror, ASIDE, time.strftime("%Y%m%d-%H%M%S"))
    moved = 0
    for root, dirs, names in raw.walk(_mirror):
        rel_root = _os.path.relpath(root, _mirror)
        rel_root = "" if rel_root == "." else rel_root
        if not rel_root:
            dirs[:] = [d for d in dirs if d.lower() not in _exclude and d != ASIDE]
            names = [n for n in names if n != STATE_FILE and not n.startswith(STATE_FILE)]
        for name in names:
            rel = _os.path.join(rel_root, name)
            if _key(rel) in seen:
                continue
            try:
                raw.makedirs(_os.path.join(aside_root, rel_root), exist_ok=True)
                raw.replace(_m(rel), _os.path.join(aside_root, rel))
                moved += 1
            except OSError as e:
                _degrade("cannot move %s aside: %s" % (rel, e))
                return copied
    if moved:
        log.warning("data mirror: %d file(s) the data folder does not have were moved to %s", moved, aside_root)
    return copied


# ---------------------------------------------------------------- checks after a write
def _settle(rel):
    """After a whole-file write to both folders: both must read back the same. Records what was written."""
    p, m = _p(rel), _m(rel)
    try:
        pd = _read(p)
    except OSError as e:
        if _quiet(e) and not raw.exists(m):
            return
        _fail("%s could not be read back after it was written (%s)" % (rel, e))
        return
    try:
        md = _read(m)
    except OSError as e:
        _degrade("%s could not be read back after it was written (%s)" % (rel, e))
        _written[_key(rel)] = hashlib.sha1(pd).digest()
        return
    if pd == md:
        _written[_key(rel)] = hashlib.sha1(pd).digest()
        try:
            st = raw.stat(p)
            raw.utime(m, (st.st_atime, st.st_mtime))
        except OSError:
            pass
        return
    # they differ: which one is wrong?
    if _zeros(pd) or len(pd) < len(md) or not sound(p, pd):
        _fail("%s did not read back from the data drive as it was written" % rel)
    elif _zeros(md) or len(md) < len(pd) or not sound(m, md):
        _degrade("%s did not read back from the mirror as it was written" % rel)
        _written[_key(rel)] = hashlib.sha1(pd).digest()
    else:
        _fail("%s reads back differently from the two drives" % rel)


def _settle_append(rel, added):
    """After an append to both folders: same size, and the same last bytes."""
    p, m = _p(rel), _m(rel)
    try:
        ps, ms = raw.getsize(p), raw.getsize(m)
        n = min(max(added, 1), 4096, ps, ms)
        with raw.open(p, "rb") as f:
            f.seek(ps - n)
            pt = f.read()
        with raw.open(m, "rb") as f:
            f.seek(ms - n)
            mt = f.read()
    except OSError as e:
        if _quiet(e):
            return
        _fail("%s could not be checked after a line was added (%s)" % (rel, e))
        return
    _written.pop(_key(rel), None)                   # a file that grows is not compared with an earlier whole copy
    if pt == mt and ps == ms:
        return
    if _zeros(pt) or ps < ms:
        _fail("%s on the data drive does not hold the line just added" % rel)
    elif _zeros(mt) or ms < ps:
        # the mirror is behind (for example it was seeded while the server ran): bring it level
        try:
            _copy(p, m)
        except OSError as e:
            _degrade("%s could not be brought level (%s)" % (rel, e))
    else:
        _fail("%s ends differently on the two drives" % rel)


# ---------------------------------------------------------------- reading
def _read_checked(rel):
    """The file's bytes, from the primary when it can be trusted, otherwise from the mirror (after switching)."""
    p, m = _p(rel), _m(rel)
    try:
        data = _read(p)
    except FileNotFoundError:
        with _lock:                                 # a change to both folders may be half done: look again under the lock
            if _mode == "normal" and not raw.exists(p) and raw.isfile(m):
                _fail("%s is missing on the data drive but the mirror has it" % rel)
        if _mode == "failover":
            return _read(m)
        raise
    except OSError as e:
        if _quiet(e):
            raise
        if _fail("%s could not be read (%s)" % (rel, e)):
            return _read(m)
        raise
    want = _written.get(_key(rel))
    if (want is not None and hashlib.sha1(data).digest() != want) or _zeros(data):
        with _lock:
            if _mode != "normal":
                return _read(m) if _mode == "failover" else data
            want = _written.get(_key(rel))
            try:
                data = _read(p)                     # again, under the lock: another request may just have saved it
            except OSError:
                data = b""
            if (want is not None and hashlib.sha1(data).digest() != want) or _zeros(data) or not data:
                try:
                    other = _read(m)
                except OSError:
                    other = None
                if other is not None and other != data and sound(m, other):
                    _fail("%s no longer reads back from the data drive as it was written" % rel)
                    return other
    return data


class _Tee:
    """A file being written in both folders at once."""

    def __init__(self, rel, mode, args, kwargs):
        self.rel, self.mode, self.closed, self.added = rel, mode, False, 0
        self.pending, self.held = [], 0
        self.name = _p(rel)
        self.append = "a" in mode
        self.p = self.m = None
        try:
            self.p = raw.open(_p(rel), mode, *args, **kwargs)
        except OSError as e:
            if _quiet(e):
                raise
            if not _fail("%s could not be opened for writing (%s)" % (rel, e)):
                raise
        try:
            if self.append and not raw.isfile(_m(rel)) and raw.isfile(_p(rel)) and self.p is not None:
                _copy(_p(rel), _m(rel))             # first line added since the mirror was made: start from a full copy
            self.m = raw.open(_m(rel), mode, *args, **kwargs)
        except OSError as e:
            if self.p is None:
                raise
            _degrade("%s could not be opened for writing (%s)" % (rel, e))

    def write(self, data):
        if self.append:
            # Lines added by several requests must land in the same order in both folders, so they are held here and
            # written to both in one step (flush / close), not one folder at a time.
            self.pending.append(data)
            self.held += len(data)
            if self.held >= 65536:
                self.flush()
            return len(data)
        return self._write_both(data)

    def _write_both(self, data):
        n = len(data)
        if self.p is not None:
            try:
                n = self.p.write(data)
            except OSError as e:
                self._drop_primary("%s could not be written (%s)" % (self.rel, e))
        if self.m is not None:
            try:
                n = self.m.write(data)
            except OSError as e:
                self._drop_mirror("%s could not be written (%s)" % (self.rel, e))
        self.added += len(data)
        return n

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        with _lock:
            if self.pending:
                chunks, self.pending, self.held = self.pending, [], 0
                for data in chunks:
                    self._write_both(data)
            for f in (self.p, self.m):
                if f is not None:
                    try:
                        f.flush()
                    except OSError:
                        pass

    def _drop_primary(self, why):
        try:
            self.p.close()
        except OSError:
            pass
        self.p = None
        if self.m is None or not _fail(why):
            raise OSError(why)

    def _drop_mirror(self, why):
        try:
            self.m.close()
        except OSError:
            pass
        self.m = None
        if self.p is None:
            raise OSError(why)
        _degrade(why)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.pending:
            self.flush()
        both = self.p is not None and self.m is not None
        if self.p is not None:
            try:
                self.p.close()
            except OSError as e:
                both = False
                if not (self.m is not None and _fail("%s could not be closed (%s)" % (self.rel, e))):
                    if self.m is not None:
                        self.m.close()
                    raise
        if self.m is not None:
            try:
                self.m.close()
            except OSError as e:
                both = False
                _degrade("%s could not be closed (%s)" % (self.rel, e))
        if both and _mode == "normal":
            with _lock:
                if _mode == "normal":
                    if self.append:
                        _settle_append(self.rel, self.added)
                    else:
                        _settle(self.rel)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def open(file, mode="r", *args, **kwargs):          # noqa: A001 - stands in for the builtin in the server's modules
    rel = _rel(file) if _mode != "off" else None
    if not rel:
        return raw.open(file, mode, *args, **kwargs)
    if _mode == "failover":
        return raw.open(_m(rel), mode, *args, **kwargs)
    if _mode == "primary-only" or "+" in mode:
        return raw.open(_p(rel), mode, *args, **kwargs)
    if "r" in mode:
        data = _read_checked(rel)
        if "b" in mode:
            return io.BytesIO(data)
        names = ("buffering", "encoding", "errors", "newline")
        opts = dict(zip(names, args))
        opts.update({k: v for k, v in kwargs.items() if k in names})
        return io.TextIOWrapper(io.BytesIO(data), encoding=opts.get("encoding"), errors=opts.get("errors"), newline=opts.get("newline"))
    with _lock:                                     # opening creates the file in both folders: one step for readers
        if _mode != "normal":
            return open(file, mode, *args, **kwargs)
        return _Tee(rel, mode, args, kwargs)


# ---------------------------------------------------------------- the os / os.path / shutil stand-ins
def _look(fn_name, path, missing, *args, **kwargs):
    """A question about one path (exists, size, listing, ...). `missing`: what "not there" looks like as an answer,
    or the exception class it raises."""
    fn = getattr(raw, fn_name)
    rel = _rel(path) if _mode != "off" else None
    if rel is None:
        return fn(path, *args, **kwargs)
    if _mode == "failover":
        return fn(_m(rel), *args, **kwargs)
    if _mode == "primary-only":
        return fn(_p(rel), *args, **kwargs)
    try:
        answer = fn(_p(rel), *args, **kwargs)
        if missing is not False or answer:
            return answer
        gone = None                                 # exists / isfile / isdir said False
    except OSError as e:
        if not _quiet(e):
            if _fail("%s: %s" % (rel or "the data folder", e)):
                return fn(_m(rel), *args, **kwargs)
            raise
        if not isinstance(e, (FileNotFoundError, NotADirectoryError)):
            raise
        gone = e
    # the primary says it is not there: true only if the mirror agrees
    with _lock:
        if _mode == "normal" and raw.exists(_m(rel)) and not raw.exists(_p(rel)):
            _fail("%s is missing on the data drive but the mirror has it" % (rel or "the data folder"))
    if _mode == "failover":
        return fn(_m(rel), *args, **kwargs)
    if gone is not None:
        raise gone
    return False


def _both(rel, action, what):
    """A change (remove, make a folder, ...) done in both folders. action(root path) does it in one."""
    if _mode == "failover":
        return action(_m(rel))
    if _mode == "primary-only":
        return action(_p(rel))
    with _lock:
        if _mode != "normal":
            return _both(rel, action, what)
        try:
            result = action(_p(rel))
        except OSError as e:
            if _quiet(e):
                raise                               # the caller's business (and nothing was done to the mirror)
            if _fail("%s %s: %s" % (what, rel, e)):
                return action(_m(rel))
            raise
        try:
            action(_m(rel))
        except FileNotFoundError:
            pass
        except OSError as e:
            if not isinstance(e, FileExistsError):
                _degrade("%s %s: %s" % (what, rel, e))
        return result


def _replace(src, dst):
    rs, rd = _rel(src), _rel(dst)
    if rs is None and rd is None:
        return raw.replace(src, dst)
    if _mode == "failover":
        return raw.replace(_m(rs) if rs is not None else src, _m(rd) if rd is not None else dst)
    if _mode == "primary-only":
        return raw.replace(_p(rs) if rs is not None else src, _p(rd) if rd is not None else dst)
    with _lock:
        if _mode != "normal":
            return _replace(src, dst)
        ps = _p(rs) if rs is not None else src
        pd = _p(rd) if rd is not None else dst
        try:
            raw.replace(ps, pd)
        except OSError as e:
            if _quiet(e):
                raise                               # busy or not there: the caller retries or reports, mirror untouched
            if not _fail("%s could not be put in place (%s)" % (rd if rd is not None else rs, e)):
                raise
            return raw.replace(_m(rs) if rs is not None else src, _m(rd) if rd is not None else dst)
        try:
            if rd is None:                          # moved out of the data folder
                if raw.exists(_m(rs)):
                    raw.remove(_m(rs))
            elif rs is not None and raw.exists(_m(rs)):
                raw.makedirs(_os.path.dirname(_m(rd)), exist_ok=True)
                raw.replace(_m(rs), _m(rd))
            else:                                   # came from outside, or the mirror never had the source
                _copy(pd, _m(rd))
        except OSError as e:
            _degrade("%s could not be put in place (%s)" % (rd if rd is not None else rs, e))
            return
        if rs is not None:
            _written.pop(_key(rs), None)
        if rd is not None and raw.isfile(pd):
            _settle(rd)


def _remove(path):
    rel = _rel(path)
    if rel is None:
        return raw.remove(path)
    if _mode in ("failover", "primary-only"):
        return raw.remove(_m(rel) if _mode == "failover" else _p(rel))
    with _lock:
        if _mode != "normal":
            return _remove(path)
        _written.pop(_key(rel), None)
        try:
            raw.remove(_p(rel))
        except OSError as e:
            if _quiet(e):
                if isinstance(e, FileNotFoundError) and raw.exists(_m(rel)) and not raw.exists(_p(rel)):
                    if _fail("%s is missing on the data drive but the mirror has it" % rel):
                        return raw.remove(_m(rel))
                raise
            if _fail("%s could not be removed (%s)" % (rel, e)):
                return raw.remove(_m(rel))
            raise
        try:
            raw.remove(_m(rel))
        except FileNotFoundError:
            pass
        except OSError as e:
            _degrade("%s could not be removed (%s)" % (rel, e))


def _rmtree(path, ignore_errors=False, **kwargs):
    rel = _rel(path)
    if rel is None:
        return raw.rmtree(path, ignore_errors=ignore_errors, **kwargs)
    for k in [k for k in list(_written) if k == _key(rel) or k.startswith(_key(rel) + "/")]:
        _written.pop(k, None)
    return _both(rel, lambda p: raw.rmtree(p, ignore_errors=ignore_errors, **kwargs), "could not remove the folder")


def _copyfile(src, dst, **kwargs):
    with open(src, "rb") as f:
        data = f.read()
    with open(dst, "wb") as f:
        f.write(data)
    return dst


def _makedirs(path, *args, **kwargs):
    rel = _rel(path)
    if rel is None:
        return raw.makedirs(path, *args, **kwargs)
    first = [True]

    def make(p):
        if first[0]:
            first[0] = False
            return raw.makedirs(p, *args, **kwargs)
        return raw.makedirs(p, exist_ok=True)       # the mirror: fine if it is there already
    return _both(rel, make, "could not make the folder")


def _rmdir(path):
    rel = _rel(path)
    if rel is None:
        return raw.rmdir(path)
    return _both(rel, raw.rmdir, "could not remove the folder")


def _walk(top, *args, **kwargs):
    rel = _rel(top)
    if rel is None:
        return raw.walk(top, *args, **kwargs)
    _look("stat", top, FileNotFoundError)           # switches first if the primary cannot be asked
    return raw.walk(_m(rel) if _mode == "failover" else _p(rel), *args, **kwargs)


class _PathProxy:
    def __getattr__(self, name):
        return getattr(_os.path, name)

    @staticmethod
    def exists(path):
        return _look("exists", path, False)

    @staticmethod
    def isfile(path):
        return _look("isfile", path, False)

    @staticmethod
    def isdir(path):
        return _look("isdir", path, False)

    @staticmethod
    def getmtime(path):
        return _look("getmtime", path, FileNotFoundError)

    @staticmethod
    def getsize(path):
        return _look("getsize", path, FileNotFoundError)


class _OsProxy:
    path = _PathProxy()

    def __getattr__(self, name):
        return getattr(_os, name)

    replace = staticmethod(_replace)
    remove = staticmethod(_remove)
    unlink = staticmethod(_remove)
    makedirs = staticmethod(_makedirs)
    rmdir = staticmethod(_rmdir)
    walk = staticmethod(_walk)

    @staticmethod
    def stat(path, *args, **kwargs):
        return _look("stat", path, FileNotFoundError, *args, **kwargs)

    @staticmethod
    def listdir(path="."):
        return _look("listdir", path, FileNotFoundError)

    @staticmethod
    def scandir(path="."):
        return _look("scandir", path, FileNotFoundError)


class _ShutilProxy:
    def __getattr__(self, name):
        return getattr(_shutil, name)

    rmtree = staticmethod(_rmtree)
    copyfile = staticmethod(_copyfile)


os = _OsProxy()
shutil = _ShutilProxy()
