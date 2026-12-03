"""backup.py: daily archive of the database and photos."""
import importlib.util
import io
import os
import sqlite3
import subprocess
import sys
import tarfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("backup", os.path.join(ROOT, "backup.py"))
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    (d / "photos").mkdir(parents=True)
    (d / "photos" / "1.jpg").write_bytes(b"full-photo")
    (d / "photos" / "1_t.jpg").write_bytes(b"thumb")
    con = sqlite3.connect(d / "wishlist.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    con.executemany("INSERT INTO items (name) VALUES (?)", [("Kettle",), ("Lamp",)])
    con.commit()
    con.close()
    return d


def run(env, tmp_path):
    full = {"PATH": os.environ.get("PATH", ""), **env}
    return subprocess.run([sys.executable, os.path.join(ROOT, "backup.py")], env=full,
                          capture_output=True, text=True, cwd=tmp_path)


def stamp(n):
    return f"wishlist-20240101-0000{n:02d}.tar.gz"


class TestArchive:
    def test_contains_a_readable_database_and_the_photos(self, data_dir, tmp_path):
        out = tmp_path / "out"
        path = backup.make_archive(str(data_dir), str(out))
        assert backup.NAME_RE.match(os.path.basename(path))
        extract = tmp_path / "x"
        with tarfile.open(path) as tar:
            names = tar.getnames()
            tar.extractall(extract, filter="data")
        assert "wishlist.db" in names and "photos/1.jpg" in names and "photos/1_t.jpg" in names
        assert (extract / "photos" / "1.jpg").read_bytes() == b"full-photo"
        con = sqlite3.connect(extract / "wishlist.db")
        try:
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert [r[0] for r in con.execute("SELECT name FROM items ORDER BY id")] == ["Kettle", "Lamp"]
        finally:
            con.close()

    def test_copy_is_consistent_while_the_app_has_the_database_open(self, data_dir, tmp_path):
        live = sqlite3.connect(data_dir / "wishlist.db")
        live.execute("INSERT INTO items (name) VALUES ('Rug')")
        live.commit()   # sits in the WAL until a checkpoint
        try:
            path = backup.make_archive(str(data_dir), str(tmp_path / "out"))
        finally:
            live.close()
        with tarfile.open(path) as tar:
            raw = tar.extractfile("wishlist.db").read()
        (tmp_path / "copy.db").write_bytes(raw)
        con = sqlite3.connect(tmp_path / "copy.db")
        try:
            assert con.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 3
        finally:
            con.close()

    def test_no_photos_folder_is_fine(self, data_dir, tmp_path):
        for f in (data_dir / "photos").iterdir():
            f.unlink()
        (data_dir / "photos").rmdir()
        path = backup.make_archive(str(data_dir), str(tmp_path / "out"))
        with tarfile.open(path) as tar:
            assert tar.getnames() == ["wishlist.db"]

    def test_leaves_no_temporary_files_and_a_private_folder(self, data_dir, tmp_path):
        out = tmp_path / "out"
        backup.make_archive(str(data_dir), str(out))
        assert len(os.listdir(out)) == 1
        assert (os.stat(out).st_mode & 0o777) == 0o700

    def test_a_failed_run_leaves_no_archive_behind(self, data_dir, tmp_path, monkeypatch):
        def boom(src, dst):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(backup, "copy_database", boom)
        with pytest.raises(sqlite3.OperationalError):
            backup.make_archive(str(data_dir), str(tmp_path / "out"))
        assert os.listdir(tmp_path / "out") == []


class TestRetention:
    def test_keeps_exactly_the_newest_n(self, tmp_path):
        for n in range(1, 8):
            (tmp_path / stamp(n)).write_bytes(b"x")
        removed = backup.prune(str(tmp_path), 3)
        assert sorted(os.listdir(tmp_path)) == [stamp(5), stamp(6), stamp(7)]
        assert sorted(removed) == [stamp(n) for n in range(1, 5)]

    def test_fewer_than_n_keeps_all(self, tmp_path):
        for n in (1, 2):
            (tmp_path / stamp(n)).write_bytes(b"x")
        assert backup.prune(str(tmp_path), 14) == []
        assert len(os.listdir(tmp_path)) == 2

    def test_files_that_do_not_match_the_pattern_are_untouched(self, tmp_path):
        others = ["notes.txt", "wishlist-latest.tar.gz", "wishlist-20240101-000001.tar.gz.tmp",
                  "wishlist-2024-01-01.tar.gz", ".wishlist-old.tar.gz", "other-20240101-000001.tar.gz",
                  "x-wishlist-20240101-000001.tar.gz"]
        for n in others:
            (tmp_path / n).write_bytes(b"keep")
        (tmp_path / "wishlist-20240101-000009.tar.gz").mkdir()   # a folder with a matching name
        for n in range(1, 5):
            (tmp_path / stamp(n)).write_bytes(b"x")
        backup.prune(str(tmp_path), 1)
        left = set(os.listdir(tmp_path))
        assert set(others) <= left
        assert "wishlist-20240101-000009.tar.gz" in left
        assert stamp(4) in left and not {stamp(1), stamp(2), stamp(3)} & left

    def test_main_prunes_after_writing(self, data_dir, tmp_path):
        out = tmp_path / "out"
        out.mkdir()
        for n in range(1, 5):
            (out / stamp(n)).write_bytes(b"old")
        r = run({"DATA_DIR": str(data_dir), "BACKUP_DIR": str(out), "BACKUP_KEEP": "2"}, tmp_path)
        assert r.returncode == 0, r.stderr
        names = sorted(os.listdir(out))
        assert len(names) == 2 and names[0] == stamp(4)
        # the new archive (current year) sorts after the fixed 2024 names and is kept
        assert names[-1].startswith("wishlist-" + time.strftime("%Y"))


class TestSettings:
    def test_defaults(self):
        data, out, keep = backup.settings({})
        assert data == os.path.join(ROOT, "data")
        assert out == "/var/backups/wishlist" and keep == 14

    def test_overrides(self):
        assert backup.settings({"DATA_DIR": "/d", "BACKUP_DIR": "/b", "BACKUP_KEEP": " 3 "}) == ("/d", "/b", 3)

    @pytest.mark.parametrize("bad", ["0", "-1", "many", "1.5"])
    def test_bad_keep_is_an_error(self, bad):
        with pytest.raises(backup.BackupError):
            backup.settings({"BACKUP_KEEP": bad})


class TestFailures:
    def test_missing_data_dir_fails_cleanly(self, tmp_path):
        out = tmp_path / "out"
        r = run({"DATA_DIR": str(tmp_path / "nope"), "BACKUP_DIR": str(out)}, tmp_path)
        assert r.returncode == 1
        assert r.stdout == ""
        assert len(r.stderr.strip().splitlines()) == 1 and "does not exist" in r.stderr
        assert "Traceback" not in r.stderr
        assert not out.exists()

    def test_missing_database_fails_cleanly_and_does_not_create_one(self, tmp_path):
        (tmp_path / "data").mkdir()
        r = run({"DATA_DIR": str(tmp_path / "data"), "BACKUP_DIR": str(tmp_path / "out")}, tmp_path)
        assert r.returncode == 1 and "no database" in r.stderr and "Traceback" not in r.stderr
        assert not (tmp_path / "data" / "wishlist.db").exists()

    def test_not_a_database_fails_cleanly(self, tmp_path):
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "wishlist.db").write_bytes(b"this is not sqlite" * 100)
        out = tmp_path / "out"
        r = run({"DATA_DIR": str(tmp_path / "data"), "BACKUP_DIR": str(out)}, tmp_path)
        assert r.returncode == 1 and "Traceback" not in r.stderr
        assert len(r.stderr.strip().splitlines()) == 1
        assert os.listdir(out) == []

    def test_bad_keep_fails_before_doing_anything(self, data_dir, tmp_path):
        out = tmp_path / "out"
        r = run({"DATA_DIR": str(data_dir), "BACKUP_DIR": str(out), "BACKUP_KEEP": "0"}, tmp_path)
        assert r.returncode == 1 and "BACKUP_KEEP" in r.stderr
        assert not out.exists()

    def test_success_prints_the_archive_path(self, data_dir, tmp_path):
        out = tmp_path / "out"
        r = run({"DATA_DIR": str(data_dir), "BACKUP_DIR": str(out)}, tmp_path)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith(os.listdir(out)[0])
