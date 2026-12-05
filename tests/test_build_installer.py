"""tools/build_installer.py and the installer template it fills in."""
import base64
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

spec = importlib.util.spec_from_file_location("build_installer", os.path.join(ROOT, "tools", "build_installer.py"))
build_installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_installer)


def build(tmp_path, monkeypatch, env_text=None):
    out = tmp_path / "setup-wishlist.sh"
    env = tmp_path / "deploy.env"
    if env_text is not None:
        env.write_text(env_text)
    monkeypatch.setattr(sys, "argv", ["build_installer.py", "--env", str(env), "-o", str(out)])
    build_installer.main()
    return out.read_bytes().decode()


def unpack(script):
    b64 = re.search(r"<<'PAYLOAD_EOF'[^\n]*\n(.*?)\nPAYLOAD_EOF\n", script, re.S).group(1)
    return tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz")


ENV = 'ADMIN_EMAILS=me@example.com\nSEED_PEOPLE="Pat,Lee"\nPERSON_COLORS=Pat=#112233,Lee|Leigh=#445566\n'


class TestReadEnv:
    def test_parses_comments_quotes_and_blanks(self, tmp_path):
        f = tmp_path / "x.env"
        f.write_text("# comment\n\nA=1\n B = two words \nC=\"quoted\"\nD='single'\nnot a pair\nE=a=b\nF=\n")
        assert build_installer.read_env(f) == {"A": "1", "B": "two words", "C": "quoted", "D": "single",
                                               "E": "a=b", "F": ""}

    def test_example_file_has_every_key_and_only_placeholders(self):
        env = build_installer.read_env(os.path.join(ROOT, "deploy", "deploy.env.example"))
        assert set(env) == set(build_installer.KEYS)
        emails = [e for e in env["ADMIN_EMAILS"].split(",")]
        assert emails and all(e.endswith("@example.com") for e in emails)


class TestPayload:
    def test_is_reproducible(self):
        assert build_installer.payload() == build_installer.payload()

    def test_contains_the_app_and_nothing_private(self, tmp_path, monkeypatch):
        tar = unpack(build(tmp_path, monkeypatch, ENV))
        names = set(tar.getnames())
        assert {"app.py", "backup.py", "static/index.html", "static/app.js", "static/style.css",
                "static/manifest.json", "static/icon.svg"} <= names
        assert "deploy/wishlist.initd" in names   # the installer installs it as /etc/init.d/wishlist
        assert not [n for n in names if n.split("/")[0] not in ("app.py", "backup.py", "static", "deploy", "COMMIT")]
        assert [n for n in names if n.startswith("deploy/")] == ["deploy/wishlist.initd"]
        assert not [n for n in names if "__pycache__" in n or n.endswith((".pyc", ".db", ".env"))]
        for member in tar.getmembers():
            assert (member.uid, member.gid, member.mtime) == (0, 0, 0)
            assert not member.name.startswith(("/", "..")) and not member.issym()

    def test_embedded_app_matches_the_working_tree(self, tmp_path, monkeypatch):
        tar = unpack(build(tmp_path, monkeypatch, ENV))
        for name in ("app.py", "backup.py", "static/app.js", "deploy/wishlist.initd"):
            with open(os.path.join(ROOT, name), "rb") as f:
                assert tar.extractfile(name).read() == f.read()


