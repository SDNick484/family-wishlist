"""Moving an item to another tab: POST /api/items/<id>/transfer (spoiler cases are in TestSpoilersMore)."""
import pytest

from conftest import ADMIN
from test_app import add, png
from test_lists import ALEX, GRANDMA, idea, items_of, order, reserve, tab


def transfer(client, iid, pid, email=ADMIN, **kw):
    return client.post(f"/api/items/{iid}/transfer", email, json={"person_id": pid}, **kw)


def on(client, pid, iid, email=ADMIN):
    return {i["id"]: i for i in items_of(client, pid, email)}.get(iid)


class TestTransfer:
    def test_moves_the_item_and_answers_only_ok(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        iid = add(client, alex, name="Kite", price=7, notes="red", occasion="Birthday", priority=1,
                  url="example.com/kite").json["id"]
        before = on(client, alex, iid)
        r = transfer(client, iid, sam)
        assert (r.status_code, r.json) == (200, {"ok": True})
        assert on(client, alex, iid) is None
        after = on(client, sam, iid)
        assert after["person_id"] == sam
        same = ("id", "name", "kind", "url", "store", "price", "priority", "notes", "occasion", "created_at",
                "created_by", "photo_url")
        assert {k: after[k] for k in same} == {k: before[k] for k in same}
        assert (tab(client, alex, ADMIN)["count"], tab(client, sam, ADMIN)["count"]) == (0, 1)

    def test_keeps_purchase_reservation_and_secret(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        bought = add(client, alex, name="Bought", price=40).json["id"]
        held = add(client, alex, name="Held", price=5).json["id"]
        surprise = idea(client, alex, name="Surprise").json["id"]
        client.post(f"/api/items/{bought}/purchase", GRANDMA, json={"by": "Grandma"})
        reserve(client, held, by="Aunt")
        keys = ("purchased", "purchased_by", "purchased_at", "reserved_by", "reserved_at", "secret",
                "created_by")
        before = {i: {k: on(client, alex, i)[k] for k in keys} for i in (bought, held, surprise)}
        for iid in (bought, held, surprise):
            assert transfer(client, iid, sam).status_code == 200
        assert {i: {k: on(client, sam, i)[k] for k in keys} for i in (bought, held, surprise)} == before
        # the buyer and reserver still see it as theirs, and can undo it on the new tab
        assert on(client, sam, bought, GRANDMA)["mine"] is True
        assert on(client, sam, surprise, GRANDMA)["my_idea"] is True
        t = tab(client, sam, ADMIN)
        assert (t["count"], t["bought"], t["reserved"]) == (3, 1, 1)
        undo = client.post(f"/api/items/{bought}/purchase", GRANDMA, json={"purchased": False})
        assert undo.status_code == 200 and undo.json["person_id"] == sam

    def test_goes_to_the_end_of_the_new_tab(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        for name in ("A", "B", "C"):
            add(client, sam, name=name)
        c = next(i["id"] for i in items_of(client, sam) if i["name"] == "C")
        client.post(f"/api/items/{c}/move", ADMIN, json={"dir": "up"})  # positions now 0, 1, 2 reassigned
        x = add(client, alex, name="X").json["id"]
        add(client, alex, name="Y")
        assert transfer(client, x, sam).status_code == 200
        assert order(client, sam) == ["A", "C", "B", "X"]
        assert on(client, sam, x)["position"] > max(i["position"] for i in items_of(client, sam) if i["id"] != x)
        # both tabs keep reordering normally
        client.post(f"/api/items/{x}/move", ADMIN, json={"dir": "up"})
        assert order(client, sam) == ["A", "C", "X", "B"]
        assert order(client, alex) == ["Y"]

    def test_counts_archived_items_when_placing_it_last(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        gift = add(client, sam, name="Gift").json["id"]
        client.post(f"/api/items/{gift}/purchase", GRANDMA, json={"by": "Grandma"})
        client.post(f"/api/items/{gift}/archive", ADMIN)
        add(client, sam, name="Open")
        x = add(client, alex, name="X").json["id"]
        transfer(client, x, sam)
        assert order(client, sam) == ["Open", "X"]

    def test_photo_follows_the_item(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        iid = add(client, alex).json["id"]
        url = client.upload(iid, png()).json["photo_url"]
        thumb = on(client, alex, iid)["thumb_url"]
        transfer(client, iid, sam)
        moved = on(client, sam, iid)
        assert (moved["photo_url"], moved["thumb_url"]) == (url, thumb)
        for u in (url, thumb):
            r = client.get(u, ADMIN)
            assert r.status_code == 200 and r.mimetype == "image/jpeg"

    def test_editor_may_move_onto_their_own_tab(self, client, people):
        alex, sam = people["Alex"], people["Sam"]
        client.patch(f"/api/people/{alex}", ADMIN, json={"owner_email": ALEX})
        client.put("/api/members", ADMIN, json={"email": ALEX, "display_name": "Alex", "role": "editor"})
        iid = add(client, sam, name="Mine really").json["id"]
        assert transfer(client, iid, alex, ALEX).json == {"ok": True}
        assert [i["name"] for i in items_of(client, alex, ALEX)] == ["Mine really"]

    def test_lan_editor_can_move(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        r = client.lan("post", f"/api/items/{iid}/transfer", json={"person_id": people["Jordan"]},
                       headers={"X-Wishlist": "1"})
        assert (r.status_code, r.json) == (200, {"ok": True})
        assert on(client, people["Jordan"], iid) is not None


class TestTransferRefusals:
    @pytest.fixture
    def kite(self, client, people):
        return add(client, people["Alex"], name="Kite").json["id"]

    def unmoved(self, client, people, iid):
        return on(client, people["Alex"], iid) is not None

    def test_same_tab_is_400(self, client, people, kite):
        r = transfer(client, kite, people["Alex"])
        assert (r.status_code, r.json) == (400, {"error": "It's already on that list."})

    def test_archived_item_is_400(self, client, people, kite):
        client.post(f"/api/items/{kite}/purchase", GRANDMA, json={"by": "Grandma"})
        client.post(f"/api/items/{kite}/archive", ADMIN)
        r = transfer(client, kite, people["Sam"])
        assert (r.status_code, r.json) == (400, {"error": "Archived items aren't on the list. Restore it first."})
        assert [i["id"] for i in client.get(f"/api/people/{people['Alex']}/history", ADMIN).json["items"]] == [kite]

    @pytest.mark.parametrize("state", ["purchase", "reserve"])
    def test_owner_removed_item_is_400(self, client, people, kite, state):
        client.patch(f"/api/people/{people['Alex']}", ADMIN, json={"owner_email": ALEX})
        client.put("/api/members", ADMIN, json={"email": ALEX, "display_name": "Alex", "role": "editor"})
        client.post(f"/api/items/{kite}/{state}", GRANDMA, json={"by": "Grandma"})
        client.delete(f"/api/items/{kite}", ALEX)
        r = transfer(client, kite, people["Sam"])
        assert (r.status_code, r.json) == (400, {"error": "Removed items can't be moved."})
        assert on(client, people["Alex"], kite)["removed_by_owner"] is True

    def test_missing_item_is_404(self, client, people):
        r = transfer(client, 99999, people["Sam"])
        assert (r.status_code, r.json) == (404, {"error": "No such item."})

    @pytest.mark.parametrize("pid", [99999, 0, -1, 2 ** 63, 2 ** 70])
    def test_missing_destination_is_404(self, client, people, kite, pid):
        r = transfer(client, kite, pid)
        assert (r.status_code, r.json) == (404, {"error": "No such list."})
        assert self.unmoved(client, people, kite)

    @pytest.mark.parametrize("body", [{}, {"person_id": None}, {"person_id": "2"}, {"person_id": 2.0},
                                      {"person_id": True}, {"person_id": [2]}, {"person_id": {"id": 2}}])
    def test_bad_person_id_is_400(self, client, people, kite, body):
        r = client.post(f"/api/items/{kite}/transfer", ADMIN, json=body)
        assert (r.status_code, r.json) == (400, {"error": "person_id must be a list id."})
        assert self.unmoved(client, people, kite)

    @pytest.mark.parametrize("data", [[1], "x", 5])
    def test_body_must_be_a_json_object(self, client, people, kite, data):
        r = client.post(f"/api/items/{kite}/transfer", ADMIN, json=data)
        assert r.status_code == 400 and self.unmoved(client, people, kite)

    def test_needs_the_csrf_header(self, client, people, kite):
        r = transfer(client, kite, people["Sam"], csrf=False)
        assert r.status_code == 400 and self.unmoved(client, people, kite)

    def test_shoppers_get_403(self, client, people, kite):
        r = transfer(client, kite, people["Sam"], GRANDMA)
        assert (r.status_code, r.json) == (403, {"error": "Only editors can do that."})
        # even the author of a secret idea, who may edit it, can't move it
        mine = idea(client, people["Alex"], name="Idea").json["id"]
        assert transfer(client, mine, people["Sam"], GRANDMA).status_code == 403
        assert self.unmoved(client, people, kite) and self.unmoved(client, people, mine)

    def test_lan_editor_cannot_see_or_move_secret_ideas(self, client, people):
        secret = idea(client, people["Alex"], name="Idea").json["id"]
        h = {"X-Wishlist": "1"}
        a = client.lan("post", f"/api/items/{secret}/transfer", json={"person_id": people["Sam"]}, headers=h)
        b = client.lan("post", "/api/items/99999/transfer", json={"person_id": people["Sam"]}, headers=h)
        assert (a.status_code, a.get_data()) == (b.status_code, b.get_data()) and a.status_code == 404
        assert self.unmoved(client, people, secret)

    def test_change_landing_in_between_leaves_it_in_place(self, client, people, kite, monkeypatch):
        # archived between the checks and the move: the guarded update matches nothing
        import app as wishlist
        real = wishlist.get_person

        def archive_then_get(pid):
            row = real(pid)
            if pid == people["Sam"]:
                wishlist.db().execute("UPDATE items SET purchased = 1, archived_at = 1 WHERE id = ?", (kite,))
                wishlist.db().commit()
            return row
        monkeypatch.setattr(wishlist, "get_person", archive_then_get)
        r = transfer(client, kite, people["Sam"])
        monkeypatch.undo()
        assert (r.status_code, r.json) == (400, {"error": "That item just changed. Refresh and try again."})
        assert [i["id"] for i in client.get(f"/api/people/{people['Alex']}/history", ADMIN).json["items"]] == [kite]
