"""A "wants N" quantity on items: each purchase and reservation counts units toward it, per buyer.
Spoiler cases (the owner sees the quantity, never progress toward it) are in TestSpoilersMore."""
import csv
import io
import sqlite3

import pytest

import app as wishlist
from conftest import ADMIN
from test_app import add
from test_lists import ALEX, GRANDMA, feed, history, idea, items_of, owned, tab  # noqa: F401 (owned: fixture)

UNCLE = "uncle@example.com"
AUNT = "aunt@example.com"


def item(client, pid, iid, email=ADMIN):
    return {i["id"]: i for i in items_of(client, pid, email)}.get(iid)


def buy(client, iid, email=GRANDMA, **body):
    return client.post(f"/api/items/{iid}/purchase", email, json=body)


def hold(client, iid, email=GRANDMA, **body):
    return client.post(f"/api/items/{iid}/reserve", email, json=body)


def claims_table():
    con = sqlite3.connect(wishlist.DB_PATH)
    try:
        return con.execute("SELECT item_id, kind, units, by_name, by_email FROM item_claims ORDER BY id").fetchall()
    finally:
        con.close()


def columns(iid):
    con = sqlite3.connect(wishlist.DB_PATH)
    try:
        return con.execute("SELECT quantity, purchased, purchased_by, reserved_by FROM items WHERE id = ?",
                           (iid,)).fetchone()
    finally:
        con.close()


def progress(i):
    return i["bought_count"], i["reserved_count"], i["purchased"]


@pytest.fixture
def mugs(client, people):
    """Four mugs on Alex's tab, $5 each."""
    return add(client, people["Alex"], name="Mug", price=5, quantity=4).json["id"]