class TestGeneratedScript:
    def test_values_are_substituted_and_no_placeholders_remain(self, tmp_path, monkeypatch):
        s = build(tmp_path, monkeypatch, ENV)
        assert 'ADMIN_EMAILS="${ADMIN_EMAILS:-me@example.com}"' in s
        assert 'SEED_PEOPLE="${SEED_PEOPLE:-Pat,Lee}"' in s
        # new installs get the colors in the conf; an existing conf gets the line added once
        assert 'PERSON_COLORS="${PERSON_COLORS:-Pat=#112233,Lee|Leigh=#445566}"' in s
        assert '"${OLD_COLORS:-Pat=#112233,Lee|Leigh=#445566}" >> "$CONF"' in s
        assert not re.search(r"@@[A-Z_]+@@", s)

    def test_unix_line_endings_and_shebang(self, tmp_path, monkeypatch):
        s = build(tmp_path, monkeypatch, ENV)
        assert s.startswith("#!/bin/sh\n") and "\r" not in s

    @pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
    def test_shell_syntax_is_valid(self, tmp_path, monkeypatch):
        build(tmp_path, monkeypatch, ENV)
        r = subprocess.run(["sh", "-n", str(tmp_path / "setup-wishlist.sh")], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    def test_missing_env_file_falls_back_to_the_example(self, tmp_path, monkeypatch, capsys):
        s = build(tmp_path, monkeypatch, env_text=None)
        assert "you@example.com" in s and "not found" in capsys.readouterr().err

    def test_missing_keys_become_empty(self, tmp_path, monkeypatch):
        s = build(tmp_path, monkeypatch, "ADMIN_EMAILS=me@example.com\n")
        assert 'SEED_PEOPLE="${SEED_PEOPLE:-}"' in s
        assert 'FEED_TOKEN="${FEED_TOKEN:-}"' in s  # no token, no feed

    def test_feed_settings_are_substituted(self, tmp_path, monkeypatch):
        s = build(tmp_path, monkeypatch, ENV + "FEED_TOKEN=0123abcd\nFEED_PEOPLE=Pat,Lee\n")
        assert 'FEED_TOKEN="${FEED_TOKEN:-0123abcd}"' in s and 'FEED_PEOPLE="${FEED_PEOPLE:-Pat,Lee}"' in s

    @pytest.mark.parametrize("bad", ['a"b', "a`id`", "$(id)", "a\\b", "Pat}Lee"])
    def test_shell_metacharacters_are_refused(self, tmp_path, monkeypatch, bad):
        with pytest.raises(SystemExit):
            build(tmp_path, monkeypatch, f"ADMIN_EMAILS=me@example.com\nSEED_PEOPLE={bad}\n")
        assert not (tmp_path / "setup-wishlist.sh").exists()


class TestEncodingAndNewlines:
    def test_builds_the_same_under_a_non_utf8_locale(self, tmp_path):
        # The template has an em dash and household names may have accents; neither may depend on the
        # platform's default encoding (cp1252 on Windows, ASCII here with the locale forced to C).
        env = tmp_path / "deploy.env"
        env.write_text("ADMIN_EMAILS=me@example.com\nSEED_PEOPLE=Zo\u00eb,Ren\u00e9e\n", encoding="utf-8")
        out = tmp_path / "setup-wishlist.sh"
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "PYTHON"))}
        clean.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", PYTHONIOENCODING="ascii:backslashreplace")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build_installer.py"),
                            "--env", str(env), "-o", str(out)], env=clean, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        script = out.read_bytes().decode("utf-8")
        assert 'SEED_PEOPLE="${SEED_PEOPLE:-Zo\u00eb,Ren\u00e9e}"' in script
        assert "installer for an Alpine LXC" in script and "\u2014" in script

    def test_crlf_template_still_builds_lf_only(self, tmp_path, monkeypatch):
        template = tmp_path / "setup-wishlist.sh.in"
        with open(os.path.join(ROOT, "deploy", "setup-wishlist.sh.in"), encoding="utf-8", newline="") as f:
            template.write_bytes(f.read().replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
        assert b"\r\n" in template.read_bytes()
        monkeypatch.setattr(build_installer, "TEMPLATE", str(template))
        raw = build(tmp_path, monkeypatch, ENV).encode("utf-8")
        assert b"\r" not in raw and raw.startswith(b"#!/bin/sh\n")


class TestCommit:
    """COMMIT in the payload: what /healthz reports after a plain install."""
    SHA = "0123456789abcdef0123456789abcdef01234567"

    def test_payload_carries_the_commit_file_it_is_given(self):
        text = f"{self.SHA}\nexample/wishlist\n"
        b64 = build_installer.payload(text)
        tar = tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz")
        member = tar.getmember("COMMIT")
        assert tar.extractfile(member).read().decode() == text
        assert (member.uid, member.gid, member.mtime, member.mode) == (0, 0, 0, 0o644)
        assert b64 == build_installer.payload(text) and b64 != build_installer.payload()
        assert "COMMIT" not in unpack_names(build_installer.payload())

    def test_not_a_git_checkout_has_no_commit(self, tmp_path):
        assert build_installer.commit_file(str(tmp_path)) is None

    @pytest.mark.skipif(not shutil.which("git"), reason="needs git")
    def test_only_a_clean_checkout_gets_a_commit(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WISHLIST_REPO", raising=False)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        def git(*args):
            return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                   "-c", "commit.gpgsign=false", *args], env=env, check=True, capture_output=True, text=True).stdout
        git("init", "-q")
        assert build_installer.commit_file(str(tmp_path)) is None      # no commit yet
        (tmp_path / "app.py").write_text("x = 1\n")
        git("add", "app.py")
        git("commit", "-q", "-m", "one")
        sha = git("rev-parse", "HEAD").strip()
        assert build_installer.commit_file(str(tmp_path)) == f"{sha}\nSDNick484/family-wishlist\n"
        monkeypatch.setenv("WISHLIST_REPO", "example/fork")
        assert build_installer.commit_file(str(tmp_path)) == f"{sha}\nexample/fork\n"
        (tmp_path / "app.py").write_text("x = 2\n")                    # local change: not that commit
        assert build_installer.commit_file(str(tmp_path)) is None
        git("checkout", "-q", "app.py")
        (tmp_path / "new.txt").write_text("untracked\n")
        assert build_installer.commit_file(str(tmp_path)) is None


