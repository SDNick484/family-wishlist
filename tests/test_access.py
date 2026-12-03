"""Identity, roles, CSRF and response-shape edge cases not covered in test_app.py."""
import os
import subprocess
import sys
import time

import jwt
import pytest
from werkzeug.exceptions import Forbidden

import app as wishlist
from conftest import ADMIN, KEY, LAN_IP, PUBLIC_IP, token

GRANDMA = "grandma@example.com"


def raw_token(claims, key=KEY, algorithm="RS256"):
    base = {"aud": "aud-test", "iss": "https://family.cloudflareaccess.com", "exp": int(time.time()) + 3600}
    return jwt.encode({**base, **claims}, key, algorithm=algorithm)


def with_token(client, tok, path="/api/me"):
    return client.c.get(path, headers={"Cf-Ray": "x", "Cf-Access-Jwt-Assertion": tok},
                        environ_base={"REMOTE_ADDR": PUBLIC_IP})


# ------------------------------------------------------------------ tokens
class TestTokens:
    def test_token_without_email_claim_is_rejected(self, client):
        assert with_token(client, raw_token({"sub": "service-token"})).status_code == 403

    def test_email_claim_is_normalized(self, client):
        me = with_token(client, raw_token({"email": "  Admin@Example.COM "})).json
        assert me["email"] == ADMIN and me["role"] == "editor"

    def test_unsigned_token_is_rejected(self, client):
        tok = jwt.encode({"email": ADMIN, "aud": "aud-test", "iss": "https://family.cloudflareaccess.com",
                          "exp": int(time.time()) + 3600}, None, algorithm="none")
        assert with_token(client, tok).status_code == 403

    def test_hmac_signed_token_is_rejected(self, client):
        tok = raw_token({"email": ADMIN}, key="not-the-cloudflare-key-" * 3, algorithm="HS256")
        assert with_token(client, tok).status_code == 403

    def test_garbage_token_is_rejected(self, client):
        assert with_token(client, "not.a.jwt").status_code == 403

    def test_token_without_expiry_is_still_bound_to_audience(self, client):
        tok = jwt.encode({"email": ADMIN, "aud": "someone-elses-app",
                          "iss": "https://family.cloudflareaccess.com"}, KEY, algorithm="RS256")
        assert with_token(client, tok).status_code == 403

    def test_invalid_cookie_on_lan_does_not_fall_back_to_lan_role(self, client):
        # Presenting a token opts in to Cloudflare identity; a bad one must not become "Home".
        client.c.set_cookie("CF_Authorization", "bogus")
        assert client.c.get("/api/me", environ_base={"REMOTE_ADDR": LAN_IP}).status_code == 403

    @pytest.mark.parametrize("missing", ["CF_AUD", "CF_TEAM_DOMAIN"])
    def test_unconfigured_cloudflare_fails_closed(self, client, monkeypatch, missing):
        monkeypatch.setattr(wishlist, missing, "")
        r = client.get("/api/me", ADMIN)
        assert r.status_code == 403 and "not configured" in r.json["error"]