class TestQuantityField:
    def test_defaults_to_one_and_stores_null(self, client, people):
        r = add(client, people["Alex"])
        assert r.status_code == 201 and r.json["quantity"] == 1
        assert columns(r.json["id"])[0] is None
        one = add(client, people["Alex"], quantity=1).json["id"]
        assert columns(one)[0] is None

    def test_accepts_whole_numbers_from_1_to_99(self, client, people):
        for q in (2, 4, 99):
            r = add(client, people["Alex"], quantity=q)
            assert r.status_code == 201 and r.json["quantity"] == q
            assert columns(r.json["id"])[0] == q

    @pytest.mark.parametrize("bad", [0, -1, 100, 2.5, "4", True, None, [2], {"n": 2}])
    def test_anything_else_is_400(self, client, people, bad):
        r = add(client, people["Alex"], quantity=bad)
        assert r.status_code == 400 and "Quantity" in r.json["error"]
        iid = add(client, people["Alex"]).json["id"]
        assert client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": bad}).status_code == 400

    def test_edit_sets_and_clears_it(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        assert client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 3}).json["quantity"] == 3
        assert client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 1}).json["quantity"] == 1
        assert columns(iid)[0] is None

    def test_secret_ideas_can_want_several(self, client, people):
        r = idea(client, people["Alex"], quantity=2)
        assert r.status_code == 201 and r.json["quantity"] == 2

    def test_single_items_report_their_state_as_counts(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        assert progress(item(client, people["Alex"], iid)) == (0, 0, False)
        hold(client, iid)
        assert progress(item(client, people["Alex"], iid)) == (0, 1, False)
        buy(client, iid)
        i = item(client, people["Alex"], iid)
        assert progress(i) == (1, 0, True) and i["claims"] == []
        assert claims_table() == []  # an item that wants one never touches the claims table


class TestPurchases:
    def test_each_purchase_counts_until_all_are_bought(self, client, people, mugs):
        r = buy(client, mugs, count=2, by="Grandma")
        assert r.status_code == 200 and progress(r.json) == (2, 0, False)
        assert r.json["claims"][0] | {"at": 0, "id": 0} == {"id": 0, "kind": "purchase", "by": "Grandma",
                                                              "count": 2, "at": 0, "mine": True}
        r = buy(client, mugs, UNCLE, count=2, by="Uncle")
        assert progress(r.json) == (4, 0, True)
        assert r.json["purchased_by"] == "Grandma, Uncle" and r.json["mine"] is True
        assert [(c["by"], c["count"], c["mine"]) for c in r.json["claims"]] == [("Grandma", 2, False), ("Uncle", 2, True)]
        r = buy(client, mugs, AUNT)
        assert r.status_code == 400 and r.json["error"] == "All 4 are already bought or reserved."

    def test_one_unit_by_default_and_never_more_than_are_left(self, client, people, mugs):
        assert progress(buy(client, mugs).json) == (1, 0, False)
        r = buy(client, mugs, UNCLE, count=4)
        assert r.status_code == 400 and r.json["error"] == "Only 3 left to get."
        assert progress(item(client, people["Alex"], mugs)) == (1, 0, False)

    def test_the_same_buyer_adds_up_in_one_claim(self, client, people, mugs):
        buy(client, mugs, count=1, by="Grandma")
        r = buy(client, mugs, count=2, by="Nana")
        assert [(c["by"], c["count"]) for c in r.json["claims"]] == [("Nana", 3)]
        assert len(claims_table()) == 1

    @pytest.mark.parametrize("bad", [0, 100, "2", 1.5, True, [1]])
    def test_bad_count_is_400(self, client, people, mugs, bad):
        for path in ("purchase", "reserve"):
            r = client.post(f"/api/items/{mugs}/{path}", GRANDMA, json={"count": bad})
            assert r.status_code == 400 and "count" in r.json["error"]
        assert claims_table() == []

    def test_count_is_ignored_on_an_item_that_wants_one(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        r = buy(client, iid, count=3, by="Grandma")
        assert r.status_code == 200 and progress(r.json) == (1, 0, True) and r.json["purchased_by"] == "Grandma"

    def test_undo_takes_back_only_the_callers_purchase(self, client, people, mugs):
        buy(client, mugs, count=2, by="Grandma")
        buy(client, mugs, UNCLE, count=1, by="Uncle")
        r = buy(client, mugs, purchased=False)
        assert r.status_code == 200 and progress(r.json) == (1, 0, False)
        assert [c["by"] for c in r.json["claims"]] == ["Uncle"]

    def test_only_the_buyer_or_an_editor_can_undo_a_given_purchase(self, client, people, mugs):
        uncle = buy(client, mugs, UNCLE, by="Uncle").json["claims"][0]["id"]
        r = buy(client, mugs, purchased=False)  # Grandma bought nothing
        assert r.status_code == 403
        r = buy(client, mugs, purchased=False, claim_id=uncle)
        assert r.status_code == 403
        assert progress(item(client, people["Alex"], mugs)) == (1, 0, False)
        # an editor has to say whose, and then may undo anyone's
        r = buy(client, mugs, ADMIN, purchased=False)
        assert r.status_code == 400 and "claim_id" in r.json["error"]
        r = buy(client, mugs, ADMIN, purchased=False, claim_id=uncle)
        assert r.status_code == 200 and progress(r.json) == (0, 0, False)
        # nothing left to undo is harmless for an editor, as on an item that wants one
        r = buy(client, mugs, ADMIN, purchased=False)
        assert r.status_code == 200 and progress(r.json) == (0, 0, False)

    def test_claim_id_must_name_a_claim_of_that_kind(self, client, people, mugs):
        held = hold(client, mugs, by="Grandma").json["claims"][0]["id"]
        assert buy(client, mugs, purchased=False, claim_id="1").status_code == 400
        r = buy(client, mugs, purchased=False, claim_id=held)  # a reservation, not a purchase
        assert r.status_code == 400 and r.json["error"] == "That has already been undone."
        assert buy(client, mugs, purchased=False, claim_id=99999).status_code == 400
        assert progress(item(client, people["Alex"], mugs)) == (0, 1, False)

    def test_lan_purchases_have_no_email_and_stay_separate(self, client, people, mugs):
        lan = {"headers": {"X-Wishlist": "1"}}
        client.lan("post", f"/api/items/{mugs}/purchase", json={"by": "Kitchen"}, **lan)
        r = client.lan("post", f"/api/items/{mugs}/purchase", json={"by": "Kitchen", "count": 2}, **lan)
        assert [(c["by"], c["count"], c["mine"]) for c in r.json["claims"]] == [("Kitchen", 1, False), ("Kitchen", 2, False)]
        # LAN_ROLE=editor in the tests: undoing needs a claim_id
        assert client.lan("post", f"/api/items/{mugs}/purchase", json={"purchased": False}, **lan).status_code == 400
        first = r.json["claims"][0]["id"]
        r = client.lan("post", f"/api/items/{mugs}/purchase", json={"purchased": False, "claim_id": first}, **lan)
        assert r.status_code == 200 and progress(r.json) == (2, 0, False)


class TestReservations:
    def test_reservations_hold_units_and_never_exceed_the_quantity(self, client, people, mugs):
        r = hold(client, mugs, count=3, by="Grandma")
        assert r.status_code == 200 and progress(r.json) == (0, 3, False)
        assert r.json["reserved_by"] == "Grandma" and r.json["reserved_mine"] is True
        r = buy(client, mugs, UNCLE, count=2)
        assert r.status_code == 400 and r.json["error"] == "Only 1 left to get."
        assert progress(buy(client, mugs, UNCLE).json) == (1, 3, False)
        r = hold(client, mugs, AUNT)
        assert r.status_code == 400 and r.json["error"] == "All 4 are already bought or reserved."

    def test_buying_uses_up_your_own_reservation_first(self, client, people, mugs):
        hold(client, mugs, count=2)
        hold(client, mugs, UNCLE, count=2)
        # with no count, buying takes what you reserved
        r = buy(client, mugs)
        assert progress(r.json) == (2, 2, False)
        assert [(c["kind"], c["by"]) for c in r.json["claims"]] == [("reserve", "Uncle"), ("purchase", "Grandma")]
        # part of a reservation: the rest stays held
        r = buy(client, mugs, UNCLE, count=1)
        assert progress(r.json) == (3, 1, False)
        assert {(c["kind"], c["count"]) for c in r.json["claims"] if c["mine"]} == {("reserve", 1), ("purchase", 1)}
        # your own reservation counts as yours to buy, even though nothing else is free
        r = buy(client, mugs, UNCLE, count=2)
        assert r.status_code == 400 and r.json["error"] == "Only 1 left to get."
        assert progress(buy(client, mugs, UNCLE, count=1).json) == (4, 0, True)

    def test_release_drops_the_callers_whole_reservation(self, client, people, mugs):
        hold(client, mugs, count=1)
        hold(client, mugs, count=1)  # adds up: two units in one claim
        hold(client, mugs, UNCLE)
        r = hold(client, mugs, reserved=False)
        assert r.status_code == 200 and progress(r.json) == (0, 1, False)
        assert [c["by"] for c in r.json["claims"]] == ["Uncle"]

    def test_only_the_reserver_or_an_editor_can_release(self, client, people, mugs):
        held = hold(client, mugs, UNCLE).json["claims"][0]["id"]
        assert hold(client, mugs, reserved=False).status_code == 403
        assert hold(client, mugs, reserved=False, claim_id=held).status_code == 403
        assert hold(client, mugs, ADMIN, reserved=False).status_code == 400
        assert progress(hold(client, mugs, ADMIN, reserved=False, claim_id=held).json) == (0, 0, False)


class TestQuantityChanges:
    def test_wanting_more_keeps_an_earlier_purchase_as_one_unit(self, client, people):
        alex = people["Alex"]
        iid = add(client, alex, name="Socks").json["id"]
        buy(client, iid, by="Grandma")
        r = client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 3})
        assert r.status_code == 200 and progress(r.json) == (1, 0, False)
        assert columns(iid) == (3, 0, None, None)
        mine = item(client, alex, iid, GRANDMA)
        assert [(c["kind"], c["by"], c["count"], c["mine"]) for c in mine["claims"]] == [("purchase", "Grandma", 1, True)]
        assert mine["mine"] is True and mine["purchased_at"] is not None
        assert progress(buy(client, iid, UNCLE, count=2).json) == (3, 0, True)

    def test_wanting_more_keeps_an_earlier_reservation(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        hold(client, iid, by="Grandma")
        client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 2})
        assert progress(item(client, people["Alex"], iid)) == (0, 1, False)
        assert progress(buy(client, iid).json) == (1, 0, False)  # the reserver buys their unit

    def test_wanting_one_again_keeps_every_claim(self, client, people, mugs):
        buy(client, mugs, count=2)
        r = client.patch(f"/api/items/{mugs}", ADMIN, json={"quantity": 1})
        assert r.json["quantity"] == 1 and progress(r.json) == (2, 0, True)
        assert r.json["claims"][0]["count"] == 2
        # once the claims are gone it is an ordinary item that wants one again
        buy(client, mugs, purchased=False)
        assert claims_table() == []
        r = buy(client, mugs, by="Grandma")
        assert progress(r.json) == (1, 0, True) and r.json["claims"] == [] and columns(mugs)[1] == 1

    def test_lowering_below_what_is_claimed_blocks_new_claims(self, client, people, mugs):
        hold(client, mugs, count=3)
        client.patch(f"/api/items/{mugs}", ADMIN, json={"quantity": 2})
        r = buy(client, mugs, UNCLE)
        assert r.status_code == 400 and r.json["error"] == "All 2 are already bought or reserved."
        assert progress(buy(client, mugs).json) == (3, 0, True)  # the reserver can still buy theirs


