"""Task 7: a recipe's ingredients added to inventory as that recipe's meal kit."""
import re
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import ConversionGuess
from app.cfe import CfeTable, Ingredient, Op, line_text
from app.config import Settings
from app.house import HouseStore
from app.importer import PendingStore
from app.inventory import free_stock, kits, reserved
from app.mealplan import cook, plan_meal
from app.setup_grocy import bootstrap, ids
from app.shopping import rebuild_lists
from app.web import create_app
from tests.fakes import FakeAI, FakeGrocy
from tests.test_web import no_network, review_form, soup_draft

# a 2|4 EveryPlate card at its 2-serving column: 1 sauce packet, 1 sour cream packet, 2 chops; salt to taste
CARD = CfeTable(pre=[], ingredients=[
    Ingredient(qty=2, unit="tbsp", name="umami ginger sauce", packets=1),
    Ingredient(qty=None, unit="", name="sour cream", packets=1),
    Ingredient(qty=2, unit="", name="pork chops"),
    Ingredient(qty=None, unit="", name="salt"),
    Ingredient(qty=1, unit="tsp", name="paprika"),
], ops=[Op(id="o1", label="Sear 5 min, flip", inputs=["i0", "i1", "i2", "i3", "i4"])])


@pytest.fixture
def env(tmp_path):
    g = FakeGrocy()
    bootstrap(g)
    house = HouseStore(tmp_path / "house.db")
    ai = FakeAI(mode="free")  # adding a kit needs no Claude
    settings = Settings("", "", "", "KEY", None, 6, tmp_path, 3)
    store = PendingStore(tmp_path / "pending")
    app = create_app(g, ai, httpx.Client(transport=httpx.MockTransport(no_network)), settings, store, house=house)
    return g, house, ai, store, TestClient(app, cookies={"who": "kitchen"})


def product(g, name, unit="g", place="Fridge", days=5):
    i = ids(g)
    return g.create("products", {"name": name, "qu_id_stock": i.unit[unit], "location_id": i.location[place],
                                 "default_best_before_days": days})


def chops_recipe(g):
    """Herby pork chops, base 2 servings. Returns (rid, {name: product id})."""
    p = {"sauce": product(g, "Umami ginger sauce"), "sour": product(g, "Sour cream packet", "piece"),
         "chops": product(g, "Pork chops", "piece"), "salt": product(g, "Salt", place="Spice rack", days=0),
         "paprika": product(g, "Paprika", place="Spice rack")}
    g.set_userfields("products", p["sour"], {"measure": "packets", "measure_factor": 1})
    rid = g.create("recipes", {"name": "Herby pork chops", "base_servings": 2})
    amounts = {"sauce": 30, "sour": 0, "chops": 2, "salt": 0, "paprika": 2.5}
    for ing, key in zip(CARD.ingredients, p):
        g.create("recipes_pos", {"recipe_id": rid, "product_id": p[key], "amount": amounts[key],
                                 "qu_id": int(g.get_object("products", p[key])["qu_id_stock"]),
                                 "note": line_text(ing, 1)})
    g.set_userfields("recipes", rid, {"cfe_table": CARD.model_dump_json()})
    g.delete("products", p["paprika"])  # its position now has no product
    return rid, p


def add_kit(c, rid, servings=2):
    r = c.post(f"/recipes/{rid}/stock", data={"servings": servings}, follow_redirects=False)
    assert r.status_code == 303
    return r


