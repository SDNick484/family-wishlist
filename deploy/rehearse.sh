#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a
# throwaway Alpine container of the deploy host's release.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/deploy/rehearse.sh
#
# It installs ha-deploy (pinned below), then:
#   0. builds the one-file installer and runs it (the plain install), and puts a marker in the
#      settings and in the data; /healthz reports the commit under test (A). It then runs the
#      installer over an install from before the init script was tracked, and sees the tab
#      colors that were built into that init script move to the settings file
#   1. adopts the running install into release mode at A: the build runs unprivileged, the
#      service restarts from /opt/wishlist/current, and both markers survive
#   2. deploys a second commit (B) and sees /healthz report B
#   3. deploys a commit that cannot start (C) and sees the deployer put B back by itself
#   4. removes what the plain install left in /opt/wishlist and checks a restart still serves B
#      and the daily backup job still works, then runs the installer again and checks it left
#      the releases, the settings, and the service alone
# After every step the root cron job the installer installs (the daily backup) must be unchanged.
# Prints "ALL OK" last. It tests the commit that is checked out (HEAD), not uncommitted changes.
# What it cannot show: OpenRC as PID 1, the real network, and the real settings and data.
set -eu

# The ha-deploy commit this was written against (0.7.2: the first that leaves a hand-installed
# `<id>-*` cron job, such as this app's daily backup, alone). Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=97eff1b2e54ae70849af477508f13718a7f8090d

ID=wishlist
SERVICE=wishlist
SVC_USER=wishlist
DEST=/opt/wishlist
CONF=/etc/conf.d/wishlist
DATA=/var/lib/wishlist
HEALTH=http://127.0.0.1:8766/healthz
CHECKOUT=/srv/apps/family-wishlist
ORIGIN=/srv/origin/family-wishlist.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/$ID.json
BACKUP=/etc/periodic/daily/wishlist-backup
BACKUPS=/var/backups/wishlist
INSTALLER=/tmp/app/dist/setup-wishlist.sh

step() { printf '\n==== %s\n' "$*"; }
dump() {
	for f in $(ls -t /var/log/ha-deploy/$ID/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	[ -f /var/log/wishlist.log ] && { printf '\n---- service log\n'; tail -n 30 /var/log/wishlist.log; }
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; }
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
health_commit() {
	curl -s -m 5 "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit") or "")' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 100); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
# The app runs on the system gunicorn and Python, with no venv, so the interpreter path is the
# same for the plain install and for every release. What tells them apart is where gunicorn
# runs: its --chdir argument, and the directory that resolved to when it started.
# The pid of gunicorn's master: the one start-stop-daemon wrote to the pidfile, if it is alive.
server_pid() {
	pid=$(cat /run/wishlist.pid 2>/dev/null) || return 0
	if [ -n "$pid" ] && tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q 'gunicorn.* app:app'; then
		echo "$pid"
	fi
	return 0
}
# The value of gunicorn's --chdir argument.
server_chdir() {
	pid=$(server_pid)
	[ -n "$pid" ] || return 0
	tr '\0' '\n' <"/proc/$pid/cmdline" | sed -n '/^--chdir$/{n;p;q;}'
}
# The directory gunicorn really runs in (current resolved to a release when it started). Read
# as the service user: without CAP_SYS_PTRACE, root may not read another user's /proc/<pid>/cwd.
server_cwd() {
	pid=$(server_pid)
	[ -n "$pid" ] || return 0
	su-exec $SVC_USER readlink "/proc/$pid/cwd" 2>/dev/null || true
}
# One variable of the running service's environment (read as the service user, as above).
server_env() {
	pid=$(server_pid)
	[ -n "$pid" ] || return 0
	su-exec $SVC_USER cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n' | sed -n "s/^$1=//p"
}
runs_from() {   # runs_from CHDIR CWD
	[ "$(server_chdir)" = "$1" ] && [ "$(server_cwd)" = "$2" ]
}
where() { echo "--chdir '$(server_chdir)' in '$(server_cwd)'"; }
markers() {
	grep -q '^# rehearsal marker$' $CONF || fail "$1 lost the marker in $CONF"
	[ "$(cat $DATA/marker)" = marker ] || fail "$1 lost the marker in $DATA"
}
# The daily backup runs as root, so it is not in the manifest: it is the wrapper the installer
# writes, and nothing the deployer does may remove or change it. The same goes for the log
# rotation the installer sets up.
backup_job() {
	cmp -s $BACKUP /tmp/backup-job.ref || fail "$1 removed or changed $BACKUP"
	[ -x $BACKUP ] || fail "$1 left $BACKUP not executable"
	[ -f /etc/logrotate.d/wishlist ] || fail "$1 removed /etc/logrotate.d/wishlist"
}
# Run the backup job once, the way crond does, and check it wrote one archive with the database.
run_backup() {
	rm -f $BACKUPS/wishlist-*.tar.gz
	$BACKUP >/tmp/backup.log 2>&1 || { cat /tmp/backup.log; fail "$BACKUP failed $1"; }
	[ "$(ls $BACKUPS | grep -c '^wishlist-[0-9]*-[0-9]*\.tar\.gz$')" = 1 ] || fail "$BACKUP wrote no archive $1"
	tar tzf $BACKUPS/wishlist-*.tar.gz | grep -qx wishlist.db || fail "the archive $BACKUP wrote $1 has no wishlist.db"
}
# Everything about the releases that the installer must not change.
releases_print() {
	readlink $DEST/current
	find $DEST/releases -exec stat -c '%n %F %s %Y %a %U:%G' {} + | sort
}