class TestOwnerRemoval:
    def test_owner_removal_keeps_claims_and_the_last_undo_deletes(self, client, owned, people):
        iid = add(client, owned, name="Mug", quantity=3).json["id"]
        buy(client, iid, by="Grandma")
        hold(client, iid, UNCLE, by="Uncle")
        assert client.delete(f"/api/items/{iid}", ALEX).json == {"ok": True}
        i = item(client, owned, iid, GRANDMA)
        assert i["removed_by_owner"] is True and progress(i) == (1, 1, False)
        # nobody can claim more of something they took off the list; the reserver may still buy theirs
        r = buy(client, iid, AUNT)
        assert r.status_code == 400 and "taken off the list" in r.json["error"]
        assert hold(client, iid, AUNT).status_code == 400
        assert buy(client, iid, UNCLE, count=2).status_code == 400
        assert progress(buy(client, iid, UNCLE).json) == (2, 0, False)
        assert buy(client, iid, purchased=False).status_code == 200
        assert buy(client, iid, UNCLE, purchased=False).json == {"deleted": True}
        assert item(client, owned, iid, GRANDMA) is None and claims_table() == []

    def test_owner_deleting_an_unclaimed_item_really_deletes(self, client, owned):
        iid = add(client, owned, quantity=3).json["id"]
        client.delete(f"/api/items/{iid}", ALEX)
        assert item(client, owned, iid, GRANDMA) is None