# ------------------------------------------------------------------ LAN
class TestLan:
    def test_loopback_counts_as_lan(self, client):
        r = client.c.get("/api/me", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        assert r.json == {"email": None, "name": "Home", "role": "editor", "source": "lan", "admin": False,
                          "lan_tab": None, "lan_tab_chosen": False}

    def test_lan_role_shopper_cannot_edit(self, client, people, monkeypatch):
        monkeypatch.setattr(wishlist, "LAN_ROLE", "shopper")
        assert client.lan("get", "/api/me").json["role"] == "shopper"
        r = client.lan("post", f"/api/people/{people['Alex']}/items",
                       json={"name": "x", "kind": "online"}, headers={"X-Wishlist": "1"})
        assert r.status_code == 403

    @pytest.mark.parametrize("role", ["none", "admin", ""])
    def test_lan_role_none_or_unknown_denies_lan(self, client, monkeypatch, role):
        monkeypatch.setattr(wishlist, "LAN_ROLE", role)
        assert client.lan("get", "/api/me").status_code == 403
        assert client.lan("get", "/").status_code == 403
        # ...but Cloudflare sign-ins keep working
        assert client.get("/api/me", ADMIN).status_code == 200

    def test_lan_name_is_used_for_created_by(self, client, people, monkeypatch):
        monkeypatch.setattr(wishlist, "LAN_NAME", "Kitchen tablet")
        r = client.lan("post", f"/api/people/{people['Alex']}/items",
                       json={"name": "x", "kind": "online"}, headers={"X-Wishlist": "1"})
        assert r.status_code == 201 and r.json["created_by"] == "Kitchen tablet"

    def test_lan_mutations_still_need_csrf_header(self, client, people):
        r = client.lan("post", f"/api/people/{people['Alex']}/items", json={"name": "x", "kind": "online"})
        assert r.status_code == 400

    @pytest.mark.parametrize("addr", ["8.8.8.8", "100.64.0.1", "::ffff:8.8.8.8", "", "not-an-ip"])
    def test_non_private_addresses_are_not_lan(self, addr):
        assert wishlist._is_private(addr) is False

    @pytest.mark.parametrize("addr", ["10.0.0.5", "172.16.3.4", "192.168.1.20", "127.0.0.1", "::1"])
    def test_private_addresses_are_lan(self, addr):
        assert wishlist._is_private(addr) is True


class TestLanHost:
    """DNS rebinding: a page on another site that points its own name at us reaches us from the
    LAN with its own Host. LAN requests must name us by IP, localhost, or an ALLOWED_HOSTS name."""

    def me(self, client, host, ip=LAN_IP):
        return client.c.get("/api/me", headers={"Host": host}, environ_base={"REMOTE_ADDR": ip})

    def test_unknown_host_is_refused_on_reads_and_writes(self, client, people):
        r = self.me(client, "evil.example")
        assert r.status_code == 403 and r.json == {"error": "Unknown host."}
        page = client.c.get("/", headers={"Host": "evil.example"}, environ_base={"REMOTE_ADDR": LAN_IP})
        assert page.status_code == 403 and b"Unknown host." in page.data
        # what a rebinding page can send: the custom header and a matching Origin
        r = client.c.post(f"/api/people/{people['Alex']}/items", json={"name": "x", "kind": "online"},
                          headers={"Host": "evil.example", "X-Wishlist": "1", "Origin": "http://evil.example"},
                          environ_base={"REMOTE_ADDR": LAN_IP})
        assert r.status_code == 403 and r.json == {"error": "Unknown host."}
        assert client.get(f"/api/people/{people['Alex']}/items", ADMIN).json["items"] == []

    def test_refusal_says_nothing_about_roles(self, client, monkeypatch):
        for role in ("editor", "shopper"):
            monkeypatch.setattr(wishlist, "LAN_ROLE", role)
            body = self.me(client, "evil.example:8766").get_data(as_text=True).lower()
            assert "unknown host" in body
            for word in ("editor", "shopper", "role", "lan", "home"):
                assert word not in body

    @pytest.mark.parametrize("host", ["192.0.2.50", "192.0.2.50:8766", "127.0.0.1", "[::1]", "[::1]:8766",
                                      "localhost", "localhost:8766", "LOCALHOST", "[fe80::1%25eth0]:8766"])
    def test_ip_literals_and_localhost_work(self, client, host):
        r = self.me(client, host)
        assert r.status_code == 200 and r.json["source"] == "lan"

    @pytest.mark.parametrize("host", ["Wishlist.Example", "wishlist.example:8766", "WISHLIST.EXAMPLE.",
                                      "other.example"])
    def test_listed_names_work_in_any_case(self, client, monkeypatch, host):
        monkeypatch.setattr(wishlist, "ALLOWED_HOSTS", {"wishlist.example", "other.example"})
        assert self.me(client, host).status_code == 200

    @pytest.mark.parametrize("host", ["evil.wishlist.example", "wishlist.example.evil.example", "localhost.evil.example",
                                      "192.0.2.50.evil.example", "evil.example:192.0.2.50", "[::1].evil.example",
                                      "[::1", ""])
    def test_lookalikes_are_refused(self, client, monkeypatch, host):
        monkeypatch.setattr(wishlist, "ALLOWED_HOSTS", {"wishlist.example"})
        assert self.me(client, host).status_code == 403

    def test_empty_setting_still_allows_ip_access(self, client, monkeypatch):
        monkeypatch.setattr(wishlist, "ALLOWED_HOSTS", set())
        assert self.me(client, "192.0.2.50:8766").status_code == 200
        assert self.me(client, "wishlist.example").status_code == 403

    @pytest.mark.parametrize("ip", [LAN_IP, PUBLIC_IP])
    def test_cloudflare_requests_are_not_host_checked(self, client, people, ip):
        h = {"Host": "evil.example", "Cf-Ray": "x", "Cf-Access-Jwt-Assertion": token(ADMIN)}
        r = client.c.get("/api/me", headers=h, environ_base={"REMOTE_ADDR": ip})
        assert r.status_code == 200 and r.json["email"] == ADMIN
        r = client.c.post(f"/api/people/{people['Alex']}/items", json={"name": "x", "kind": "online"},
                          headers={**h, "X-Wishlist": "1"}, environ_base={"REMOTE_ADDR": ip})
        assert r.status_code == 201
        # ...and without a verified token they never reach the LAN role, whatever the Host
        r = client.c.get("/api/me", headers={"Host": "localhost", "Cf-Ray": "x"}, environ_base={"REMOTE_ADDR": ip})
        assert r.status_code == 403

    def test_feed_is_unchanged(self, client, monkeypatch):
        monkeypatch.setattr(wishlist, "FEED_TOKEN", "feed-secret")
        r = client.c.get("/api/feed", headers={"Host": "evil.example", "Authorization": "Bearer feed-secret"},
                         environ_base={"REMOTE_ADDR": LAN_IP})
        assert r.status_code == 200
        # not the feed caller: the normal checks refuse the Host, exactly as for an unknown /api path
        for path in ("/api/feed", "/api/no-such-route"):
            r = client.c.get(path, headers={"Host": "evil.example"}, environ_base={"REMOTE_ADDR": LAN_IP})
            assert (r.status_code, r.json) == (403, {"error": "Unknown host."})

    @pytest.mark.parametrize("raw,name", [("Example.COM:8766", "example.com"), ("[::1]:80", "::1"), ("[::1]", "::1"),
                                          ("192.0.2.1:8766", "192.0.2.1"), ("host.", "host"), ("[::1]x", ""),
                                          ("", ""), (None, "")])
    def test_bare_host(self, raw, name):
        assert wishlist._bare_host(raw) == name


class TestLanTab:
    """A LAN visitor has no identity, so they say which tab is theirs (a cookie set by POST /api/lan-tab).
    It is not authentication; it only decides which tab is_owner() treats as theirs. The spoiler side of it
    is tested in test_lists.TestSpoilersMore."""

    def pick(self, client, body, headers=None):
        return client.lan("post", "/api/lan-tab", json=body,
                          headers={"X-Wishlist": "1"} if headers is None else headers)

    def me(self, client):
        return client.lan("get", "/api/me").json

    def test_nothing_chosen_until_asked(self, client):
        me = self.me(client)
        assert (me["lan_tab"], me["lan_tab_chosen"]) == (None, False)

    def test_pick_a_tab_sets_a_strict_http_only_cookie(self, client, people):
        r = self.pick(client, {"person_id": people["Sam"]})
        assert r.status_code == 200
        assert (r.json["source"], r.json["lan_tab"], r.json["lan_tab_chosen"]) == ("lan", people["Sam"], True)
        header = r.headers["Set-Cookie"]
        assert header.startswith(f"wl_lan_tab={people['Sam']};")
        for attr in ("HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={400 * 24 * 3600}"):
            assert attr in header, attr
        assert "Secure" not in header  # the LAN is plain http
        assert (self.me(client)["lan_tab"], self.me(client)["lan_tab_chosen"]) == (people["Sam"], True)

    def test_just_looking_and_changing_your_mind(self, client, people):
        assert self.pick(client, {"person_id": None}).json["lan_tab"] is None
        assert client.c.get_cookie("wl_lan_tab").value == "none"
        assert (self.me(client)["lan_tab"], self.me(client)["lan_tab_chosen"]) == (None, True)
        self.pick(client, {"person_id": people["Alex"]})
        assert self.me(client)["lan_tab"] == people["Alex"]
        self.pick(client, {"person_id": people["Jordan"]})
        assert self.me(client)["lan_tab"] == people["Jordan"]
        self.pick(client, {})  # no person_id is "just looking" too
        assert (self.me(client)["lan_tab"], self.me(client)["lan_tab_chosen"]) == (None, True)

    def test_shoppers_pick_too(self, client, people, monkeypatch):
        monkeypatch.setattr(wishlist, "LAN_ROLE", "shopper")
        assert self.pick(client, {"person_id": people["Sam"]}).json["lan_tab"] == people["Sam"]

    @pytest.mark.parametrize("pid", ["1", True, 1.0, 0, -1, 2 ** 63, [1], {"id": 1}])
    def test_bad_ids_are_refused_and_leave_the_choice_alone(self, client, people, pid):
        self.pick(client, {"person_id": people["Sam"]})
        r = self.pick(client, {"person_id": pid})
        assert r.status_code == 400 and "Set-Cookie" not in r.headers
        assert self.me(client)["lan_tab"] == people["Sam"]

    def test_unknown_tab_is_404(self, client, people):
        r = self.pick(client, {"person_id": 99999})
        assert (r.status_code, r.json) == (404, {"error": "No such list."}) and "Set-Cookie" not in r.headers
        assert self.pick(client, {"person_id": 2 ** 63 - 1}).status_code == 404

    def test_needs_the_csrf_header_json_and_same_origin(self, client, people):
        body = {"person_id": people["Sam"]}
        assert self.pick(client, body, headers={}).status_code == 400
        r = client.lan("post", "/api/lan-tab", data="person_id=1", headers={"X-Wishlist": "1"},
                       content_type="application/x-www-form-urlencoded")
        assert r.status_code == 400
        assert self.pick(client, body, headers={"X-Wishlist": "1", "Origin": "http://evil.example"}).status_code == 403
        assert client.lan("get", "/api/lan-tab").status_code == 405
        assert self.me(client)["lan_tab_chosen"] is False

    def test_a_deleted_tab_is_no_choice(self, client, people):
        self.pick(client, {"person_id": people["Sam"]})
        client.delete(f"/api/people/{people['Sam']}", ADMIN)
        assert (self.me(client)["lan_tab"], self.me(client)["lan_tab_chosen"]) == (None, False)

    @pytest.mark.parametrize("value", ["", "abc", "01", "1.0", "1e3", "+1", " 1", "0", "-1", "\u0661",
                                       "99999999999999999999", "None", "NONE"])
    def test_malformed_cookies_are_no_choice(self, client, people, value):
        client.c.set_cookie("wl_lan_tab", value)
        me = client.lan("get", "/api/me")
        assert me.status_code == 200 and (me.json["lan_tab"], me.json["lan_tab_chosen"]) == (None, False)

    def test_cloudflare_requests_never_read_or_set_it(self, client, people):
        self.pick(client, {"person_id": people["Alex"]})  # the cookie is now in this client's jar
        me = client.get("/api/me", ADMIN).json
        assert "lan_tab" not in me and "lan_tab_chosen" not in me
        r = client.post("/api/lan-tab", ADMIN, json={"person_id": people["Sam"]})
        assert r.status_code == 403 and "Set-Cookie" not in r.headers
        assert client.c.get_cookie("wl_lan_tab").value == str(people["Alex"])
        # a request that only carries a Cloudflare header never reaches the LAN role at all
        r = client.c.get("/api/me", headers={"Cf-Ray": "x"}, environ_base={"REMOTE_ADDR": LAN_IP})
        assert r.status_code == 403

    def test_a_refused_lan_role_cannot_pick(self, client, people, monkeypatch):
        monkeypatch.setattr(wishlist, "LAN_ROLE", "none")
        assert self.pick(client, {"person_id": people["Sam"]}).status_code == 403


class TestLanDefault:
    def test_lan_role_defaults_to_none(self, tmp_path):
        env = {k: v for k, v in os.environ.items() if k != "LAN_ROLE"}
        env["DATA_DIR"] = str(tmp_path)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", "import app; print(app.LAN_ROLE)"], cwd=root, env=env,
                             capture_output=True, text=True, check=True).stdout
        assert out.strip() == "none"

    def test_installer_writes_none_for_new_installs(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "deploy", "setup-wishlist.sh.in")) as f:
            assert 'LAN_ROLE="${LAN_ROLE:-none}"' in f.read()