step "What the host already has: OpenRC, git, curl"
apk add --no-cache openrc git curl su-exec python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# service `need`s) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc /etc/logrotate.d && touch /run/openrc/softlevel

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || { cat /tmp/ha-deploy-install.log; fail "ha-deploy's install.sh failed"; }

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory=/src -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/app.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >$WORK/app.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
echo "A=$A B=$B C=$C"

step "0. the plain install (dist/setup-wishlist.sh), running, with a marker in the settings and in the data"
cp -R /src /tmp/app   # the installer is built into dist/, and /src is read-only
# No deploy/deploy.env here, so the household values are the placeholders of deploy.env.example.
python3 /tmp/app/tools/build_installer.py >/tmp/build.log 2>&1 || { cat /tmp/build.log; fail "tools/build_installer.py failed"; }
grep -q 'no COMMIT' /tmp/build.log && { cat /tmp/build.log; fail "the installer was built without a COMMIT"; }
grep -q 'install -m 755 "$APP_DIR/deploy/wishlist.initd" /etc/init.d/wishlist' $INSTALLER ||
	fail "the installer does not install the tracked init script"
sh $INSTALLER >/tmp/setup-0.log 2>&1 || { cat /tmp/setup-0.log; fail "the installer failed"; }
echo '# rehearsal marker' >>$CONF
su-exec $SVC_USER sh -c "echo marker >$DATA/marker"
wait_commit "$A" || fail "the plain install does not report A on $HEALTH ('$(health_commit)')"
runs_from $DEST $DEST || fail "the plain install runs gunicorn with $(where)"
cmp -s /etc/init.d/$SERVICE /src/deploy/wishlist.initd || fail "/etc/init.d/$SERVICE is not deploy/wishlist.initd"
[ "$(stat -c '%U:%G %a' $DEST)" = "root:root 755" ] || fail "$DEST is $(stat -c '%U:%G %a' $DEST), not root:root 755"
[ "$(sed -n 1p $DEST/COMMIT)" = "$A" ] && [ "$(sed -n 2p $DEST/COMMIT)" = SDNick484/family-wishlist ] ||
	fail "$DEST/COMMIT is not A and the repo name"
colors=$(sed -n 's/^PERSON_COLORS="\(.*\)"$/\1/p' $CONF)
[ -n "$colors" ] || fail "a new $CONF has no PERSON_COLORS"
[ "$(server_env PERSON_COLORS)" = "$colors" ] || fail "the service has PERSON_COLORS='$(server_env PERSON_COLORS)', $CONF has '$colors'"
cp $BACKUP /tmp/backup-job.ref
backup_job "the installer"
run_backup "after the plain install"
ok "the installer's service runs from $DEST, reports A, and takes its tab colors from $CONF"

step "0b. the installer over an install from before this change: tab colors were built into the init script"
# Such a host has no PERSON_COLORS in its settings: the installer's old init script carried it.
sed -i '/PERSON_COLORS/d' $CONF
printf '  : ${PERSON_COLORS:="Old=#010203,Other|Alias=#040506"}\n' >>/etc/init.d/$SERVICE
cp $CONF /tmp/conf.before
sh $INSTALLER >/tmp/setup-0b.log 2>&1 || { cat /tmp/setup-0b.log; fail "the installer failed over an older install"; }
head -c "$(wc -c </tmp/conf.before)" $CONF | cmp -s - /tmp/conf.before || fail "the installer changed existing lines of $CONF"
[ "$(grep -c '^PERSON_COLORS=' $CONF)" = 1 ] || fail "$CONF does not have exactly one PERSON_COLORS line"
grep -qx 'PERSON_COLORS="Old=#010203,Other|Alias=#040506"' $CONF || fail "the installer did not move the old init script's PERSON_COLORS to $CONF"
cmp -s /etc/init.d/$SERVICE /src/deploy/wishlist.initd || fail "the installer did not replace the older init script"
wait_commit "$A" || fail "after the upgrade health reports '$(health_commit)', expected A"
[ "$(server_env PERSON_COLORS)" = "Old=#010203,Other|Alias=#040506" ] || fail "after the upgrade the service has PERSON_COLORS='$(server_env PERSON_COLORS)'"
markers "the installer, over an older install,"
cp $CONF /tmp/conf.before
sh $INSTALLER >/tmp/setup-0c.log 2>&1 || { cat /tmp/setup-0c.log; fail "the installer failed when run again"; }
cmp -s $CONF /tmp/conf.before || fail "a second run of the installer changed $CONF"
wait_commit "$A" || fail "after a second run health reports '$(health_commit)', expected A"
backup_job "the installer, run again,"
# A host that was installed before this change has the installer's older init script, which
# differs from the tracked one: adoption has to replace it.
echo '# rehearsal: an older init script' >>/etc/init.d/$SERVICE
ok "the old init script's tab colors are in $CONF, nothing else in it changed, and the service has them"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="Wish Lists" mode=release repo=SDNick484/family-wishlist src=$CHECKOUT dest=$DEST service=$SERVICE user=$SVC_USER health=$HEALTH
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" || fail "deploy/app.toml is outside the registry pins"
as_deploy "ha-deploy adopt $ID --sha $A" || fail "adopt failed"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
[ "$(readlink -f $DEST/current)" = "$DEST/releases/$A" ] || fail "current points at $(readlink -f $DEST/current)"
runs_from $DEST/current $DEST/releases/$A || fail "after adopt gunicorn runs with $(where)"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
markers adopt
backup_job adopt
[ "$(sed -n 1p $DEST/current/COMMIT)" = "$A" ] || fail "COMMIT in the release is not A"
[ ! -e $DEST/current/venv ] || fail "the release has a venv"
for f in app.py backup.py static/index.html deploy/wishlist.initd; do
	[ -f $DEST/current/$f ] || fail "the release has no $f"