def test_add_ingredients_confirm_lists_and_skips(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    page = c.get(f"/recipes/{rid}").text
    assert f'href="/recipes/{rid}/stock?servings=2"' in page and "Add ingredients to inventory" in page
    html = c.get(f"/recipes/{rid}/stock?servings=2").text
    assert re.search(r'2 tbsp</span> <span class="packet">1 packet</span> umami ginger sauce', html)
    assert re.search(r'<span class="packet">1 packet</span> sour cream', html)
    assert "2</span> pork chops" in html and "Fridge" in html
    skipped = html[html.index("Skipped"):]
    assert "salt" in skipped and "paprika" in skipped and "umami" not in skipped
    assert "Add to inventory" in html and f'href="/recipes/{rid}?servings=2"' in html and "Cancel" in html
    assert ' style="' not in html and "·" not in html
    assert g.stock_entries() == [] and kits(g, house) == {}  # the confirm page books nothing


def test_add_ingredients_books_scaled_amounts(env):
    """Review Focus 5: 3 servings of a 2|4 card show 1 1/2 packets and book the matching measured amount."""
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    html = c.get(f"/recipes/{rid}/stock?servings=3").text
    assert re.search(r'3 tbsp</span> <span class="packet">1 1/2 packets</span> umami ginger sauce', html)
    r = add_kit(c, rid, 3)
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert urlsplit(r.headers["location"]).path == f"/recipes/{rid}" and q["msg"] == ["Added 3 ingredients."]
    assert len(q["undo"]) == 3
    soon = (date.today() + timedelta(days=7)).isoformat()  # a kit keeps for the week, past the 5-day shelf life
    fridge = ids(g).location["Fridge"]
    got = {e["product_id"]: (e["amount"], e["location_id"], e["best_before_date"]) for e in g.stock_entries()}
    assert got == {p["sauce"]: (45, fridge, soon), p["sour"]: (1.5, fridge, soon), p["chops"]: (3, fridge, soon)}
    assert kits(g, house) == {rid: {p["sauce"]: 45, p["sour"]: 1.5, p["chops"]: 3}}
    page = c.get(r.headers["location"]).text
    assert "Added 3 ingredients." in page and f'action="/recipes/{rid}/stock/undo"' in page
    add_kit(c, rid, 2)  # added again: it joins the same kit
    assert kits(g, house) == {rid: {p["sauce"]: 75, p["sour"]: 2.5, p["chops"]: 5}}


def test_add_ingredients_undo(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    tids = parse_qs(urlsplit(add_kit(c, rid, 2).headers["location"]).query)["undo"]
    # a kit item used by hand on Inventory shrinks the reservation
    c.post(f"/pantry/{p['chops']}/consume", data={"amount": 1, "kit": rid})
    assert kits(g, house)[rid][p["chops"]] == 1
    r = c.post(f"/recipes/{rid}/stock/undo", data={"tid": tids}, follow_redirects=False)
    msg = parse_qs(urlsplit(r.headers["location"]).query)["msg"][0]
    assert "Pork chops" in msg and "Umami" not in msg  # what couldn't be undone, by name
    assert {e["product_id"] for e in g.stock_entries()} == {p["chops"]}
    assert kits(g, house) == {rid: {p["chops"]: 1}}  # the rest stays consistent
    assert c.post(f"/recipes/{rid}/stock/undo", data={"tid": ["t999"]}).status_code == 200  # not this kit's: ignored
    c.post(f"/pantry/{p['chops']}/consume", data={"amount": 1, "kit": rid})
    assert kits(g, house) == {} and "Meal kits" not in c.get("/inventory").text  # all used: the kit is gone
    tids = parse_qs(urlsplit(add_kit(c, rid, 2).headers["location"]).query)["undo"]
    c.post(f"/recipes/{rid}/stock/undo", data={"tid": tids})
    assert g.stock_entries() == [] and kits(g, house) == {}  # undone in full: kit gone too


def test_add_ingredients_never_on_save(env):
    g, house, ai, store, c = env
    ai.mode_ = "full"
    flour, egg = product(g, "Flour"), product(g, "Dragon egg", "piece")
    ai.draft, ai.conversion = soup_draft(), ConversionGuess(factor=125, explanation="")
    c.post("/import", data={"urls": "https://example.com/soup"})
    pid = store.all()[0].id
    r = c.post(f"/import/{pid}", data=review_form(product_0=flour, product_1=egg), follow_redirects=False)
    assert r.status_code == 303 and g.objects("recipes")
    assert g.stock_entries() == [] and house.kit_items() == []


def test_kit_items_listed_under_meal_kits_not_places(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    g.add_stock(p["chops"], 2, date.today() + timedelta(days=9), ids(g).location["Fridge"])  # our own
    add_kit(c, rid, 2)
    g.volatile_result["due_products"] = [{"product_id": p["sauce"], "amount": 30,
                                          "best_before_date": date.today().isoformat()}]
    html = c.get("/inventory").text
    kit = html[html.index("Meal kits"):html.index("<h2>Fridge</h2>")]
    assert "Herby pork chops: 3 items" in kit and "<details" in kit
    assert "Umami ginger sauce" in kit and "Fridge" in kit and re.search(r"Pork chops</b><span class=\"qty\">2 left", kit)
    fridge = html[html.index("<h2>Fridge</h2>"):]
    assert "Pork chops" in fridge and "2 left" in fridge and "4 left" not in fridge
    assert "Umami ginger sauce" not in fridge  # all of it is the kit's
    soon = html[html.index("Use soon"):html.index("Meal kits")]
    assert "Umami ginger sauce" in soon  # Use soon still includes kit items
    assert ' style="' not in html


def test_cook_uses_kit_entries_first(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    g.add_stock(p["chops"], 2, date.today(), ids(g).location["Fridge"])  # ours, sooner: Grocy's own order picks it
    add_kit(c, rid, 2)
    eid = plan_meal(g, date.today(), "Lunch", rid, 2, type("S", (), {"shopping_weekday": 6}), house=house)
    assert cook(g, eid, house) == []  # the sour cream packet too, 1 piece per packet
    assert kits(g, house) == {}  # the kit is used up
    assert sum(e["amount"] for e in g.stock[p["chops"]]) == 2  # our own chops are untouched


def test_other_recipes_and_shopping_ignore_kit_stock(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    add_kit(c, rid, 2)
    other = g.create("recipes", {"name": "Chop suey", "base_servings": 2})
    g.create("recipes_pos", {"recipe_id": other, "product_id": p["chops"], "amount": 2,
                             "qu_id": ids(g).unit["piece"], "note": "2 pork chops"})
    assert reserved(g, house) == {p["sauce"]: 30, p["sour"]: 1, p["chops"]: 2}
    assert free_stock(g, house)[p["chops"]] == 0
    s = type("S", (), {"shopping_weekday": 6})
    plan_meal(g, date.today(), "Lunch", rid, 2, s, house=house)
    assert p["chops"] not in rebuild_lists(g, date.today(), 6, house)  # a recipe with its own kit counts it
    eid = plan_meal(g, date.today() + timedelta(days=1), "Lunch", other, 2, s, house=house)
    assert rebuild_lists(g, date.today(), 6, house)[p["chops"]] == 2  # the other recipe can't count the box
    g.update("products", p["sauce"], {"min_stock_amount": 10})
    assert rebuild_lists(g, date.today(), 6, house)[p["sauce"]] == 10  # nor can Keep at least
    assert cook(g, eid, house) == ["Pork chops"]
    assert kits(g, house)[rid][p["chops"]] == 2  # the box is still there for its own recipe


def test_packets_shown_only_with_a_kit_and_switch_overrides(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)

    def current(html):
        return re.findall(r'<a [^>]*aria-current="page"[^>]*>(Meal kit|Our pantry)</a>', html)

    html = c.get(f"/recipes/{rid}?servings=3").text
    assert 'class="packet"' not in html and current(html) == ["Our pantry"]
    assert f'href="/recipes/{rid}?servings=3&amp;kit=1"' in html  # the switch keeps the servings, no JS
    html = c.get(f"/recipes/{rid}?servings=3&kit=1").text
    assert '<span class="packet">1 1/2 packets</span>' in html and current(html) == ["Meal kit"]
    add_kit(c, rid, 2)
    html = c.get(f"/recipes/{rid}").text
    assert '<span class="packet">1 packet</span>' in html and current(html) == ["Meal kit"]
    html = c.get(f"/recipes/{rid}?kit=0").text
    assert 'class="packet"' not in html and current(html) == ["Our pantry"]
    assert ' style="' not in html


# ---- review round 1 ----------------------------------------------------------------------------------------------
def kit_and_ours(g, c, rid, p):
    """The kit's 2 chops (best before in 5 days, sooner) and 2 of our own (in 9 days)."""
    add_kit(c, rid, 2)
    g.add_stock(p["chops"], 2, date.today() + timedelta(days=9), ids(g).location["Fridge"])


def ours(g, house, pid):
    return round(free_stock(g, house).get(pid, 0), 6)


def test_scan_use_takes_our_stock_not_the_kit_and_undoes(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    kit_and_ours(g, c, rid, p)
    r = c.post("/api/scan/confirm", json={"product_id": p["chops"], "action": "use", "amount": 1}).json()
    assert r["status"] == "ok" and r["amount"] == 1 and r["transaction_id"]
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 1  # the kit stays whole
    assert c.post("/api/scan/undo", json={"transaction_id": r["transaction_id"], "action": "use"}).json() == \
        {"status": "ok"}
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 2


def test_scan_left_counts_our_stock_not_the_kit(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    kit_and_ours(g, c, rid, p)
    g.create("product_barcodes", {"product_id": p["chops"], "barcode": "777"})
    r = c.post("/api/scan/lookup", json={"code": "777"}).json()
    assert r["left"] == "2 left"  # as Inventory shows it, and as much as Use can take


def test_set_total_leaves_the_kit_whole(env):
    """Review Focus 3 with a kit: our stock becomes what was typed; the kit's is not touched."""
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    kit_and_ours(g, c, rid, p)
    c.post(f"/pantry/{p['chops']}/amount", data={"amount": 1})
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 1
    c.post(f"/pantry/{p['chops']}/amount", data={"amount": 3})
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 3
    assert g.stock_amounts()[p["chops"]] == 5


def test_general_use_leaves_a_kit_entry_dated_sooner(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    kit_and_ours(g, c, rid, p)
    c.post(f"/pantry/{p['chops']}/consume", data={"amount": 1})  # a Fridge row's Use, no kit
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 1


def test_clear_stock_on_the_general_row_leaves_the_kit(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    kit_and_ours(g, c, rid, p)
    c.post(f"/inventory/{p['chops']}/clear")
    assert kits(g, house)[rid][p["chops"]] == 2 and ours(g, house, p["chops"]) == 0
    assert g.stock_amounts()[p["chops"]] == 2


def test_add_ingredients_failing_part_way_keeps_what_was_added(env):
    from app.grocy import GrocyError
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    real, calls = g.add_stock_entries, []

    def flaky(*a):
        calls.append(a)
        if len(calls) == 2:
            raise GrocyError("POST /stock/products/x/add -> 500", 500)
        return real(*a)

    g.add_stock_entries = flaky
    r = add_kit(c, rid, 2)
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert len(q["undo"]) == 1 and "Added 1 ingredient." in q["msg"][0]
    assert "Sour cream packet" in q["msg"][0] and "Pork chops" in q["msg"][0]  # what wasn't added, by name
    assert kits(g, house) == {rid: {p["sauce"]: 30}}


def test_one_base_servings_default_everywhere(env):
    g, house, _, _, c = env
    bread = product(g, "Bread", "piece")
    rid = g.create("recipes", {"name": "Toast"})  # no base servings: 2, as the recipe page reads it
    g.create("recipes_pos", {"recipe_id": rid, "product_id": bread, "amount": 2, "qu_id": ids(g).unit["piece"],
                             "note": "2 bread"})
    s = type("S", (), {"shopping_weekday": 6})
    eid = plan_meal(g, date.today(), "Lunch", rid, 4, s, house=house)
    assert rebuild_lists(g, date.today(), 6, house) == {bread: 4}
    g.add_stock(bread, 10, None, ids(g).location["Pantry"])
    assert cook(g, eid, house) == [] and g.stock_amounts()[bread] == 6
    assert "2</span> Bread" in c.get(f"/recipes/{rid}/stock").text  # 2 servings: the amount as stored


def test_shopping_buys_what_cooking_takes(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    plan_meal(g, date.today(), "Lunch", rid, 2, type("S", (), {"shopping_weekday": 6}), house=house)
    need = rebuild_lists(g, date.today(), 6, house)
    assert need[p["sour"]] == 1 and need[p["chops"]] == 2 and p["salt"] not in need  # a packet each; to taste: none


def test_review_all_together_saves_and_adds_every_kit(env):
    from app.ai import Picks, ProductGuess, RecipeDraft
    from tests.test_web import ready_import
    g, house, ai, store, c = env
    chops, salt = product(g, "pork chops", "piece"), product(g, "salt", place="Spice rack", days=0)
    bowl = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="", name="Pork Chops"),
                                         Ingredient(qty=1, unit="tsp", name="Salt"),
                                         Ingredient(qty=1, unit="cup", name="rice")],
                    ops=[Op(id="o1", label="Mix", inputs=["i0", "i1", "i2"])])
    a = ready_import(store, RecipeDraft(title="Herby pork chops", servings=2, steps=["Sear"], table=CARD), age=20)
    b = ready_import(store, RecipeDraft(title="Rice bowl", servings=2, steps=["Mix"], table=bowl), age=10)
    assert "Review all together" in c.get("/import").text
    html = c.get("/import/all").text
    assert html.count('name="key_') == 6  # pork chops and salt are listed once for both recipes
    assert "In Herby pork chops and Rice bowl" in html and f'<option value="{chops}" selected>' in html
    r = c.post("/import/all", data={"stock": "1"}, follow_redirects=False)
    assert r.status_code == 200 and "Pick a product" in r.text and store.get(a) and store.get(b)  # free: none made
    ai.mode_, ai.picks = "full", Picks(items=[])
    ai.guess = ProductGuess(generic_name="new thing", is_new_generic=True, stock_unit="g", package_amount=None,
                            location="Pantry", best_before_days=3, g_per_unit=1)
    ai.conversion = ConversionGuess(factor=200, explanation="")
    r = c.post("/import/all", data={"stock": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/inventory?")
    msg = parse_qs(urlsplit(r.headers["location"]).query)["msg"][0]
    assert msg.startswith("Saved 2 recipes. Added ") and "to Inventory" in msg
    assert {x["name"] for x in g.objects("recipes")} >= {"Herby pork chops", "Rice bowl"} and store.all() == []
    rids = {int(x["id"]) for x in g.objects("recipes") if x["name"] in ("Herby pork chops", "Rice bowl")}
    assert set(kits(g, house)) == rids  # each recipe's ingredients kept for it
    assert kits(g, house)[next(i for i in rids if g.get_object("recipes", i)["name"] == "Rice bowl")][chops] == 1


def test_review_all_one_refused_recipe_does_not_stop_the_others(env):
    from app.ai import RecipeDraft
    from app.grocy import GrocyError
    from tests.test_web import ready_import
    g, house, ai, store, c = env
    product(g, "pork chops", "piece")
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="", name="pork chops")],
                 ops=[Op(id="o1", label="Sear", inputs=["i0"])])
    bad = ready_import(store, RecipeDraft(title="Refused", servings=2, steps=["x"], table=t), age=20)
    ready_import(store, RecipeDraft(title="Fine", servings=2, steps=["x"], table=t), age=10)
    real = g.create

    def create(entity, data):
        if entity == "recipes" and data.get("name") == "Refused":
            raise GrocyError("POST /objects/recipes -> 400", 400, "UNIQUE constraint failed: recipes.name")
        return real(entity, data)

    g.create = create
    r = c.post("/import/all", data={"stock": "1"})
    assert r.status_code == 200 and "Refused wasn&#39;t saved. Grocy said: UNIQUE constraint failed: recipes.name" in r.text
    assert [x["name"] for x in g.objects("recipes") if x["name"] in ("Fine", "Refused")] == ["Fine"]
    assert store.get(bad) is not None  # still waiting, to fix and save again


def test_review_all_refused_new_product_shows_on_its_row(env):
    from app.ai import ProductGuess, RecipeDraft
    from app.grocy import GrocyError
    from tests.test_web import ready_import
    g, house, ai, store, c = env
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="", name="odd thing")],
                 ops=[Op(id="o1", label="Use", inputs=["i0"])])
    pid = ready_import(store, RecipeDraft(title="Odd", servings=2, steps=["x"], table=t))
    ai.mode_ = "full"
    ai.guess = ProductGuess(generic_name="x", is_new_generic=True, stock_unit="g", package_amount=None,
                            location="Pantry", best_before_days=1, g_per_unit=1)
    real = g.create
    g.create = lambda entity, data: (_ for _ in ()).throw(GrocyError("POST /objects/products -> 400", 400, "no")) \
        if entity == "products" else real(entity, data)
    r = c.post("/import/all", data={"stock": "1"})
    assert r.status_code == 200 and "Grocy wouldn&#39;t make a product called &#34;odd thing&#34;: no. Pick one instead." in r.text
    assert store.get(pid) is not None


def test_review_all_reorders_a_waiting_tables_rows_so_it_saves(env):
    from app.ai import RecipeDraft
    from tests.test_web import ready_import
    g, house, ai, store, c = env
    for n in ("pork", "salt", "rice", "pepper"):
        product(g, n)
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="g", name=n) for n in ("pork", "salt", "rice", "pepper")],
                 ops=[Op(id="o1", label="Season", inputs=["i0", "i1", "i3"]), Op(id="o2", label="Plate", inputs=["o1", "i2"])])
    pid = ready_import(store, RecipeDraft(title="Pork rice", servings=2, steps=["x"], table=t))
    p = store.get(pid)
    p.doubts = [{"ref": "i3", "reason": "check the pepper"}]
    store.save(p)
    c.get("/import/all")  # opening it reorders the rows
    p = store.get(pid)
    assert [x.name for x in p.draft.table.ingredients] == ["pork", "salt", "pepper", "rice"]
    assert p.doubts == [{"ref": "i2", "reason": "check the pepper"}]  # the doubt follows its row
    r = c.post("/import/all", data={"stock": "0"}, follow_redirects=False)
    assert r.status_code == 303 and any(x["name"] == "Pork rice" for x in g.objects("recipes"))