class TestArchive:
    def test_only_a_fully_bought_item_can_be_archived(self, client, people, mugs):
        buy(client, mugs, count=3)
        r = client.post(f"/api/items/{mugs}/archive", ADMIN)
        assert r.status_code == 400 and r.json["error"] == "Only items bought in full (4) can be archived."
        buy(client, mugs, UNCLE)
        r = client.post(f"/api/items/{mugs}/archive", ADMIN)
        assert r.status_code == 200 and r.json["archived_at"]
        assert client.post(f"/api/items/{mugs}/archive", ADMIN, json={"archived": False}).json["archived_at"] is None

    def test_archive_all_takes_whole_items_only(self, client, people, mugs):
        alex = people["Alex"]
        done = add(client, alex, name="Socks", quantity=2).json["id"]
        single = add(client, alex, name="Kite").json["id"]
        buy(client, mugs, count=3)
        buy(client, done, count=2)
        buy(client, single)
        assert client.post(f"/api/people/{alex}/archive", ADMIN).json == {"archived": 2}
        assert [i["name"] for i in items_of(client, alex)] == ["Mug"]
        assert {i["name"] for i in history(client, alex)} == {"Socks", "Kite"}

    def test_the_owner_sees_every_giver_once_archived(self, client, owned):
        iid = add(client, owned, name="Mug", quantity=2).json["id"]
        buy(client, iid, by="Grandma")
        buy(client, iid, UNCLE, by="Uncle")
        client.post(f"/api/items/{iid}/archive", ADMIN)
        [given] = history(client, owned, ALEX)
        assert given["purchased_by"] == "Grandma, Uncle" and [c["by"] for c in given["claims"]] == ["Grandma", "Uncle"]

    def test_archived_items_take_no_claims(self, client, people, mugs):
        buy(client, mugs, count=4)
        client.post(f"/api/items/{mugs}/archive", ADMIN)
        for r in (buy(client, mugs, purchased=False), hold(client, mugs, UNCLE)):
            assert r.status_code == 400


class TestCounts:
    def test_tab_counts_follow_units(self, client, people, mugs):
        alex = people["Alex"]
        add(client, alex, name="Kite", price=10)
        t = tab(client, alex, GRANDMA)
        assert (t["count"], t["bought"], t["reserved"], t["remaining"]) == (2, 0, 0, 30)
        buy(client, mugs, count=2)
        hold(client, mugs, UNCLE)
        t = tab(client, alex, GRANDMA)
        assert (t["count"], t["bought"], t["reserved"], t["remaining"]) == (2, 0, 1, 20)
        buy(client, mugs, UNCLE)
        buy(client, mugs, AUNT)
        t = tab(client, alex, GRANDMA)
        assert (t["count"], t["bought"], t["reserved"], t["remaining"]) == (2, 1, 0, 10)


