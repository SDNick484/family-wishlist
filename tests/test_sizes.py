"""The per-person "sizes and preferences" note."""
from conftest import ADMIN, LAN_IP

SHOPPER = "jordan@example.com"
OWNER = "sam@example.com"  # not a member, so a shopper whose own tab this is


def about_of(client, pid, email=ADMIN):
    return {p["id"]: p for p in client.get("/api/people", email).json}[pid]["about"]


def test_defaults_to_empty(client, people):
    assert about_of(client, people["Alex"]) == ""


def test_set_and_clear(client, people):
    pid = people["Alex"]
    note = "Shirt: M\nShoes: 9\nLikes green"
    assert client.patch(f"/api/people/{pid}", ADMIN, json={"about": note}).status_code == 200
    assert about_of(client, pid) == note
    assert client.patch(f"/api/people/{pid}", ADMIN, json={"about": "   "}).status_code == 200
    assert about_of(client, pid) == ""


def test_other_fields_leave_it_alone(client, people):
    pid = people["Alex"]
    client.patch(f"/api/people/{pid}", ADMIN, json={"about": "Size S"})
    client.patch(f"/api/people/{pid}", ADMIN, json={"name": "Alexis", "color": "#112233"})
    assert about_of(client, pid) == "Size S"


def test_too_long_is_cut(client, people):
    pid = people["Alex"]
    assert client.patch(f"/api/people/{pid}", ADMIN, json={"about": "x" * 1500}).status_code == 200
    assert about_of(client, pid) == "x" * 1000


def test_non_text_is_400(client, people):
    pid = people["Alex"]
    for bad in (5, ["a"], {"a": 1}, True):
        r = client.patch(f"/api/people/{pid}", ADMIN, json={"about": bad})
        assert r.status_code == 400, bad
    assert client.post("/api/people", ADMIN, json={"name": "Jo", "about": 5}).status_code == 400
    assert about_of(client, pid) == ""


def test_bad_about_changes_nothing_else(client, people):
    pid = people["Alex"]
    r = client.patch(f"/api/people/{pid}", ADMIN, json={"name": "Renamed", "about": 5})
    assert r.status_code == 400
    assert "Renamed" not in [p["name"] for p in client.get("/api/people", ADMIN).json]


def test_add_person_with_about(client):
    r = client.post("/api/people", ADMIN, json={"name": "Jo", "about": "  Size L  "})
    assert r.status_code == 201
    assert about_of(client, r.json["id"]) == "Size L"
    r = client.post("/api/people", ADMIN, json={"name": "Ky"})
    assert about_of(client, r.json["id"]) == ""


def test_shoppers_cannot_set_it(client, people):
    pid = people["Alex"]
    client.patch(f"/api/people/{pid}", ADMIN, json={"about": "Size S"})
    assert client.patch(f"/api/people/{pid}", SHOPPER, json={"about": "hacked"}).status_code == 403
    assert client.post("/api/people", SHOPPER, json={"name": "Jo", "about": "x"}).status_code == 403
    assert about_of(client, pid, SHOPPER) == "Size S"  # but they can read it


def test_lan_users_are_editors(client, people):
    pid = people["Alex"]
    r = client.lan("patch", f"/api/people/{pid}", json={"about": "From the LAN"}, headers={"X-Wishlist": "1"})
    assert r.status_code == 200
    assert about_of(client, pid) == "From the LAN"


def test_the_owner_sees_their_own_note(client, people):
    pid = people["Alex"]
    client.patch(f"/api/people/{pid}", ADMIN, json={"owner_email": OWNER, "about": "Size M, loves teal"})
    mine = {p["id"]: p for p in client.get("/api/people", OWNER).json}[pid]
    assert mine["is_me"] is True
    assert mine["about"] == "Size M, loves teal"
    # still no gift state on their own tab
    assert not {"bought", "reserved", "remaining"} & set(mine)