def test_review_all_explains_a_table_it_cannot_fix(env):
    from app.ai import RecipeDraft
    from tests.test_web import ready_import
    g, house, ai, store, c = env
    product(g, "pork")
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="g", name="pork")],
                 ops=[Op(id="o1", label="Sear", inputs=["i0"]), Op(id="o2", label="Rest", inputs=[])])  # o2 takes nothing
    ready_import(store, RecipeDraft(title="Odd chops", servings=2, steps=["x"], table=t))
    r = c.post("/import/all", data={"stock": "0"})
    assert "Odd chops wasn&#39;t saved:" in r.text and "Open Review alone to fix its table." in r.text
    assert "o2 has no inputs" not in r.text  # plain words, not the check's ids


def test_cooked_it_on_the_recipe_page_takes_the_servings_shown(env):
    g, house, _, _, c = env
    rid, p = chops_recipe(g)  # 2 chops for its 2 servings
    g.add_stock(p["chops"], 10, date.today(), ids(g).location["Fridge"])
    html = c.get(f"/recipes/{rid}?servings=4").text
    assert f'action="/recipes/{rid}/cook"' in html and '<input type="hidden" name="servings" value="4">' in html
    r = c.post(f"/recipes/{rid}/cook", data={"servings": 4}, follow_redirects=False)
    msg = parse_qs(urlsplit(r.headers["location"]).query)["msg"][0]
    assert msg.startswith("Took what 4 servings use out of your stock.") and "short on" in msg  # no sauce in stock
    assert sum(e["amount"] for e in g.stock[p["chops"]]) == 6  # 4 chops for 4 servings
    again = c.post(f"/recipes/{rid}/cook", data={"servings": 4}, follow_redirects=False)  # a second tap
    assert "Already taken out" in parse_qs(urlsplit(again.headers["location"]).query)["msg"][0]
    assert sum(e["amount"] for e in g.stock[p["chops"]]) == 6


