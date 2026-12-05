# Family Wish Lists

Self-hosted wish list tracker: one tab per person, items with links/stores/prices/photos, and
"who got it" tracking hidden from the person whose list it is. See `README.md` for deployment.

## Layout

- `app.py` — the whole server (Flask + SQLite, ~1000 lines). Sections in order: database, identity,
  helpers, routes, photos, link preview, settings.
- `static/` — `index.html`, `app.js`, `style.css`. Plain browser JS, no build step, no dependencies.
- `deploy/setup-wishlist.sh.in` + `tools/build_installer.py` — single-file installer for Alpine/OpenRC.
- `deploy/app.toml`, `deploy/build.sh`, `deploy/wishlist.initd`, `deploy/rehearse.sh`: continuous
  deployment through ha-deploy's release mode. See "Deployment" below.
- `tests/` — pytest suite; `frontend.test.mjs` holds the Node tests for `app.js`.
- `.github/workflows/ci.yml` — pytest on pip packages (Python 3.12 and latest, with Node) and on
  Alpine's `py3-*` packages, and the `release` job (`deploy/rehearse.sh`). Dependabot keeps actions
  and pip pins current.

## Commands

```sh
python3 -m pytest -q                 # everything, including the Node tests if Node 20+ is installed
python3 -m pytest -q tests/test_lists.py -k Spoiler
node --test tests/frontend.test.mjs  # frontend only
LAN_ROLE=editor SEED_PEOPLE="Alex,Sam" python3 app.py  # http://localhost:8766, LAN requests are editors
```

## Rules that must keep holding

- **Spoiler protection.** The owner of a tab (`people.owner_email` == signed-in email) must never
  learn what was bought or reserved for them, from any endpoint: no purchase or reservation state,
  buyer names, bought counts, or differences in status codes. `item_json(row, owner_view)` strips
  the fields; `list_people` omits `bought`/`reserved`/`remaining`. `can_see(item, owner)` decides
  which items exist for a user, and `get_item`/`tab_items` go through it, so a hidden item answers
  exactly like a missing id: items the owner removed after purchase or reservation
  (`removed_by_owner`) and secret ideas (`secret`; also hidden from LAN users) are hidden from the
  owner. Archiving (`archived_at`) is the one deliberate reveal: archived gifts show the owner who
  gave them. Any new field or endpoint that reveals gift state needs the same treatment and a test
  in `TestSpoilersMore`.
- **Identity.** Email comes only from a verified Cloudflare Access JWT. Requests with any Cloudflare
  header or token never fall back to the LAN role. `LAN_ROLE` defaults to `none`. LAN users have no
  email; the tab a LAN visitor picks (`wl_lan_tab` cookie, `lan_tab_choice()`) is the only tab
  `is_owner` treats as theirs. It is not authentication, and Cloudflare requests never read it.
  A LAN request gets its role only if its `Host` is an IP literal, `localhost`, or in `ALLOWED_HOSTS`
  (`lan_host_ok()`, against DNS rebinding); otherwise 403 `Unknown host.`.
- **Roles.** `editor` (in `ADMIN_EMAILS` or a member marked editor) can change things; everyone else
  is a `shopper` who can view, reserve, mark purchased and add secret ideas. Guard mutating routes
  with `@editor_required`, or `require_edit(item)` where the author of a secret idea may also act.
  Only an admin (`is_admin()`, an email in `ADMIN_EMAILS`) can set or change `people.owner_email`, so an
  editor cannot unhide their own tab.
- **CSRF.** Mutations need the `X-Wishlist: 1` header and a JSON body (multipart only for photo upload).
- **Companion feed.** `/api/feed*` (`FEED_TOKEN`, `FEED_PEOPLE`) is the one deliberate exception to all of
  the above: a bearer-token caller on the LAN gets full gift state, no role, no `g.user`, and no
  `X-Wishlist`/`Origin` check. `feed_caller()` decides it per request (feed endpoint, token set and equal,
  private address, no Cloudflare header or cookie); anything else falls through to the normal checks and
  `@feed_required` answers 404 exactly like an unknown route (wrong verbs too). Keep it that narrow, and
  test any change in `TestSpoilersMore` against an unknown `/api` path. The contract is SDNick484/gift-tracker
  `docs/wishlist-feed.md`: honor it exactly. Feed writes never delete an owner-removed item (`orphaned()` hides
  it instead), because the tracker re-labels and rolls back as an undo followed by a new claim.
