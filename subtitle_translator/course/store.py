"""Single-writer SQLite project. All revisions are local and addressable by hash."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..config import subtitle_settings as configuration
from .catalog import candidates, digest, encode, lexicon, load_sources, packets

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY, time TEXT DEFAULT CURRENT_TIMESTAMP,
    actor TEXT, action TEXT, job TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS job_history ON revisions(job,action,id);
CREATE TABLE IF NOT EXISTS jobs (
    key TEXT PRIMARY KEY, lecture INTEGER, first INTEGER, last INTEGER,
    active INTEGER, packet TEXT, status TEXT, draft TEXT, faults TEXT DEFAULT '[]',
    locked INTEGER DEFAULT 0, checksum TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS current_job ON jobs(lecture, first) WHERE active=1;
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY, time TEXT DEFAULT CURRENT_TIMESTAMP,
    job TEXT, stage TEXT, model TEXT, fingerprint TEXT, status TEXT,
    seconds REAL, usage TEXT, response TEXT, checksum TEXT);
CREATE INDEX IF NOT EXISTS responses ON calls(fingerprint,status);
CREATE TABLE IF NOT EXISTS releases (
    lecture INTEGER, hash TEXT PRIMARY KEY, path TEXT, time TEXT DEFAULT CURRENT_TIMESTAMP);
"""


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def project(root, create=False, readonly=False):
    root = Path(root)
    path = root / "course.db"
    if not create and not path.is_file():
        raise ValueError("Run init first")
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN")
            yield db
        finally:
            db.close()
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or (
        os.name != "nt" and path.exists() and path.stat().st_uid != os.geteuid()
    ):
        raise PermissionError("Only the owner can update this project")
    with (root / ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise RuntimeError("Another course command is running") from None
        db = sqlite3.connect(path)
        path.chmod(0o600)
        db.row_factory = sqlite3.Row
        try:
            db.executescript(SCHEMA)
            yield db
        finally:
            db.close()


def setting(db, name):
    row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    if row is None:
        raise ValueError("Missing project setting: " + name)
    return json.loads(row[0])


def log(db, action, actor, data, key=None):
    db.execute(
        "INSERT INTO revisions(actor,action,job,data) VALUES (?,?,?,?)",
        (actor, action, key, encode(data)),
    )


def imported_cues(db, key):
    row = db.execute(
        "SELECT data FROM revisions WHERE job=? AND action='imported' ORDER BY id LIMIT 1", (key,)
    ).fetchone()
    if row:
        data = json.loads(row["data"])
        if digest([key, data["cues"]]) != data["checksum"]:
            raise ValueError("Damaged imported subtitle checkpoint")
        return data["cues"]


def active(db, lecture=None):
    return db.execute(
        """SELECT * FROM jobs WHERE active=1 AND (? IS NULL OR lecture=?)
                         ORDER BY lecture,first""",
        (lecture, lecture),
    ).fetchall()


def limits(config):
    return {
        name: getattr(config, name)
        for name in ("max_chars_per_line", "max_lines_per_cue", "max_cps", "wrap_policy")
    }


def index(db, source, terms, options, actor, *, preview=False, allow_locked=False):
    from .workflow import VERSION

    if options["size"] < 1 or options["size"] > 100:
        raise ValueError("Pack size must be 1–100")
    cfg = configuration()
    options = {**options, "limits": limits(cfg), "version": VERSION}
    names = lexicon(terms)
    source = Path(source).resolve()
    lectures = load_sources(source)
    manifest, pending = [], []
    for n, path, cues in lectures:
        manifest.append(
            {
                "lecture": n,
                "file": path.name,
                "count": len(cues),
                "hash": digest([vars(c) for c in cues]),
            }
        )
        for packet in packets(n, path, cues, terms, names, cfg, options["size"]):
            key = digest([options, packet])
            pending.append(
                (key, n, packet["cues"][0]["index"], packet["cues"][-1]["index"], encode(packet))
            )
    keys = {p[0] for p in pending}
    old = {row["key"]: row for row in active(db)}
    changed = [old[k] for k in old.keys() - keys]
    impact = {
        "lectures": len(lectures),
        "cues": sum(x["count"] for x in manifest),
        "packets": len(keys),
        "reused": len(keys & old.keys()),
        "changed": len(changed),
        "new": len(keys - old.keys()),
        "locked": sum(r["locked"] for r in changed),
        "affected": sorted((r["lecture"], r["first"], r["last"]) for r in changed),
    }
    if preview:
        return impact
    if impact["locked"] and not allow_locked:
        raise ValueError(
            "Locked reviews would change. Preview impact and use --allow-locked to archive them."
        )
    with db:
        db.execute("UPDATE jobs SET active=0")
        db.executemany(
            """INSERT INTO jobs(key,lecture,first,last,packet,active,status)
            VALUES (?,?,?,?,?,1,'pending') ON CONFLICT(key) DO UPDATE SET active=1""",
            pending,
        )
        settings = {
            "source": str(source),
            "terms": terms,
            "options": options,
            "manifest": manifest,
            "candidates": candidates(lectures, names),
        }
        db.executemany(
            "INSERT OR REPLACE INTO settings VALUES (?,?)",
            [(k, encode(v)) for k, v in settings.items()],
        )
        log(
            db,
            "index",
            actor,
            {
                "terms": terms,
                "options": options,
                "impact": impact,
                "manifest_hash": digest(manifest),
            },
        )
    return impact


def save(
    db, key, state, draft, faults, *, actor="translator", locked=False, reason="", resolved=None
):
    checksum = digest([key, draft, faults, state, locked])
    with nullcontext() if db.in_transaction else db:
        cursor = db.execute(
            """UPDATE jobs SET status=?,draft=?,faults=?,locked=?,checksum=?
                               WHERE key=? AND active=1""",
            (state, encode(draft), encode(faults), int(locked), checksum, key),
        )
        if cursor.rowcount != 1:
            raise ValueError("Job no longer current")
        log(
            db,
            state,
            actor,
            {
                "draft": draft,
                "faults": faults,
                "locked": locked,
                "reason": reason,
                **({"resolved": resolved} if resolved else {}),
            },
            key,
        )


def verified(row, options):
    packet = json.loads(row["packet"])
    if digest([options, packet]) != row["key"]:
        raise ValueError("Job fingerprint mismatch. Re-index the source.")
    if row["checksum"]:
        data = [
            row["key"],
            json.loads(row["draft"]),
            json.loads(row["faults"]),
            row["status"],
            bool(row["locked"]),
        ]
        if digest(data) != row["checksum"]:
            raise ValueError("Damaged translation checkpoint")
    elif row["status"] != "pending":
        raise ValueError("Missing translation checksum")
    return packet


def backup(db, destination):
    destination = Path(destination)
    with destination.open("xb"):
        destination.chmod(0o600)
    target = sqlite3.connect(destination)
    try:
        db.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Corrupt backup")
    finally:
        target.close()
