"""PUT /api/people/<pid>/order (drag to reorder) and the direction check on POST /api/items/<iid>/move."""
import pytest

from conftest import ADMIN
from test_app import add
from test_lists import GRANDMA, items_of, order

CHANGED = {"error": "The list changed. Refresh and try again."}


@pytest.fixture
def abcd(client, people):
    pid = people["Alex"]
    return pid, {n: add(client, pid, name=n).json["id"] for n in "ABCD"}


def put_order(client, pid, ids, email=ADMIN):
    return client.put(f"/api/people/{pid}/order", email, json={"ids": ids})


def positions(client, pid):
    return [(i["name"], i["position"]) for i in sorted(items_of(client, pid), key=lambda i: (i["position"], i["id"]))]


class TestReorder:
    def test_sets_the_whole_order_in_one_request(self, client, abcd):
        pid, ids = abcd
        r = put_order(client, pid, [ids["C"], ids["A"], ids["D"], ids["B"]])
        assert (r.status_code, r.json) == (200, {"ok": True})
        assert positions(client, pid) == [("C", 0), ("A", 1), ("D", 2), ("B", 3)]

    def test_the_same_order_again_changes_nothing(self, client, abcd):
        pid, ids = abcd
        assert put_order(client, pid, [ids[n] for n in "ABCD"]).status_code == 200
        assert order(client, pid) == list("ABCD")

    def test_only_that_tab_changes(self, client, people, abcd):
        pid, ids = abcd
        other = [add(client, people["Sam"], name=n).json["id"] for n in "XY"]
        put_order(client, pid, [ids[n] for n in "DCBA"])
        assert order(client, people["Sam"]) == ["X", "Y"]
        assert put_order(client, people["Sam"], other[::-1]).status_code == 200
        assert (order(client, pid), order(client, people["Sam"])) == (list("DCBA"), ["Y", "X"])

    def test_an_empty_tab_takes_an_empty_list(self, client, people):
        assert put_order(client, people["Jordan"], []).status_code == 200

    @pytest.mark.parametrize("make", [
        lambda ids: [ids["A"], ids["B"], ids["C"]],                          # one missing
        lambda ids: [ids["A"], ids["B"], ids["C"], ids["C"]],                # duplicated, same length
        lambda ids: [ids["A"], ids["B"], ids["C"], ids["D"], ids["D"]],      # duplicated
        lambda ids: [ids["A"], ids["B"], ids["C"], ids["D"], 99999],         # extra, nonexistent
        lambda ids: [ids["A"], ids["B"], ids["C"], 99999],                   # nonexistent instead of one
        lambda ids: [ids["A"], ids["B"], ids["C"], str(ids["D"])],           # not an int
        lambda ids: [ids["A"], ids["B"], ids["C"], float(ids["D"])],
        lambda ids: [ids["A"], ids["B"], ids["C"], None],
        lambda ids: [ids["A"], ids["B"], ids["C"], [ids["D"]]],
        lambda ids: {"0": ids["A"]},                                         # not a list
        lambda ids: ",".join(str(i) for i in ids.values()),
        lambda ids: None,
    ])
    def test_anything_but_exactly_the_tab_ids_is_one_400(self, client, abcd, make):
        pid, ids = abcd
        r = put_order(client, pid, make(ids))
        assert (r.status_code, r.json) == (400, CHANGED)
        assert order(client, pid) == list("ABCD")

    def test_booleans_are_not_ids(self, client, abcd):
        # True == 1 in Python, so a set comparison alone would accept it
        pid, ids = abcd
        assert ids["A"] == 1
        r = put_order(client, pid, [True, ids["B"], ids["C"], ids["D"]])
        assert (r.status_code, r.json) == (400, CHANGED)

    def test_missing_ids_or_a_bad_body(self, client, abcd):
        pid, _ = abcd
        r = client.put(f"/api/people/{pid}/order", ADMIN, json={})
        assert (r.status_code, r.json) == (400, CHANGED)
        assert client.put(f"/api/people/{pid}/order", ADMIN, json=[1, 2]).status_code == 400

    def test_ids_from_another_tab_are_refused(self, client, people, abcd):
        pid, ids = abcd
        sam = add(client, people["Sam"], name="X").json["id"]
        r = put_order(client, pid, [ids["A"], ids["B"], ids["C"], sam])
        assert (r.status_code, r.json) == (400, CHANGED)

    def test_unknown_tab_is_404(self, client, people):
        assert client.put("/api/people/999/order", ADMIN, json={"ids": []}).status_code == 404

    def test_shoppers_get_403(self, client, abcd):
        pid, ids = abcd
        r = put_order(client, pid, [ids[n] for n in "DCBA"], GRANDMA)
        assert r.status_code == 403
        assert order(client, pid) == list("ABCD")

    def test_needs_the_csrf_header(self, client, abcd):
        pid, ids = abcd
        r = client.put(f"/api/people/{pid}/order", ADMIN, json={"ids": [ids[n] for n in "DCBA"]}, csrf=False)
        assert r.status_code == 400
        assert order(client, pid) == list("ABCD")

    def test_purchased_items_are_part_of_the_order(self, client, abcd):
        pid, ids = abcd
        client.post(f"/api/items/{ids['B']}/purchase", GRANDMA, json={"by": "Grandma"})
        assert put_order(client, pid, [ids[n] for n in "ACD"]).status_code == 400
        assert put_order(client, pid, [ids[n] for n in "DBCA"]).status_code == 200
        assert order(client, pid) == list("DBCA")

    def test_archived_items_are_not_part_of_the_order_and_stay_untouched(self, client, abcd):
        pid, ids = abcd
        client.post(f"/api/items/{ids['B']}/purchase", GRANDMA, json={"by": "Grandma"})
        client.post(f"/api/items/{ids['B']}/archive", ADMIN)
        before = client.get(f"/api/people/{pid}/history", ADMIN).json["items"]
        r = put_order(client, pid, [ids[n] for n in "ABCD"])
        assert (r.status_code, r.json) == (400, CHANGED)
        assert put_order(client, pid, [ids[n] for n in "DCA"]).status_code == 200
        assert order(client, pid) == list("DCA")
        assert client.get(f"/api/people/{pid}/history", ADMIN).json["items"] == before

    def test_a_lan_editor_reorders_too(self, client, abcd):
        pid, ids = abcd
        r = client.lan("put", f"/api/people/{pid}/order", json={"ids": [ids[n] for n in "BADC"]},
                       headers={"X-Wishlist": "1"})
        assert r.status_code == 200
        assert order(client, pid) == list("BADC")


class TestMoveDirection:
    @pytest.mark.parametrize("body", [{"dir": "sideways"}, {"dir": "UP"}, {"dir": None}, {"dir": 1}, {}])
    def test_unknown_direction_is_a_400(self, client, abcd, body):
        pid, ids = abcd
        r = client.post(f"/api/items/{ids['B']}/move", ADMIN, json=body)
        assert r.status_code == 400 and r.json["error"]
        assert order(client, pid) == list("ABCD")

    def test_up_and_down_still_work(self, client, abcd):
        pid, ids = abcd
        assert client.post(f"/api/items/{ids['B']}/move", ADMIN, json={"dir": "down"}).status_code == 200
        assert client.post(f"/api/items/{ids['D']}/move", ADMIN, json={"dir": "up"}).status_code == 200
        assert order(client, pid) == list("ACDB")
