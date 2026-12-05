#!/usr/bin/env python3
"""Build dist/setup-wishlist.sh: a single self-contained installer for an Alpine LXC.

The app (app.py, backup.py, static/, and the init script) is packed as a base64 tarball inside
the script, so the container needs nothing but the one file:

    python3 tools/build_installer.py
    scp dist/setup-wishlist.sh root@<proxmox-host>:/root/
    ssh root@<proxmox-host> 'pct push <ctid> /root/setup-wishlist.sh /root/setup-wishlist.sh && \
                             pct exec <ctid> -- sh /root/setup-wishlist.sh'

Household defaults (admin emails, initial tabs, tab colors, companion feed) come from deploy/deploy.env,
which is git-ignored. Copy deploy/deploy.env.example to start. They only apply on a
first install: re-running keeps /etc/conf.d/wishlist and the database as they are.

Built from a clean git checkout, the payload also carries COMMIT (the commit, then owner/name:
the two lines ha-deploy writes into a release), which /healthz reports as "commit".
"""
import argparse
import base64
import io
import os
import re
import subprocess
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "deploy", "setup-wishlist.sh.in")
# What the service needs at run time. deploy/build.sh ships the same list in a release.
APP_FILES = ["app.py", "backup.py", "static"]
# The tracked init script: the installer installs it as /etc/init.d/wishlist.
INIT_SCRIPT = "deploy/wishlist.initd"
REPO = "SDNick484/family-wishlist"
KEYS = ("ADMIN_EMAILS", "SEED_PEOPLE", "PERSON_COLORS", "FEED_TOKEN", "FEED_PEOPLE")


def read_env(path):
    values = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def commit_file(root=None):
    """The text of COMMIT for the payload: the SHA, then owner/name, the same two lines ha-deploy
    writes into a release. None unless `root` is a clean git checkout: a build with local changes
    is not that commit, and /healthz then reports "commit": null."""
    root = root or ROOT
    if not os.path.exists(os.path.join(root, ".git")):
        return None
    try:
        sha = subprocess.run(["git", "-C", root, "rev-parse", "--verify", "-q", "HEAD^{commit}"],
                             capture_output=True, text=True, timeout=30)
        dirty = subprocess.run(["git", "-C", root, "status", "--porcelain"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    sha_text = sha.stdout.strip()
    if sha.returncode or dirty.returncode or dirty.stdout.strip() or not re.fullmatch(r"[0-9a-f]{40}", sha_text):
        return None
    return f"{sha_text}\n{os.environ.get('WISHLIST_REPO') or REPO}\n"


def payload(commit=None):
    """Deterministic tar.gz of the app (stable mtimes/owners -> reproducible output). `commit` is
    the text of the COMMIT file to add, if any."""
    def clean(ti):
        if "__pycache__" in ti.name or ti.name.endswith(".pyc"):
            return None
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        ti.mtime = 0
        return ti

    buf = io.BytesIO()
    import gzip
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for name in APP_FILES + [INIT_SCRIPT]:
                tar.add(os.path.join(ROOT, name), arcname=name, filter=clean)
            if commit:
                data = commit.encode("ascii")
                ti = tarfile.TarInfo("COMMIT")
                ti.size, ti.mode = len(data), 0o644
                tar.addfile(clean(ti), io.BytesIO(data))
    return base64.encodebytes(buf.getvalue()).decode().rstrip("\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default=os.path.join(ROOT, "deploy", "deploy.env"),
                    help="household settings file (default: deploy/deploy.env)")
    ap.add_argument("-o", "--output", default=os.path.join(ROOT, "dist", "setup-wishlist.sh"))
    args = ap.parse_args()

    env_path = args.env
    if not os.path.exists(env_path):
        example = os.path.join(ROOT, "deploy", "deploy.env.example")
        print(f"note: {os.path.relpath(env_path, ROOT)} not found, using placeholder values from "
              f"{os.path.relpath(example, ROOT)}", file=sys.stderr)
        env_path = example
    env = read_env(env_path)

    for key in KEYS:
        val = env.get(key, "")
        # values land inside "${VAR:-...}" in a shell script
        if re.search(r'["`$\\\n}]', val):
            sys.exit(f"{key} contains a character that isn't allowed here: {val!r}")
        env[key] = val

    with open(TEMPLATE, encoding="utf-8") as f:
        s = f.read()  # universal newlines: a CRLF checkout still reads as LF
    commit = commit_file()
    if not commit:
        print('note: not a clean git checkout, so the payload has no COMMIT and /healthz will report '
              '"commit": null', file=sys.stderr)
    s = s.replace("@@PAYLOAD@@", payload(commit))
    for key in KEYS:
        s = s.replace(f"@@{key}@@", env[key])
    leftover = re.findall(r"@@[A-Z_]+@@", s)
    if leftover:
        sys.exit(f"template placeholders not filled: {leftover}")

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w", encoding="utf-8", newline="\n") as f:
        f.write(s)
    os.chmod(args.output, 0o755)
    print(f"wrote {os.path.relpath(args.output, ROOT)} ({len(s.encode('utf-8')):,} bytes)")


if __name__ == "__main__":
    main()