done
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/wishlist.initd || fail "adopt did not install the release's init script"
[ "$(server_env PERSON_COLORS)" = "Old=#010203,Other|Alias=#040506" ] || fail "after adopt the service has PERSON_COLORS='$(server_env PERSON_COLORS)'"
run_backup "after adopt"
ok "adopted: the service runs releases/A, health reports A, and both markers survive"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
runs_from $DEST/current $DEST/releases/$B || fail "after B gunicorn runs with $(where)"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] || fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
markers "the deploy of B"
backup_job "the deploy of B"
ok "deployed B: health reports B from releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
runs_from $DEST/current $DEST/releases/$B || fail "after the rollback gunicorn runs with $(where)"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
markers "the rollback"
backup_job "the rollback"
ok "C was rolled back: health reports B, C is marked bad, and both markers survive"

step "4. without what the plain install left in $DEST: a restart, the backup job, and then the installer again"
find $DEST -mindepth 1 -maxdepth 1 ! -name releases ! -name current -exec rm -rf {} +
[ "$(ls -A $DEST | sort | tr '\n' ' ')" = "current releases " ] || fail "$DEST holds: $(ls -A $DEST | tr '\n' ' ')"
rc-service $SERVICE restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
runs_from $DEST/current $DEST/releases/$B || fail "after a restart gunicorn runs with $(where)"
# $DEST/backup.py is gone, so a backup that works now ran the release's copy
run_backup "with only $DEST/current to run from"
ok "the service and the backup job need only $DEST/current"

before=$(releases_print)
pid=$(server_pid)
[ -n "$pid" ] || fail "no running gunicorn before the installer"
cp $CONF /tmp/conf.before
sh $INSTALLER >/tmp/setup-4.log 2>&1 || { cat /tmp/setup-4.log; fail "the installer failed on an adopted host"; }
grep -q 'deployed by ha-deploy' /tmp/setup-4.log || { cat /tmp/setup-4.log; fail "the installer did not say the app is deployed by ha-deploy"; }
[ "$(releases_print)" = "$before" ] || fail "the installer changed $DEST/releases or $DEST/current"
[ "$(ls -A $DEST | sort | tr '\n' ' ')" = "current releases " ] || fail "the installer unpacked into $DEST: $(ls -A $DEST | tr '\n' ' ')"
[ ! -e $DEST.new ] && [ ! -e $DEST.old ] || fail "the installer left $DEST.new or $DEST.old"
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/wishlist.initd || fail "the installer replaced the init script"
[ "$(server_pid)" = "$pid" ] || fail "the installer restarted the service"
cmp -s $CONF /tmp/conf.before || fail "the installer changed $CONF on an adopted host"
backup_job "the installer, on an adopted host,"
run_backup "after the installer ran on an adopted host"
wait_commit "$B" || fail "after the installer health reports '$(health_commit)', expected B"
markers "the installer"

# and it still adds a missing setting there, without a restart
sed -i '/PERSON_COLORS/d' $CONF
sh $INSTALLER >/tmp/setup-5.log 2>&1 || { cat /tmp/setup-5.log; fail "the installer failed on an adopted host with a setting missing"; }
[ "$(grep -c '^PERSON_COLORS=' $CONF)" = 1 ] || fail "the installer did not add the missing PERSON_COLORS on an adopted host"
[ "$(server_pid)" = "$pid" ] || fail "the installer restarted the service when it added a setting"
[ "$(releases_print)" = "$before" ] || fail "the installer changed the releases when it added a setting"
markers "the installer, adding a setting,"
ok "the installer left the releases, the init script, and the running service alone"

rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'