# ------------------------------------------------------------------ roles
class TestRoles:
    def member(self, client, email, role, name="Grandma"):
        return client.put("/api/members", ADMIN, json={"email": email, "display_name": name, "role": role})

    def test_member_marked_editor_can_edit_until_demoted(self, client, people):
        url = f"/api/people/{people['Alex']}/items"
        body = {"name": "x", "kind": "online"}
        assert client.post(url, GRANDMA, json=body).status_code == 403
        self.member(client, GRANDMA, "editor")
        assert client.get("/api/me", GRANDMA).json["role"] == "editor"
        assert client.post(url, GRANDMA, json=body).status_code == 201
        self.member(client, GRANDMA, "shopper")
        assert client.post(url, GRANDMA, json=body).status_code == 403

    def test_removed_member_falls_back_to_shopper(self, client):
        self.member(client, GRANDMA, "editor", name="Gran")
        client.delete("/api/members/Grandma@Example.com", ADMIN)  # lookup is case-insensitive
        me = client.get("/api/me", GRANDMA).json
        assert me["role"] == "shopper" and me["name"] == "Grandma"

    def test_admin_cannot_be_demoted_through_members(self, client):
        self.member(client, ADMIN, "shopper", name="Boss")
        me = client.get("/api/me", ADMIN).json
        assert me["role"] == "editor" and me["name"] == "Boss"

    def test_member_upsert_updates_and_normalizes(self, client):
        self.member(client, "Gran@Example.com", "shopper", name="  Gran  ")
        self.member(client, "gran@example.com", "editor", name="Granny")
        data = client.get("/api/members", ADMIN).json
        assert data["members"] == [{"email": "gran@example.com", "display_name": "Granny", "role": "editor"}]
        assert data["admins"] == [ADMIN]

    @pytest.mark.parametrize("body", [
        {"email": "g@example.com", "display_name": "G", "role": "owner"},
        {"email": "g@example.com", "display_name": " "},
        {"display_name": "G"},
    ])
    def test_member_validation(self, client, body):
        assert client.put("/api/members", ADMIN, json=body).status_code == 400

    def test_shopper_cannot_manage_members_or_people(self, client, people):
        assert client.put("/api/members", GRANDMA, json={"email": GRANDMA, "display_name": "G",
                                                         "role": "editor"}).status_code == 403
        assert client.delete(f"/api/members/{ADMIN}", GRANDMA).status_code == 403
        assert client.post("/api/people", GRANDMA, json={"name": "Me"}).status_code == 403
        assert client.delete(f"/api/people/{people['Alex']}", GRANDMA).status_code == 403
        assert client.get("/api/me", GRANDMA).json["role"] == "shopper"

    def test_only_editors_see_owner_emails(self, client, people):
        client.patch(f"/api/people/{people['Alex']}", ADMIN, json={"owner_email": "alex@example.com"})
        as_editor = {p["name"]: p for p in client.get("/api/people", ADMIN).json}
        as_shopper = {p["name"]: p for p in client.get("/api/people", GRANDMA).json}
        assert as_editor["Alex"]["owner_email"] == "alex@example.com"
        assert all("owner_email" not in p for p in as_shopper.values())