class TestExport:
    def rows(self, client, email=ADMIN):
        r = client.get("/api/export.csv", email)
        return {row["name"]: row for row in csv.DictReader(io.StringIO(r.get_data(as_text=True)))}

    def test_status_and_who_has_how_many(self, client, people, mugs):
        alex = people["Alex"]
        socks = add(client, alex, name="Socks", quantity=2).json["id"]
        held = add(client, alex, name="Held", quantity=3).json["id"]
        add(client, alex, name="Open", quantity=5)
        buy(client, mugs, count=2, by="Sam")
        buy(client, mugs, UNCLE, by="Jordan")
        hold(client, mugs, AUNT, by="Alex")
        buy(client, socks, count=2, by="Sam")
        hold(client, held, by="Jordan")
        rows = self.rows(client)
        mug = rows["Mug"]
        assert (mug["status"], mug["purchased_by"], mug["reserved_by"]) == ("3 of 4 purchased", "Sam (2), Jordan (1)",
                                                                         "Alex (1)")
        assert (rows["Socks"]["status"], rows["Socks"]["purchased_by"]) == ("purchased", "Sam (2)")
        assert (rows["Held"]["status"], rows["Held"]["reserved_by"]) == ("reserved", "Jordan (1)")
        assert (rows["Open"]["status"], rows["Open"]["purchased_by"], rows["Open"]["reserved_by"]) == ("wanted", "", "")


class TestFeed:
    """Items that want several are left out of the companion feed: its contract has no quantities."""

    @pytest.fixture
    def feed_on(self, monkeypatch):
        monkeypatch.setattr(wishlist, "FEED_TOKEN", "feed-test-token-0123456789")
        monkeypatch.setattr(wishlist, "FEED_PEOPLE", {"alex"})

    def listed(self, client):
        r = feed(client, "get", "/api/feed", bearer="feed-test-token-0123456789")
        r2 = feed(client, "get", "/api/feed?archived=1", bearer="feed-test-token-0123456789")
        return ({i["name"] for p in r.json["people"] for i in p["items"]},
                {i["name"] for p in r2.json["people"] for i in p["items"]})

    def write(self, client, iid, what, body):
        return feed(client, "post", f"/api/feed/items/{iid}/{what}", body, bearer="feed-test-token-0123456789")

    def test_only_items_that_want_one_are_listed(self, client, people, mugs, feed_on):
        add(client, people["Alex"], name="Kite", quantity=1)
        gift = add(client, people["Alex"], name="Gift", quantity=2).json["id"]
        buy(client, gift, count=2)
        client.post(f"/api/items/{gift}/archive", ADMIN)
        assert self.listed(client) == ({"Kite"}, {"Kite"})

    def test_writes_answer_like_an_unknown_id(self, client, people, mugs, feed_on):
        for what, body in (("reserve", {"by": "Aunt"}), ("reserve", {"by": None}),
                           ("purchase", {"by": "Aunt"}), ("purchase", {"purchased": False})):
            a, b = self.write(client, mugs, what, body), self.write(client, 99999, what, body)
            assert (a.status_code, a.get_data()) == (b.status_code, b.get_data()) and a.status_code == 404
        assert claims_table() == [] and progress(item(client, people["Alex"], mugs)) == (0, 0, False)

    def test_an_item_leaves_the_feed_when_it_starts_wanting_several(self, client, people, feed_on):
        iid = add(client, people["Alex"], name="Kite").json["id"]
        assert self.write(client, iid, "purchase", {"by": "Aunt"}).status_code == 200
        client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 2})
        assert self.listed(client) == (set(), set())
        assert self.write(client, iid, "purchase", {"purchased": False}).status_code == 404
        # the feed's purchase is kept as a claim of one, without an email
        assert claims_table() == [(iid, "purchase", 1, "Aunt", None)]
        # lowered to one and with no claims left, it is an ordinary item again, back in the feed
        client.patch(f"/api/items/{iid}", ADMIN, json={"quantity": 1})
        assert self.listed(client) == (set(), set())
        claim = item(client, people["Alex"], iid)["claims"][0]["id"]
        buy(client, iid, ADMIN, purchased=False, claim_id=claim)
        assert self.listed(client) == ({"Kite"}, {"Kite"})


class TestCascades:
    def test_transfer_keeps_the_claims(self, client, people, mugs):
        buy(client, mugs, count=2, by="Grandma")
        hold(client, mugs, UNCLE, by="Uncle")
        assert client.post(f"/api/items/{mugs}/transfer", ADMIN, json={"person_id": people["Sam"]}).json == {"ok": True}
        i = item(client, people["Sam"], mugs, GRANDMA)
        assert progress(i) == (2, 1, False) and [c["mine"] for c in i["claims"]] == [True, False]
        assert progress(buy(client, mugs, purchased=False).json) == (0, 1, False)

    def test_deleting_the_item_or_its_tab_deletes_the_claims(self, client, people, mugs):
        buy(client, mugs, count=2)
        client.delete(f"/api/items/{mugs}", ADMIN)
        assert claims_table() == []
        other = add(client, people["Sam"], quantity=2).json["id"]
        buy(client, other)
        client.delete(f"/api/people/{people['Sam']}", ADMIN)
        assert claims_table() == []
