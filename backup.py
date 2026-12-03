#!/usr/bin/env python3
"""Back up the Family Wish Lists database and photos (standard library only).

Writes BACKUP_DIR/wishlist-YYYYmmdd-HHMMSS.tar.gz holding `wishlist.db` and `photos/`, then keeps
the newest BACKUP_KEEP archives and deletes older ones. Only files that match that exact name
pattern are ever deleted. The database is copied with sqlite3's online backup API, so the copy is
consistent while the app is running. The archive is written under a temporary name and renamed
into place, so a crash never leaves a half-written file that looks like a backup.

Environment:
  DATA_DIR      where wishlist.db and photos/ live (default ./data beside this file, as in app.py)
  BACKUP_DIR    where archives go (default /var/backups/wishlist; created with mode 0700 if missing)
  BACKUP_KEEP   how many archives to keep (default 14, at least 1)

Exits 0 on success. On any failure it prints one line to stderr and exits 1.
"""
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import time
import urllib.parse

BASE = os.path.dirname(os.path.abspath(__file__))
NAME_RE = re.compile(r"^wishlist-\d{8}-\d{6}\.tar\.gz$")
DEFAULT_BACKUP_DIR = "/var/backups/wishlist"
DEFAULT_KEEP = 14


class BackupError(Exception):
    pass


def settings(env=None):
    env = os.environ if env is None else env
    data_dir = env.get("DATA_DIR") or os.path.join(BASE, "data")
    backup_dir = env.get("BACKUP_DIR") or DEFAULT_BACKUP_DIR
    raw = (env.get("BACKUP_KEEP") or "").strip()
    try:
        keep = int(raw) if raw else DEFAULT_KEEP
    except ValueError:
        keep = 0
    if keep < 1:
        raise BackupError(f"BACKUP_KEEP must be a whole number of at least 1, got {raw!r}")
    return data_dir, backup_dir, keep


def copy_database(src, dst):
    """Consistent copy of a live SQLite database (read-only on the source)."""
    uri = "file:" + urllib.parse.quote(os.path.abspath(src)) + "?mode=ro"
    source = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def make_archive(data_dir, backup_dir, now=None):
    db = os.path.join(data_dir, "wishlist.db")
    if not os.path.isdir(data_dir):
        raise BackupError(f"data directory {data_dir} does not exist")
    if not os.path.isfile(db):
        raise BackupError(f"no database at {db}")
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", now or time.localtime())
    final = os.path.join(backup_dir, f"wishlist-{stamp}.tar.gz")
    # Temp names start with "." and end in ".tmp", so they never match NAME_RE.
    with tempfile.TemporaryDirectory(prefix=".wishlist-work-", dir=backup_dir) as work:
        copy = os.path.join(work, "wishlist.db")
        copy_database(db, copy)
        tmp = os.path.join(work, "archive.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f, tarfile.open(fileobj=f, mode="w:gz") as tar:
            tar.add(copy, arcname="wishlist.db")
            photos = os.path.join(data_dir, "photos")
            if os.path.isdir(photos):
                tar.add(photos, arcname="photos")
        os.replace(tmp, final)
    return final


def prune(backup_dir, keep):
    """Delete all but the newest `keep` archives. Names sort by time, so sort by name."""
    names = sorted(n for n in os.listdir(backup_dir)
                   if NAME_RE.match(n) and os.path.isfile(os.path.join(backup_dir, n)))
    removed = names[:-keep] if len(names) > keep else []
    for n in removed:
        os.remove(os.path.join(backup_dir, n))
    return removed


def main():
    try:
        data_dir, backup_dir, keep = settings()
        path = make_archive(data_dir, backup_dir)
        prune(backup_dir, keep)
    except BackupError as e:
        print(f"backup failed: {e}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, tarfile.TarError) as e:
        print(f"backup failed: {e}", file=sys.stderr)
        return 1
    print(f"backup written: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
