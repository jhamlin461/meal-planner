from datetime import date

from app.house import HouseStore
from app.importer import PendingStore
from app.reset import plan, run
from app.setup_grocy import bootstrap, ids, supplies_group
from tests.fakes import FakeGrocy


def test_reset_deletes_food_and_recipes_but_keeps_supplies_and_chores(tmp_path):
    g = FakeGrocy()
    bootstrap(g)
    i = ids(g)
    house, store = HouseStore(tmp_path / "house.db"), PendingStore(tmp_path / "pending")
    milk = g.create("products", {"name": "milk", "qu_id_stock": i.unit["ml"]})
    brand = g.create("products", {"name": "Kroger milk", "qu_id_stock": i.unit["ml"], "parent_product_id": milk})
    g.add_stock(brand, 1000, None, None)
    bags = g.create("products", {"name": "Trash bags", "product_group_id": supplies_group(g)})
    rid = g.create("recipes", {"name": "Pancakes", "base_servings": 2})
    g.create("recipes_pos", {"recipe_id": rid, "product_id": milk, "amount": 250, "qu_id": i.unit["ml"]})
    g.create("meal_plan", {"day": date.today().isoformat(), "type": "recipe", "recipe_id": rid})
    g.create("meal_plan", {"day": date.today().isoformat(), "type": "note", "note": "Leftovers: Pancakes"})
    g.create("meal_plan", {"day": date.today().isoformat(), "type": "note", "note": "Pizza night"})
    chore = g.create("chores", {"name": "Take out the trash", "product_id": bags, "consume_product_on_execution": 1})
    house.add_kit(rid, brand, "t1", [])
    store.new("box.pdf", pdf=b"%PDF")
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / f"{rid}.pdf").write_bytes(b"%PDF")

    p = plan(g, store)
    assert [x["name"] for x in p["food"]] == ["Kroger milk", "milk"] and len(p["entries"]) == 2
    assert g.objects("recipes") and store.all()  # plan() changes nothing

    assert run(g, house, store, tmp_path) == []
    assert [x["name"] for x in g.objects("products")] == ["Trash bags"]  # supplies stay
    assert g.objects("recipes") == [] and g.objects("recipes_pos") == []
    assert [e["note"] for e in g.objects("meal_plan")] == ["Pizza night"]  # only this household note stays
    assert g.get_object("chores", chore) is not None and house.kit_items() == [] and store.all() == []
    assert not (tmp_path / "sources" / f"{rid}.pdf").exists() and g.stock_amounts().get(brand, 0) == 0