def unpack_names(b64):
    return tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz").getnames()


class TestTemplate:
    template = open(os.path.join(ROOT, "deploy", "setup-wishlist.sh.in"), encoding="utf-8").read()
    initd = open(os.path.join(ROOT, "deploy", "wishlist.initd"), encoding="utf-8").read()
    exported = re.search(r"^\s*export ((?:.*\\\n)*.*)$", initd, re.M).group(1).replace("\\\n", " ").split()

    def test_service_never_overwrites_existing_config_or_data(self):
        assert 'if [ ! -f "$CONF" ]; then' in self.template
        assert not re.search(r"rm -rf [^\n]*(\$DATA_DIR|/var/lib/wishlist)", self.template)

    def test_service_runs_unprivileged(self):
        assert 'command_user="wishlist"' in self.initd
        # the init script is the tracked file, not one written inline
        assert 'install -m 755 "$APP_DIR/deploy/wishlist.initd" /etc/init.d/wishlist' in self.template
        assert "openrc-run" not in self.template

    def test_household_values_reach_the_service_through_the_conf_only(self):
        assert "@@" not in self.initd
        assert not re.search(r"PERSON_COLORS:?=", self.initd)        # no default baked into the init script
        conf = re.search(r'cat > "\$CONF" <<EOF\n(.*?)\nEOF\n', self.template, re.S).group(1)
        assert 'PERSON_COLORS="${PERSON_COLORS:-@@PERSON_COLORS@@}"' in conf
        # an existing conf is only ever appended to, and only when the key is missing
        keep = self.template[self.template.index('echo "==> Keeping existing $CONF"'):self.template.index("# The tracked init script")]
        assert "if ! grep -q '^PERSON_COLORS=' \"$CONF\"; then" in keep
        assert '>> "$CONF"' in keep and not re.search(r'[^>]> "\$CONF"', keep)

    def test_release_mode_leaves_the_app_and_the_service_alone(self):
        t = self.template
        assert 'if [ -e "$APP_DIR/current" ] || [ -L "$APP_DIR/current" ]; then RELEASE=1; fi' in t
        unpack_at = t.index("base64 -d <<'PAYLOAD_EOF'")
        guard = t.rindex('if [ "$RELEASE" = 1 ]; then', 0, unpack_at)
        assert "\nfi\n" not in t[guard:unpack_at]                    # the unpack is in the else branch
        for line in t.splitlines():
            if re.search(r"rc-service wishlist (re)?start|/etc/init\.d/wishlist$", line) and not line.lstrip().startswith(("#", "echo", "[ -z", "printf")):
                assert line.startswith("  "), line                    # inside an `if [ "$RELEASE" ...` block
        assert 'chown -R root:root "$APP_DIR"\n  chmod 755 "$APP_DIR"' in t

    @pytest.mark.parametrize("var", ["ADMIN_EMAILS", "CF_TEAM_DOMAIN", "CF_AUD", "LAN_ROLE", "LAN_NAME",
                                     "SEED_PEOPLE", "PERSON_COLORS", "FEED_TOKEN", "FEED_PEOPLE"])
    def test_documented_settings_reach_the_app(self, var):
        # OpenRC only passes exported variables to the service
        assert var in self.exported

    def test_installed_packages_cover_requirements(self):
        apk = re.search(r"apk add --no-cache (.+?) >", self.template).group(1).split()
        for pkg in ("py3-flask", "py3-gunicorn", "py3-jwt", "py3-cryptography", "py3-pillow"):
            assert pkg in apk

    def test_log_rotation_is_installed_and_crond_runs(self):
        block = re.search(r"# ---- BEGIN log rotation.*?# ---- END log rotation ----", self.template, re.S).group(0)
        apk = re.search(r"apk add --no-cache (.+?) >", self.template).group(1).split()
        assert "logrotate" in apk
        conf = re.search(r"<<'LOGROTATE_EOF'\n(.*?)\nLOGROTATE_EOF", block, re.S).group(1)
        assert conf.startswith("/var/log/wishlist.log {")
        for directive in ("weekly", "rotate 4", "compress", "missingok", "notifempty", "copytruncate"):
            assert re.search(rf"^\s+{directive}$", conf, re.M)
        assert "rc-update add crond default" in block and "rc-service crond start" in block
        # a crond that is already running, or cannot start, must not abort the installer (set -e)
        assert "rc-service crond status" in block
        assert "/etc/conf.d/wishlist" not in block and "/var/lib/wishlist" not in block

    def test_daily_backup_is_installed(self):
        block = re.search(r"# ---- BEGIN daily backup.*?# ---- END daily backup ----", self.template, re.S).group(0)
        wrapper = re.search(r"<<'BACKUP_EOF'\n(.*?)\nBACKUP_EOF", block, re.S).group(1)
        assert "> /etc/periodic/daily/wishlist-backup" in block
        assert "chmod 755 /etc/periodic/daily/wishlist-backup" in block
        # the wrapper takes its settings from the conf (existing installs have no BACKUP_* lines: defaults)
        assert ". /etc/conf.d/wishlist" in wrapper and "set -a" in wrapper
        assert ": \"${BACKUP_DIR:=/var/backups/wishlist}\"" in wrapper
        assert ": \"${BACKUP_KEEP:=14}\"" in wrapper
        assert "export DATA_DIR BACKUP_DIR BACKUP_KEEP" in wrapper   # defaults set after `set +a` need exporting
        # the code is in /opt/wishlist/current under ha-deploy's release mode, else in /opt/wishlist
        assert wrapper.rstrip().endswith('if [ -e /opt/wishlist/current ]; then\n  APP=/opt/wishlist/current\nelse\n'
                                         '  APP=/opt/wishlist\nfi\nexec python3 "$APP/backup.py"')
        # the folder is private to root; crond comes from the log rotation block, not repeated here
        assert "install -d -m 0700 -o root -g root" in block
        assert "crond" not in re.sub(r"^#.*$", "", block, flags=re.M)
        assert self.template.index("# ---- END log rotation ----") < self.template.index("# ---- BEGIN daily backup")

    def test_new_installs_list_the_backup_settings_at_the_end_of_the_conf(self):
        conf = re.search(r'cat > "\$CONF" <<EOF\n(.*?)\nEOF\n', self.template, re.S).group(1)
        assert conf.rstrip().endswith('BACKUP_DIR="${BACKUP_DIR:-/var/backups/wishlist}"\nBACKUP_KEEP="${BACKUP_KEEP:-14}"')

    def test_wrapper_is_valid_sh(self):
        wrapper = re.search(r"<<'BACKUP_EOF'\n(.*?)\nBACKUP_EOF", self.template, re.S).group(1)
        sh = shutil.which("sh")
        assert sh, "sh is required"
        assert subprocess.run([sh, "-n"], input=wrapper, text=True).returncode == 0
