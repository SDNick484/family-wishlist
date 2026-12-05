# Family Wish Lists

A small self-hosted wish list tracker for the family: one tab per person, online items (link + price)
and in-store items (store + price), sorting, photos, occasion tags, and "who got it" tracking that is
hidden from the person whose list it is. Shoppers can reserve an item before buying it and leave
secret gift ideas on someone else's tab; an editor can move an item filed on the wrong tab to the right one
(it keeps its photo and gift state); once gifts are given, an editor archives them to a
per-tab History that doubles as a thank-you list. Runs on an Alpine LXC on Proxmox and is shared through a Cloudflare
Tunnel with Cloudflare Access (email one-time PIN) in front of it.

- **Backend:** Flask + SQLite (`app.py`), served by gunicorn under OpenRC
- **Frontend:** plain HTML/CSS/JS in `static/`, no build step, installable as a phone home-screen app
- **Photos:** Pillow; re-encoded to JPEG (max 1600 px + 400 px thumbnail), EXIF stripped
- **CSV export:** editors can download every list as one CSV file from Settings (ISO dates in UTC; the
  editor's own tab shows no purchase or reservation state, and spreadsheet formulas are neutralized)
- **Sizes and preferences:** a free-text note per person (clothing sizes, favorite colors; up to 1000
  characters) shown above their list, including to the person themselves. Editors set it from Settings with
  the "Sizes" button
- **Quantities:** an item can want several of the same thing ("How many", 1 to 99; it shows as "Wants 4").
  Each purchase or reservation is for a number of units, so several shoppers can each record how many they
  got ("2 of 4 bought"), and the item stays open until all are bought. Reservations and purchases together
  never exceed the quantity, buying uses up your own reservation first, and undo and release work per buyer.
  Archiving takes the whole item once all are bought. The owner sees the quantity they asked for, never
  progress toward it. Lowering the quantity keeps everything already recorded
- **Fill in from a link:** paste a product link and the item dialog offers the page's name, price and
  photo (Open Graph tags or JSON-LD). Many shops block it; then the form just works as usual

## Layout

```
app.py                       the whole server
backup.py                    daily backup of the database and photos (stdlib only)
static/                      index.html, app.js, style.css, icon.svg, manifest.json
deploy/setup-wishlist.sh.in  installer template (Alpine + OpenRC)
deploy/wishlist.initd        the OpenRC service script (installed as /etc/init.d/wishlist)
deploy/app.toml, build.sh    manifest and build script for continuous deployment (ha-deploy)
deploy/rehearse.sh           CI rehearsal of an install, adopt, deploy, and rollback on Alpine
deploy/deploy.env.example    household defaults for the installer -> copy to deploy/deploy.env
tools/build_installer.py     builds dist/setup-wishlist.sh (app embedded as a base64 tarball)
requirements.txt             runtime packages (requirements-dev.txt adds pytest)
tests/                       pytest suite
.github/                     CI (pytest on pip packages and on Alpine's py3-* packages, and the
                             release rehearsal) and Dependabot
```

## Run it locally

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt     # runtime packages plus pytest; the container only needs requirements.txt
LAN_ROLE=editor SEED_PEOPLE="Alex,Sam" python3 app.py   # http://localhost:8766
python3 -m pytest -q
```

Requests from localhost/LAN without Cloudflare headers get the `LAN_ROLE` (default `none`, which
refuses them; `editor` as above means local development needs no login). Data goes to `./data/`
(git-ignored).

## Deploy / upgrade on the container

```sh
cp deploy/deploy.env.example deploy/deploy.env   # first time only; fill in emails, names, colors
python3 tools/build_installer.py                 # -> dist/setup-wishlist.sh

scp dist/setup-wishlist.sh root@<proxmox-host>:/root/
ssh root@<proxmox-host> 'pct push <ctid> /root/setup-wishlist.sh /root/setup-wishlist.sh && pct exec <ctid> -- sh /root/setup-wishlist.sh'
```

The installer is idempotent. It installs packages with `apk`, replaces `/opt/wishlist`, installs
`deploy/wishlist.initd` as `/etc/init.d/wishlist`, and (re)starts the service. It **keeps** the
database and photos in `/var/lib/wishlist` and the settings in `/etc/conf.d/wishlist`; schema changes
are migrated in place on start-up. Values from `deploy.env` are only used when `/etc/conf.d/wishlist`
doesn't exist yet, with one exception: an existing file with no `PERSON_COLORS` line gets one added
(nothing already in the file is changed). The tab colors used to be built into the init script; the
init script is now the same tracked file for everyone, so the installer moves the value the old init
script held into the settings file, or uses the one from `deploy.env` when there is none.

`/healthz` needs no login and answers 200 with JSON: `{"status":"ok","commit":"<40 character commit>"}`.
`commit` is the commit the running code was built from (the first line of the `COMMIT` file beside
`app.py`), or `null` when the installer was built from a checkout with local changes.

### Continuous deployment (optional)

`deploy/app.toml` lets [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode deploy every
merge to `main` whose CI passed. Each release is a directory `/opt/wishlist/releases/<commit>`, and
`/opt/wishlist/current` points at the running one; a release that does not start, or does not report
its own commit on `/healthz`, is rolled back with the data as it was before. The first install is
still the installer above. After that the host's ha-deploy registry gets a line for the app, and
`ha-deploy adopt wishlist --sha <commit>` moves the running install over.

Once `/opt/wishlist/current` exists the installer no longer touches the app: it leaves `/opt/wishlist`,
the init script, and the running service alone, and only adds missing settings, the log rotation, and
the backup job. The init script and the backup job use `/opt/wishlist/current` when it exists and
`/opt/wishlist` otherwise. The backup job and the log rotation run as root, so the installer keeps
installing them and the deployer leaves them alone.

Logs: `tail -f /var/log/wishlist.log` · Restart: `rc-service wishlist restart`

The installer also writes `/etc/logrotate.d/wishlist` (weekly, four rotations, compressed, `copytruncate`)
and makes sure `crond` is enabled and running, since Alpine runs logrotate from `/etc/periodic/daily`.

## Configuration (`/etc/conf.d/wishlist`)

| Variable | Meaning |
|---|---|
| `WISHLIST_PORT` | Port gunicorn listens on (default 8766) |
| `ADMIN_EMAILS` | Comma list of emails that can always edit |
| `CF_TEAM_DOMAIN` | Zero Trust team domain, e.g. `xxx.cloudflareaccess.com` (Settings → Team name and domain) |
| `CF_AUD` | Access application's AUD tag (Access controls → Applications → app → Configure → Additional settings) |
| `LAN_ROLE` | Role for direct LAN requests: `editor`, `shopper` or `none` (default `none`: LAN requests are refused). Installs from before this default keep the value in their existing file |
| `LAN_NAME` | Name shown for LAN users (default `Home`) |
| `ALLOWED_HOSTS` | Comma list of hostnames LAN requests may use (case-insensitive, port ignored). IP addresses and `localhost` always work; any other `Host` gets 403, which blocks DNS rebinding. If you open the app by a LAN name, list it here. Cloudflare requests are not affected |
| `SEED_PEOPLE` | Tabs created on the very first start |
| `PERSON_COLORS` | Default tab colors, `Name=#hex,Other|Alias=#hex`; only fills tabs without a color |
| `FEED_TOKEN` | Bearer token for the companion feed (`/api/feed`); empty turns the feed off (every feed route is a 404) |
| `FEED_PEOPLE` | Comma list of tab names the feed exposes (matched case-insensitively); empty means none |
| `BACKUP_DIR` | Where the daily backup archives go (default `/var/backups/wishlist`, root-owned, mode 0700) |
| `BACKUP_KEEP` | How many of the newest archives to keep (default 14, at least 1) |

## How access works

1. Cloudflare Access decides who can reach the site at all (policy: Include → Emails; login
   method: One-time PIN, so family need no Cloudflare account).
2. The app verifies the `Cf-Access-Jwt-Assertion` JWT (signature via the team's JWKS, audience,
   issuer, expiry) and takes the email from it. A forged email header alone is never trusted.
3. Roles: emails in `ADMIN_EMAILS` and members marked "Can edit" in Settings are **editors**
   (add/edit/delete items, move them between tabs, photos, tabs, archive). Everyone else Access lets in
   is a **shopper** (view, reserve, mark purchased, add secret ideas and edit their own).
4. **Spoiler protection:** an admin gives a tab an owner email in Settings → Lists (only emails in
   `ADMIN_EMAILS` can set or change it, so an editor can't unhide their own tab; LAN users have no email, so
   they never can). When that person opens their
   own tab, purchase and reservation state, buyer names and counts are stripped server-side, and secret
   ideas don't exist for them. Nobody can move items off their own tab (one answer for every item, so it
   can't tell bought from open); items moved onto it are stripped like the rest. Archiving purchased
   items is the reveal: History shows the owner who gave what. Secret ideas need a Cloudflare sign-in; LAN visitors can't see or add them.
   LAN visitors (when `LAN_ROLE` lets them in) have no sign-in, so on their first visit the app asks
   which tab is theirs, or "just looking", and remembers the answer in a cookie (`wl_lan_tab`); the
   picked tab then gets exactly the owner treatment above. It is not authentication: anyone can pick any
   tab or change the answer from the header, so it only spares an honest visitor their own surprises.
   Cloudflare requests never read that cookie. To keep LAN access closed, leave `LAN_ROLE=none`.
5. Mutating requests need the `X-Wishlist: 1` header plus a JSON (or photo multipart) body and a same-origin
   `Origin`, which blocks cross-site request forgery.
6. **Companion feed** (`/api/feed`, off unless `FEED_TOKEN` is set) lets one trusted service on the LAN,
   such as a private gift planner, read the tabs named in `FEED_PEOPLE` with their full reservation and
   purchase state (secret ideas and owner-removed items included) and reserve, release or mark items
   purchased on someone's behalf. It needs `Authorization: Bearer <FEED_TOKEN>` and a JSON body for writes,
   but no `X-Wishlist` or `Origin`: the caller is a server. It has no role and no identity, and the token
   unlocks nothing else. A request with any Cloudflare header or Access cookie, from a non-private address,
   or with a missing or wrong token answers exactly like a route that doesn't exist, so the feed is never
   reachable through the tunnel. The feed's reservations and purchases are stored without an email; it can
   release or undo only those (and a LAN visitor's, which have no email either), and a signed-in shopper's
   answers 409 (`Reserved by <name>.`). An archived gift, an item on another tab and an unknown id all
   answer 404 `No such item.`. So does an item that wants more than one (or did when it was claimed): the
   contract has no quantities, so such items are also left out of the listing. Releasing or undoing through the feed never deletes an item the owner
   removed: the companion re-labels by undoing and claiming again. Until it is claimed again, such an item
   is hidden from everyone and left out of the feed, as if deleted. The contract is
   [gift-tracker `docs/wishlist-feed.md`](https://github.com/SDNick484/gift-tracker/blob/main/docs/wishlist-feed.md).
   The token is a password to everything spoiler protection hides: keep it in `/etc/conf.d/wishlist` and
   the companion's config only.
7. **Link previews** (`POST /api/preview`, editors only) are the one time the server fetches a URL it was
   given. It only speaks http(s), refuses hosts that resolve to private, loopback, link-local or other
   non-public addresses (re-checked on each of at most 3 redirects, and the connection goes to the address
   that was checked), and gives up after 5 seconds, 1 MB of page or 20 MB of image. The photo is
   downloaded and re-encoded like an upload, so the page never loads images from other sites.

## Backups and restore

Everything stateful is in `/var/lib/wishlist` (`wishlist.db` + `photos/`) and `/etc/conf.d/wishlist`.

The installer adds `/etc/periodic/daily/wishlist-backup`, which `crond` runs once a day (Alpine's daily
slot, not a fixed time). It runs `backup.py`, which copies the database with SQLite's online backup (a
consistent copy while the app runs) and writes `wishlist-YYYYmmdd-HHMMSS.tar.gz` holding `wishlist.db` and
`photos/` into `BACKUP_DIR`. It then keeps the newest `BACKUP_KEEP` archives and deletes older ones; only
files named exactly like that are ever deleted. A failure prints one line and exits non-zero. Existing
installs keep their `/etc/conf.d/wishlist` and get the defaults from the wrapper. The archives sit on the
same container as the data, so copy them elsewhere too (`/etc/conf.d/wishlist` is not in them).

Run one by hand: `/etc/periodic/daily/wishlist-backup`

### Restore

```sh
rc-service wishlist stop
mkdir /root/restore && tar xzf /var/backups/wishlist/wishlist-YYYYmmdd-HHMMSS.tar.gz -C /root/restore
rm -f /var/lib/wishlist/wishlist.db-wal /var/lib/wishlist/wishlist.db-shm   # stale journal of the old database
rm -rf /var/lib/wishlist/photos
cp -a /root/restore/wishlist.db /root/restore/photos /var/lib/wishlist/     # photos/ is absent if there were none
chown -R wishlist /var/lib/wishlist && chmod 750 /var/lib/wishlist
rc-service wishlist start
```

Check `tail -n 40 /var/log/wishlist.log`, then remove `/root/restore`.
