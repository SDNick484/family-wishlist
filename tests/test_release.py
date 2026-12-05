"""What ha-deploy's release mode needs from this repo: /healthz reporting the deployed commit,
and deploy/ (manifest, build script, init script) staying in step with the installer."""
import os
import re
import shutil
import subprocess

import pytest

import app as wishlist

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
A, B = "0123456789abcdef0123456789abcdef01234567", "f" * 40


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class TestHealthzCommit:
    def test_reports_the_first_line_of_commit_read_on_every_request(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(wishlist, "BASE", str(tmp_path))
        r = client.c.get("/healthz")
        assert r.status_code == 200 and r.mimetype == "application/json"
        assert r.json == {"status": "ok", "commit": None}             # no COMMIT file
        (tmp_path / "COMMIT").write_text(f"{A}\nexample/wishlist\n")
        assert client.c.get("/healthz").json == {"status": "ok", "commit": A}
        (tmp_path / "COMMIT").write_text(f"{B}\nexample/wishlist\n")   # a deploy: no restart needed
        assert client.c.get("/healthz").json["commit"] == B

    @pytest.mark.parametrize("bad", ["", "\n", "abc1234\n", A[:39] + "\n", A + "0\n", A.upper() + "\n",
                                     "g" * 40 + "\n", f"example/wishlist\n{A}\n", "\xff\xfe\n"])
    def test_anything_but_a_full_lowercase_sha_is_null(self, client, tmp_path, monkeypatch, bad):
        monkeypatch.setattr(wishlist, "BASE", str(tmp_path))
        (tmp_path / "COMMIT").write_bytes(bad.encode("latin-1"))
        r = client.c.get("/healthz")
        assert r.status_code == 200 and r.json == {"status": "ok", "commit": None}

    def test_needs_no_login_from_anywhere(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(wishlist, "BASE", str(tmp_path))
        (tmp_path / "COMMIT").write_text(A + "\n")
        for kw in ({"environ_base": {"REMOTE_ADDR": "127.0.0.1"}},
                   {"environ_base": {"REMOTE_ADDR": "8.8.8.8"}},
                   {"environ_base": {"REMOTE_ADDR": "8.8.8.8"}, "headers": {"Cf-Ray": "x"}},   # Cloudflare, no JWT
                   {"environ_base": {"REMOTE_ADDR": "192.0.2.50"}, "headers": {"Host": "rebind.example.com"}}):
            r = client.c.get("/healthz", **kw)
            assert r.status_code == 200 and r.json == {"status": "ok", "commit": A}, kw

    def test_the_text_ok_is_still_in_the_body(self, client):
        # the installer's own check and older health checks look for "ok" in a 200 answer
        assert b"ok" in client.c.get("/healthz").data


class TestDeployFiles:
    manifest_text = read("deploy", "app.toml")
    template = read("deploy", "setup-wishlist.sh.in")
    initd = read("deploy", "wishlist.initd")
    build = read("deploy", "build.sh")

    @pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11+")
    def test_manifest_matches_the_installer(self):
        m = tomllib.loads(self.manifest_text)
        assert m["schema"] == 1 and m["service_user"] == "wishlist" and m["services"] == ["wishlist"]
        assert m["data_dirs"] == ["/var/lib/wishlist"] and m["build"] == ["sh", "deploy/build.sh"]
        assert m["init_scripts"] == {"wishlist": "deploy/wishlist.initd"}
        assert "cron" not in m and "migrate" not in m   # the backup is root-run; the app migrates at start
        apk = re.search(r"apk add --no-cache (.+?) >", self.template).group(1).split()
        assert m["apk_packages"] == apk
        for path in m["ignore_paths"]:
            assert os.path.exists(os.path.join(ROOT, path)), path
        # nothing a release runs may be ignored
        shipped = ("app.py", "backup.py", "static", "deploy/app.toml", "deploy/build.sh", "deploy/wishlist.initd")
        assert not [s for s in shipped for i in m["ignore_paths"] if s == i or s.startswith(i + "/") or i.startswith(s + "/")]

    def test_a_release_ships_what_the_installer_ships(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_installer", os.path.join(ROOT, "tools", "build_installer.py"))
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        cp = re.search(r'^cp -R (.+) "\$HADEPLOY_OUT/"$', self.build, re.M).group(1).split()
        assert cp == tool.APP_FILES
        assert tool.INIT_SCRIPT == "deploy/wishlist.initd"   # ha-deploy copies it into the release itself
        assert "COMMIT" not in re.sub(r"^#.*$", "", self.build, flags=re.M)   # the deployer writes it

    @pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
    def test_build_script_fills_the_output_directory(self, tmp_path):
        out = tmp_path / "out"
        out.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "HADEPLOY_OUT": str(out), "HADEPLOY_SHA": A}
        subprocess.run(["sh", "deploy/build.sh"], cwd=ROOT, env=env, check=True)
        assert {"app.py", "backup.py", "static"} <= set(os.listdir(out)) and "COMMIT" not in os.listdir(out)
        assert (out / "static" / "index.html").is_file()
        r = subprocess.run(["sh", "deploy/build.sh"], cwd=ROOT, env={"PATH": os.environ["PATH"]}, capture_output=True)
        assert r.returncode != 0                                   # refuses to run without HADEPLOY_OUT

    def test_init_script_runs_from_current_when_it_exists(self):
        assert self.initd.startswith("#!/sbin/openrc-run\n")
        assert ("if [ -e /opt/wishlist/current ]; then\n  wishlist_dir=/opt/wishlist/current\nelse\n"
                "  wishlist_dir=/opt/wishlist\nfi\n") in self.initd
        assert ('command_args="--preload -w 2 -b 0.0.0.0:${WISHLIST_PORT} --chdir ${wishlist_dir} '
                '--access-logfile - app:app"') in self.initd
        assert ": ${WISHLIST_PORT:=8766}" in self.initd
        for line in ('command="/usr/bin/gunicorn"', "command_background=true", 'pidfile="/run/wishlist.pid"',
                     'output_log="/var/log/wishlist.log"', 'error_log="/var/log/wishlist.log"',
                     "depend() { need net; after firewall; }", "export DATA_DIR=/var/lib/wishlist ",
                     "checkpath -f -o wishlist -m 0640 /var/log/wishlist.log"):
            assert line in self.initd, line

    @pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
    @pytest.mark.parametrize("name", ["build.sh", "rehearse.sh", "wishlist.initd"])
    def test_shell_files_parse(self, name):
        r = subprocess.run(["sh", "-n", os.path.join(ROOT, "deploy", name)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    def test_nothing_household_specific_is_tracked_in_deploy(self):
        for name in ("app.toml", "build.sh", "wishlist.initd", "rehearse.sh"):
            text = read("deploy", name)
            assert "@@" not in text, name
            assert not re.search(r"\b(?:10|172|192)\.\d+\.\d+\.\d+\b", text.replace("192.0.2.", "")), name
            for email in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text):
                assert email.endswith("@example.com"), (name, email)