# ------------------------------------------------------------------ CSRF
class TestCsrfMore:
    def test_form_post_with_header_is_blocked(self, client, people):
        r = client.c.post(f"/api/people/{people['Alex']}/items", data={"name": "x", "kind": "online"},
                          headers=client.headers(ADMIN), environ_base={"REMOTE_ADDR": PUBLIC_IP})
        assert r.status_code == 400

    def test_multipart_only_allowed_on_photo_upload(self, client, people):
        r = client.c.post(f"/api/people/{people['Alex']}/items", data={"name": "x", "kind": "online"},
                          headers=client.headers(ADMIN), content_type="multipart/form-data",
                          environ_base={"REMOTE_ADDR": PUBLIC_IP})
        assert r.status_code == 400

    def test_same_origin_header_is_allowed(self, client, people):
        h = client.headers(ADMIN)
        h["Origin"] = "http://localhost"  # the test client's Host
        r = client.req("post", f"/api/people/{people['Alex']}/items",
                       json={"name": "x", "kind": "online"}, headers=h)
        assert r.status_code == 201

    @pytest.mark.parametrize("method,path", [("delete", "/api/items/1"), ("patch", "/api/items/1"),
                                             ("put", "/api/members"), ("delete", "/api/people/1")])
    def test_every_mutating_verb_needs_the_header(self, client, method, path):
        assert client.req(method, path, ADMIN, json={}, csrf=False).status_code == 400

    def test_reads_do_not_need_the_header(self, client):
        assert client.get("/api/people", ADMIN, csrf=False).status_code == 200


