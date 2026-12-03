"""GET /api/export.csv: every list as one CSV file, through the same visibility rules as the screen."""
import csv
import io
import time

import pytest

import app as wishlist
from conftest import ADMIN
from test_app import add

GRANDMA = "grandma@example.com"
COLUMNS = ["list", "name", "kind", "url", "store", "price", "priority", "occasion", "notes", "added_by",
           "added_on", "status", "reserved_by", "purchased_by", "purchased_on", "secret_idea"]


def export(client, email=ADMIN):
    r = client.get("/api/export.csv", email)
    assert r.status_code == 200
    return list(csv.DictReader(io.StringIO(r.get_data(as_text=True))))


class TestExport:
    def test_header_row(self, client, people):
        text = client.get("/api/export.csv", ADMIN).get_data(as_text=True)
        assert next(csv.reader(io.StringIO(text))) == COLUMNS
        assert len(list(csv.reader(io.StringIO(text)))) == 1

    def test_one_row_per_item_in_tab_order_with_all_columns(self, client, people):
        add(client, people["Sam"], name="Kite", kind="online", url="example.com/kite", price=12.5, priority=1,
            occasion="Birthday", notes="red, if possible")
        add(client, people["Alex"], name="Mug", kind="store", store="Corner Shop")
        add(client, people["Alex"], name="Book")
        rows = export(client)
        assert [(r["list"], r["name"]) for r in rows] == [("Alex", "Mug"), ("Alex", "Book"), ("Sam", "Kite")]
        kite = rows[2]
        assert (kite["kind"], kite["url"], kite["price"], kite["priority"], kite["occasion"], kite["notes"]) == (
            "online", "https://example.com/kite", "12.50", "1", "Birthday", "red, if possible")
        assert kite["status"] == "wanted" and kite["secret_idea"] == ""
        assert rows[0]["store"] == "Corner Shop" and rows[0]["price"] == ""
        assert set(kite) == set(COLUMNS)

    def test_added_by_and_dates_are_iso_dates_in_utc(self, client, people):
        iid = add(client, people["Alex"]).json["id"]
        client.post(f"/api/items/{iid}/purchase", GRANDMA, json={"by": "Grandma"})
        row = export(client)[0]
        today = time.strftime("%Y-%m-%d", time.gmtime())
        assert row["added_by"] and row["added_on"] == today and row["purchased_on"] == today

    def test_statuses_and_buyers(self, client, people):
        ids = {n: add(client, people["Alex"], name=n).json["id"] for n in ("Open", "Held", "Bought")}
        client.post(f"/api/items/{ids['Held']}/reserve", GRANDMA, json={"by": "Grandma"})
        client.post(f"/api/items/{ids['Bought']}/purchase", "uncle@example.com", json={"by": "Uncle"})
        rows = {r["name"]: r for r in export(client)}
        assert (rows["Open"]["status"], rows["Open"]["reserved_by"], rows["Open"]["purchased_by"]) == ("wanted", "", "")
        assert (rows["Held"]["status"], rows["Held"]["reserved_by"]) == ("reserved", "Grandma")
        assert (rows["Bought"]["status"], rows["Bought"]["purchased_by"]) == ("purchased", "Uncle")

    def test_archived_rows_say_given_and_follow_the_active_ones(self, client, people):
        kite = add(client, people["Alex"], name="Kite").json["id"]
        add(client, people["Alex"], name="Bike")
        client.post(f"/api/items/{kite}/purchase", GRANDMA, json={"by": "Grandma"})
        client.post(f"/api/items/{kite}/archive", ADMIN)
        rows = export(client)
        assert [(r["name"], r["status"]) for r in rows] == [("Bike", "wanted"), ("Kite", "given")]
        assert rows[1]["purchased_by"] == "Grandma" and rows[1]["purchased_on"]

    def test_secret_ideas_are_marked(self, client, people):
        client.post(f"/api/people/{people['Alex']}/ideas", GRANDMA, json={"name": "Drone", "kind": "online"})
        row = export(client)[0]
        assert (row["name"], row["secret_idea"], row["added_by"]) == ("Drone", "yes", "Grandma")

    @pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r"])
    def test_every_formula_lead_character_gets_a_leading_apostrophe(self, lead):
        # the API strips whitespace, so a tab or carriage return is only reachable through the helper
        assert wishlist.csv_cell(f"{lead}x") == f"'{lead}x"
        assert wishlist.csv_cell(f"x{lead}") == f"x{lead}"

    def test_injection_is_neutralized_in_every_text_column(self, client, people):
        add(client, people["Alex"], name="=1+1", kind="store", store="@store", occasion="+x", notes="-1")
        row = export(client)[0]
        assert [row[k] for k in ("name", "store", "occasion", "notes")] == ["'=1+1", "'@store", "'+x", "'-1"]

    def test_list_names_are_escaped_too(self, client, people):
        client.post("/api/people", ADMIN, json={"name": "=HYPERLINK(1)"})
        pid = {p["name"]: p["id"] for p in client.get("/api/people", ADMIN).json}["=HYPERLINK(1)"]
        add(client, pid, name="Thing")
        assert export(client)[-1]["list"] == "'=HYPERLINK(1)"

    def test_quotes_commas_and_newlines_round_trip(self, client, people):
        add(client, people["Alex"], name='Say "hi", then go', notes="line one\nline two")
        row = export(client)[0]
        assert row["name"] == 'Say "hi", then go' and row["notes"] == "line one\nline two"

    def test_shoppers_get_403(self, client, people):
        add(client, people["Alex"])
        r = client.get("/api/export.csv", GRANDMA)
        assert r.status_code == 403 and "text/csv" not in r.headers["Content-Type"]

    def test_headers(self, client, people):
        r = client.get("/api/export.csv", ADMIN)
        assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
        today = time.strftime("%Y-%m-%d", time.gmtime())
        assert r.headers["Content-Disposition"] == f'attachment; filename="wishlists-{today}.csv"'
        assert r.headers["Cache-Control"] == "no-store"

    def test_a_plain_get_needs_no_csrf_header(self, client, people):
        r = client.get("/api/export.csv", ADMIN, csrf=False)
        assert r.status_code == 200

    def test_lan_editor_can_export(self, client, people):
        add(client, people["Alex"], name="Mug")
        r = client.lan("get", "/api/export.csv")
        assert r.status_code == 200 and "Mug" in r.get_data(as_text=True)