- **Input.** Read bodies with `json_body()` and string fields with `text(data, key)` so bad shapes
  return 400. Never store non-finite numbers: they serialize to invalid JSON.
- **Outbound fetches.** The server fetches URLs only through `_fetch` (link preview), which allows
  http(s) to public addresses only, re-checks every redirect, connects to the address it checked, and
  caps time and size. Tests stub `socket.getaddrinfo` and `_open`; never reach the real network.
- **Frontend.** Everything user-typed goes through `esc()` before it reaches `innerHTML`. The CSP
  allows no inline scripts and images only from this origin.

## Conventions

- Schema changes: add the column to `SCHEMA` and to the upgrade loop in `init_db()` (existing
  databases are migrated in place on start-up), and extend `test_upgrade_from_first_release_schema`.
- New runtime settings: read them in `app.py`, export them in the init script
  (`deploy/wishlist.initd`), add them to the settings file the installer writes in
  `deploy/setup-wishlist.sh.in`, and add them to the README table.
- Runtime dependencies must exist as Alpine `py3-*` packages; prefer the standard library.
- No personal data in the repo: use `example.com` emails, generic names (Alex, Sam, Jordan) and
  RFC 5737 addresses. Household values live in the git-ignored `deploy/deploy.env`.
- Commit messages use `type: summary` (`fix:`, `test:`, `docs:`, `chore:`).

## Deployment

- `deploy/` holds what [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode needs to
  deploy every green merge to `main` (its `docs/contract.md` is the format):
  - `app.toml`: the manifest (service user, service, Alpine packages, data directory, build command,
    init script, and the paths whose changes need no deploy).
  - `build.sh`: the unprivileged build of one release. It copies `app.py`, `backup.py`, and `static`
    into `$HADEPLOY_OUT`. There is no venv, and it must not write `COMMIT`.
  - `wishlist.initd`: the OpenRC script, used by the installer and by the deployer. It runs from
    `/opt/wishlist/current` when that exists and from `/opt/wishlist` otherwise.
  - `rehearse.sh`: the CI `release` job. It runs a real install, adopt, deploy, and rollback in an
    Alpine container, and tests the committed `HEAD`:
    `docker run --rm -v "$PWD:/src:ro" alpine:3.24 sh /src/deploy/rehearse.sh`
- The manifest and the init script are public and tracked: no addresses, hostnames, names, or
  secrets in them. Every household value reaches the service through `/etc/conf.d/wishlist`, which
  the installer writes once and afterwards only adds missing settings to. Host-specific deploy
  values belong in the deploy host's registry.
- A new file or directory the app needs at run time must be added to `deploy/build.sh` and to
  `APP_FILES` in `tools/build_installer.py`. A new Alpine package must be added to `apk_packages` in
  `deploy/app.toml` and to the `apk add` in `deploy/setup-wishlist.sh.in`. `tests/test_release.py`
  fails when either pair drifts.
- `/healthz` must keep answering 200 with JSON that holds `commit` (the first line of `COMMIT`
  beside `app.py`, read on every request), with no login: the deployer rolls back a release that
  does not report its own commit.
- The daily backup and the log rotation are root-run, so they stay in the installer and out of the
  manifest. Anything that names a path under `/opt/wishlist` must use `/opt/wishlist/current` when
  it exists, as the init script and `/etc/periodic/daily/wishlist-backup` do, and `rehearse.sh` must
  run it once after the plain install's files are gone.
- On a host where `/opt/wishlist/current` exists, the installer must not stop, unpack over, or
  restart the app, or replace the init script.