# ------------------------------------------------------------------ responses
class TestResponses:
    def test_api_responses_are_never_cached(self, client):
        assert client.get("/api/people", ADMIN).headers["Cache-Control"] == "no-store"

    def test_api_errors_are_json_and_page_errors_are_html(self, client):
        r = client.get("/api/people/999/items", ADMIN)
        assert r.status_code == 404 and r.json == {"error": "No such list."}
        r = client.get("/nope", ADMIN)
        assert r.status_code == 404 and r.mimetype == "text/html"

    def test_html_error_page_escapes_its_description(self, client):
        raw = "<script>alert(1)</script> & <b>"
        with wishlist.app.test_request_context("/nope"):
            body, code = wishlist.err(Forbidden(raw))
        assert code == 403 and "<script>" not in body and "<b>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; &lt;b&gt;" in body
        # JSON errors for /api/ carry the text as is (JSON encoding handles it)
        with wishlist.app.test_request_context("/api/nope"):
            resp, code = wishlist.err(Forbidden(raw))
        assert code == 403 and resp.json == {"error": raw}

    def test_static_files_need_sign_in(self, client):
        for path in ("/", "/static/app.js", "/static/manifest.json"):
            assert client.c.get(path, environ_base={"REMOTE_ADDR": "8.8.8.8"}).status_code == 403
            assert client.get(path, "anyone@example.com").status_code == 200

    @pytest.mark.parametrize("path", ["/static/../app.py", "/static/%2e%2e/app.py", "/static/..%2fapp.py",
                                      "/photos/../wishlist.db"])
    def test_no_path_traversal(self, client, path):
        assert client.get(path, ADMIN).status_code == 404

    def test_hardening_headers_on_every_response(self, client):
        for r in (client.get("/api/me", ADMIN), client.get("/api/me"), client.c.get("/healthz")):
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["Referrer-Policy"] == "no-referrer"
            csp = r.headers["Content-Security-Policy"]
            assert "script-src 'self'" in csp and "unsafe-eval" not in csp

    def test_token_helper_round_trips(self, client):
        # guards the test harness itself: a valid token for another email is that email
        assert client.get("/api/me", "a@example.com").json["email"] == "a@example.com"
        assert token("a@example.com") != token("b@example.com")
