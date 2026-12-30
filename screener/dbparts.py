"""Keep the database in git as parts, because GitHub rejects files over 100 MiB.

The working file is data/screener.db (ignored by git).  The committed record
is data/db/: the same bytes cut into 40 MiB parts, plus a manifest holding
the size and SHA-256 of the whole file.

Why plain parts and not a compressed file: git stores a changed compressed
file whole, about 35 MiB a night.  It stores raw parts as small differences;
parts that did not change cost nothing (measured 2026-12-31 on nine nightly
versions: 58 MiB in total for parts, 271 MiB for xz).

    python -m screener.dbparts join     parts -> data/screener.db
    python -m screener.dbparts split    data/screener.db -> parts
    python -m screener.dbparts check    are the two the same?

db.connect() calls sync(), so after a clone or a pull the working file is
rebuilt automatically.  Neither direction overwrites work it has not seen.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import config

PART_BYTES = 40 * 1024 * 1024
CHUNK = 1024 * 1024


class DbPartsError(RuntimeError):
    pass


def _parts_dir(db: Path) -> Path:
    return db.parent / "db"


def _manifest(db: Path) -> dict | None:
    p = _parts_dir(db) / "manifest.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _state_file(db: Path) -> Path:
    # SHA-256 of the record this working file was last in step with.
    return db.parent / ".screener.db.synced"


def _state(db: Path) -> str | None:
    p = _state_file(db)
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def _set_state(db: Path, sha: str) -> None:
    _state_file(db).write_text(sha + "\n", encoding="utf-8")


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(CHUNK):
            h.update(b)
    return h.hexdigest()


def _no_open_transaction(db: Path) -> None:
    for suffix in ("-journal", "-wal"):
        side = Path(str(db) + suffix)
        if side.exists() and side.stat().st_size:
            raise DbPartsError(f"{side.name} exists: another program is writing "
                               "to the database, or one crashed. Nothing changed.")


def _conflict(db: Path) -> DbPartsError:
    return DbPartsError(
        f"{db} has changes that are not in the committed parts, and the parts "
        "have changed too. Nothing was overwritten. To take the committed "
        f"record, move {db.name} aside and run: python -m screener.dbparts join")


def _write_db(db: Path, man: dict) -> None:
    """Join into a temporary file, verify it, then swap it in."""
    tmp = Path(str(db) + ".joining")
    h, size = hashlib.sha256(), 0
    try:
        with open(tmp, "wb") as out:
            for name in man["parts"]:
                part = _parts_dir(db) / name
                if not part.exists():
                    raise DbPartsError(f"missing database part {name}")
                with open(part, "rb") as f:
                    while b := f.read(CHUNK):
                        out.write(b)
                        h.update(b)
                        size += len(b)
        if size != man["size"] or h.hexdigest() != man["sha256"]:
            raise DbPartsError("the database parts do not match their manifest "
                               "(incomplete pull or merge?). Nothing changed.")
        os.replace(tmp, db)
    finally:
        tmp.unlink(missing_ok=True)
    _set_state(db, man["sha256"])


def sync(db: Path | None = None) -> str:
    """Bring the working file up to the committed record if that is safe."""
    db = Path(db or config.DB_PATH)
    man = _manifest(db)
    if man is None:
        return "no committed parts"
    if not db.exists():
        _write_db(db, man)
        return "joined"
    state = _state(db)
    if state == man["sha256"]:
        return "in step"            # the working file may be ahead: fine
    _no_open_transaction(db)
    have = _sha(db)
    if have == man["sha256"]:
        _set_state(db, have)
        return "in step"
    if have != state:
        raise _conflict(db)
    _write_db(db, man)              # untouched since last sync: just older
    return "updated"


def split(db: Path | None = None) -> str:
    """Write the working file to data/db/ for committing."""
    db = Path(db or config.DB_PATH)
    if not db.exists():
        raise DbPartsError(f"{db} does not exist")
    _no_open_transaction(db)
    conn = sqlite3.connect(db)
    try:
        ok = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    if ok != "ok":
        raise DbPartsError(f"database failed its integrity check: {ok}")

    man = _manifest(db)
    if man is not None and _state(db) != man["sha256"] and _sha(db) != man["sha256"]:
        raise _conflict(db)         # would overwrite a record we never read

    out = _parts_dir(db)
    out.mkdir(exist_ok=True)
    whole, names, size = hashlib.sha256(), [], 0
    with open(db, "rb") as f:
        while data := f.read(PART_BYTES):
            name = f"screener.db.{len(names):03d}"
            whole.update(data)
            size += len(data)
            names.append(name)
            path = out / name
            if not (path.exists() and path.stat().st_size == len(data)
                    and path.read_bytes() == data):
                path.write_bytes(data)
    for old in out.glob("screener.db.*"):
        if old.name not in names:
            old.unlink()
    sha = whole.hexdigest()
    (out / "manifest.json").write_text(
        json.dumps({"size": size, "sha256": sha, "parts": names}, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    # Read back what was written: this is the permanent record.
    back = hashlib.sha256()
    for name in names:
        back.update((out / name).read_bytes())
    if back.hexdigest() != sha:
        raise DbPartsError("parts read back differently from the database")
    _set_state(db, sha)
    return f"{len(names)} parts, {size / 1048576:.1f} MiB"


def check(db: Path | None = None) -> str:
    db = Path(db or config.DB_PATH)
    man = _manifest(db)
    if man is None or not db.exists() or _sha(db) != man["sha256"]:
        raise DbPartsError("the working database and the committed parts differ")
    return "identical"


if __name__ == "__main__":
    actions = {"join": sync, "split": split, "check": check}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("usage: python -m screener.dbparts join|split|check")
    try:
        print(f"database {sys.argv[1]}: {actions[sys.argv[1]]()}")
    except DbPartsError as e:
        sys.exit(f"database {sys.argv[1]} FAILED: {e}")
