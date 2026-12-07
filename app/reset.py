"""Start over with food: delete every recipe (with its meal-plan entries and meal kits), every food product (brands,
then general items, with their stock, barcodes and shopping-list rows) and every import waiting for review.
Household supplies, chores, places and people stay.

    docker compose exec mealplanner python -m app.reset          # lists what would go; changes nothing
    docker compose exec mealplanner python -m app.reset --yes    # deletes it; can't be undone
"""
import sys

from app.config import load_settings
from app.grocy import Grocy
from app.house import HouseStore
from app.importer import PendingStore
from app.inventory import remove_product
from app.mealplan import LEFTOVER_PREFIX
from app.setup_grocy import supplies_group
from app.suggest import user_recipes


def plan(grocy, store: PendingStore) -> dict:
    """What a reset deletes, read only."""
    recipes = user_recipes(grocy)
    rids = {int(r["id"]) for r in recipes}
    group = supplies_group(grocy)
    food = [p for p in grocy.objects("products") if group is None or str(p.get("product_group_id")) != str(group)]
    food.sort(key=lambda p: not p.get("parent_product_id"))  # brands before the general item they belong to
    entries = [e for e in grocy.objects("meal_plan")
               if (e.get("type") == "recipe" and int(e.get("recipe_id") or 0) in rids)
               or str(e.get("note") or "").startswith(LEFTOVER_PREFIX)]
    return {"recipes": recipes, "food": food, "entries": entries, "pending": store.all()}


def run(grocy, house: HouseStore, store: PendingStore, data_dir) -> list[str]:
    """Delete what plan() lists; the names of products Grocy or a chore kept (they stay)."""
    p = plan(grocy, store)
    for e in p["entries"]:
        grocy.delete("meal_plan", int(e["id"]))
    for r in p["recipes"]:
        rid = int(r["id"])
        for pos in grocy.objects("recipes_pos", recipe_id=rid):
            grocy.delete("recipes_pos", int(pos["id"]))
        grocy.delete("recipes", rid)
        (data_dir / "sources" / f"{rid}.pdf").unlink(missing_ok=True)
    house.clear_kits()
    kept = []
    for prod in p["food"]:
        if grocy.get_object("products", int(prod["id"])) is None:
            continue
        try:
            remove_product(grocy, int(prod["id"]))
        except ValueError as e:  # a chore uses it, or Grocy refused: it stays, and says why
            kept.append(f"{prod['name']}: {e}")
    for x in p["pending"]:
        store.delete(x.id)
    return kept


def main(argv: list[str]) -> int:
    s = load_settings()
    grocy, store = Grocy(s.grocy_url, s.grocy_api_key), PendingStore(s.data_dir / "pending")
    p = plan(grocy, store)
    print(f"{len(p['recipes'])} recipes: {', '.join(r['name'] for r in p['recipes']) or 'none'}")
    print(f"{len(p['entries'])} meal-plan entries for them")
    print(f"{len(p['food'])} food products: {', '.join(x['name'] for x in p['food']) or 'none'}")
    print(f"{len(p['pending'])} imports waiting for review")
    if "--yes" not in argv:
        print("\nNothing was deleted. Run again with --yes to delete all of the above. It can't be undone.")
        return 0
    kept = run(grocy, HouseStore(s.data_dir / "house.db"), store, s.data_dir)
    print("\nDeleted." + ("" if not kept else "\nKept, with the reason:\n" + "\n".join(kept)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