def test_kit_food_keeps_for_the_week_until_the_next_box(env):
    from app.inventory import KIT_DAYS, extend_kits
    g, house, _, _, c = env
    rid, p = chops_recipe(g)
    g.update("products", p["chops"], {"default_best_before_days": 2})  # fresh meat, on its own
    add_kit(c, rid, 2)
    chops = next(e for e in g.stock_entries() if e["product_id"] == p["chops"])
    assert chops["best_before_date"] == (date.today() + timedelta(days=KIT_DAYS)).isoformat()  # sealed in the box
    from app.inventory import kit_best_before
    assert kit_best_before({"default_best_before_days": -1}) is None  # never expires stays so
    assert kit_best_before({"default_best_before_days": 30}, date(2026, 1, 1)) == date(2026, 1, 31)  # keeps longer
    # a kit added before this: its 2-day date comes up to a week from the day it was added
    sauce = next(e for e in g.stock_entries() if e["product_id"] == p["sauce"])
    for e in g.stock[p["sauce"]]:
        e["best_before_date"] = (date.today() + timedelta(days=2)).isoformat()
    assert extend_kits(g, house) == 1
    assert g.stock[p["sauce"]][0]["best_before_date"] == (date.today() + timedelta(days=KIT_DAYS)).isoformat()
    assert extend_kits(g, house) == 0  # once done, nothing more
