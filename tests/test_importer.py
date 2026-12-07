import re
from pathlib import Path

import httpx
import pytest

from app.ai import AIError, IngredientPick, Picks, ProductGuess, RecipeDraft
from app.cfe import CfeTable, Ingredient, Op
from app.config import Settings
from app.importer import (IngredientMatch, PendingStore, add_conversion, create_generic, extract_jsonld_recipe,
                          page_text, process, propose_matches, save_recipe, stock_amount_for)
from app.setup_grocy import bootstrap, ids
from tests.fakes import FakeAI, FakeGrocy

FIX = Path(__file__).parent / "fixtures"


def html(name):
    return (FIX / name).read_text(encoding="utf-8")


def make_draft(ings, servings=4, title="Soup"):
    table = CfeTable(pre=["Heat a pot"], ingredients=[Ingredient(qty=q, unit=u, name=n) for q, u, n in ings],
                     ops=[Op(id="o1", label="simmer", inputs=[f"i{k}" for k in range(len(ings))])])
    return RecipeDraft(title=title, servings=servings, steps=["Chop & stir", "Serve <hot>"], table=table)


def grocy():
    g = FakeGrocy()
    bootstrap(g)
    return g


def product(g, name, unit, **kw):
    return g.create("products", {"name": name, "qu_id_stock": ids(g).unit[unit], **kw})


class RecordingAI(FakeAI):
    def structure_recipe(self, text=None, pdf=None, image=None, servings=None):
        self.seen = {"text": text, "pdf": pdf, "servings": servings}
        return super().structure_recipe(text, pdf, image)

    def match_ingredients(self, names, products):
        self.asked = (names, products)
        return super().match_ingredients(names, products)


def test_extract_jsonld_simple():
    text = extract_jsonld_recipe(html("recipe_jsonld.html"))
    assert "Best Tomato Soup" in text and "4 servings" in text
    assert "2 Tbsp. butter" in text and "Add tomatoes and simmer 20 min." in text
    assert text.index("Melt the butter.") < text.index("Cook the onion")
    assert "grandmother" not in text


def test_extract_jsonld_graph_and_howtosection():
    text = extract_jsonld_recipe(html("recipe_graph.html"))
    assert "Skillet Chicken" in text and "Food Site" not in text
    assert "2 servings" in text and "1 tsp salt" in text
    steps = ["Pat the chicken dry.", "Season with salt.", "Sear skin-side down 8 min.", "Rest 5 min."]
    assert all(s in text for s in steps)
    assert [text.index(s) for s in steps] == sorted(text.index(s) for s in steps)
    assert "Prep" in text and "Cook" in text


def test_extract_jsonld_absent_returns_none():
    page = "<html><head><script>var x = 1;</script><style>p {}</style></head><body><h1>Pie</h1><p>Bake it.</p></body></html>"
    assert extract_jsonld_recipe(page) is None
    text = page_text(page)
    assert "Pie" in text and "Bake it." in text and "var x" not in text and "p {}" not in text


def test_pending_store_roundtrip(tmp_path):
    store = PendingStore(tmp_path / "pending")
    p = store.new("https://example.com/soup")
    q = store.new("soup.pdf", pdf=b"%PDF-1")
    assert store.get(p.id).status == "processing" and store.get(p.id).source == "https://example.com/soup"
    assert store.pdf_path(q.id).read_bytes() == b"%PDF-1" and store.pdf_path(p.id) is None
    assert {x.id for x in store.all()} == {p.id, q.id}
    store.delete(q.id)
    assert store.get(q.id) is None and not (tmp_path / "pending" / f"{q.id}.pdf").exists()
    assert store.get("../../etc/passwd") is None


def test_an_import_discarded_while_claude_reads_it_stays_gone(tmp_path):
    store = PendingStore(tmp_path)
    p = store.new("soup.pdf", pdf=b"%PDF-1")

    class DiscardingAI(RecordingAI):
        def structure_recipe(self, **kw):
            store.delete(p.id)  # the reviewer discards it during the long read
            return super().structure_recipe(**kw)

    process(store, DiscardingAI(draft=make_draft([(1, "", "egg")])), httpx.Client(), p.id, None, b"%PDF-1")
    assert store.get(p.id) is None and list(tmp_path.iterdir()) == []  # no json, no photo, no .tmp


def test_pending_list_tolerates_a_file_vanishing(tmp_path, monkeypatch):
    store = PendingStore(tmp_path)
    keep, gone = store.new("a.pdf"), store.new("b.pdf")
    real = Path.read_text

    def racing(f, *a, **kw):
        if f.stem == gone.id:
            f.unlink()  # discarded between the glob and the read
        return real(f, *a, **kw)
    monkeypatch.setattr(Path, "read_text", racing)
    assert [x.id for x in store.all()] == [keep.id]


def test_process_url_marks_ready(tmp_path):
    seen = {}

    def handler(req):
        if req.url.path == "/old":
            return httpx.Response(301, headers={"Location": "https://example.com/soup"})
        seen["ua"] = req.headers["user-agent"]
        return httpx.Response(200, text=html("recipe_jsonld.html"))

    store = PendingStore(tmp_path)
    p = store.new("https://example.com/old")
    ai = RecordingAI(draft=make_draft([(1, "can", "tomatoes")]))
    process(store, ai, httpx.Client(transport=httpx.MockTransport(handler)), p.id, "https://example.com/old", None)
    got = store.get(p.id)
    assert got.status == "ready" and got.error is None and got.draft.title == "Soup"
    assert seen["ua"] == "MealPlanner/1.0"
    assert "Best Tomato Soup" in ai.seen["text"] and "grandmother" not in ai.seen["text"]


def test_process_falls_back_to_page_text(tmp_path):
    store = PendingStore(tmp_path)
    p = store.new("https://example.com/pie")
    http = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text="<html><script>x()</script><p>Pie: bake it.</p></html>")))
    ai = RecordingAI(draft=make_draft([(1, "", "egg")]))
    process(store, ai, http, p.id, "https://example.com/pie", None)
    assert store.get(p.id).status == "ready" and "Pie: bake it." in ai.seen["text"] and "x()" not in ai.seen["text"]


def test_process_failure_marks_failed(tmp_path):
    store = PendingStore(tmp_path)
    p = store.new("soup.pdf", pdf=b"%PDF")
    process(store, FakeAI(error=AIError("Claude declined")), httpx.Client(), p.id, None, b"%PDF")
    got = store.get(p.id)
    assert got.status == "failed" and "Claude declined" in got.error and got.draft is None

    q = store.new("https://example.com/gone")
    http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
    process(store, FakeAI(draft=make_draft([(1, "", "egg")])), http, q.id, "https://example.com/gone", None)
    assert store.get(q.id).status == "failed" and "404" in store.get(q.id).error


def test_missing_servings_defaults_to_2(tmp_path):
    store = PendingStore(tmp_path)
    p = store.new("soup.pdf", pdf=b"%PDF-1")
    ai = RecordingAI(draft=make_draft([(1, "", "egg")], servings=None))
    process(store, ai, httpx.Client(), p.id, None, b"%PDF-1")
    assert ai.seen["pdf"] == b"%PDF-1"
    assert store.get(p.id).status == "ready" and store.get(p.id).draft.servings == 2


def test_propose_matches_exact_then_ai():
    g = grocy()
    flour = product(g, "Flour", "g")
    garlic = product(g, "Garlic", "piece")
    product(g, "Great Value Flour", "g", parent_product_id=flour)  # child: not a candidate
    d = make_draft([(1, "cup", "flour"), (2, "cloves", "garlic, minced"), (1, "tbsp.", "unicorn dust")])
    add_conversion(g, flour, "cup", 125)
    picks = Picks(items=[IngredientPick(index=0, product_id=garlic), IngredientPick(index=1, product_id=9999)])
    ai = RecordingAI(picks=picks)
    m = propose_matches(g, ai, d)
    assert m == [IngredientMatch(0, flour, 125), IngredientMatch(1, garlic, None), IngredientMatch(2, None, None)]
    names, products = ai.asked
    assert names == ["garlic, minced", "unicorn dust"]
    assert {p["id"] for p in products} == {flour, garlic}


def test_propose_matches_ai_error_leaves_unmatched():
    g = grocy()
    product(g, "Flour", "g")
    m = propose_matches(g, FakeAI(error=AIError("x")), make_draft([(1, "", "dragon egg")]))
    assert m == [IngredientMatch(0, None, None)]


def test_save_needs_a_product_but_not_an_amount():
    g = grocy()
    tomatoes = product(g, "Tomatoes", "g")
    d = make_draft([(2, "tbsp", "Tomatoes"), (1, "can", "tomatoes")])
    add_conversion(g, tomatoes, "tbsp", 15)
    m = propose_matches(g, FakeAI(), d)
    assert m == [IngredientMatch(0, tomatoes, 30), IngredientMatch(1, tomatoes, None)]
    with pytest.raises(ValueError, match=r"Pick a product for i1$"):
        save_recipe(g, d, [m[0], IngredientMatch(1, None, None)], None, None)
    assert g.objects("recipes") == []
    rid = save_recipe(g, d, m, None, None)  # the can waits for an estimate: nothing taken out of stock meanwhile
    pos = sorted(g.objects("recipes_pos", recipe_id=rid), key=lambda p: p["id"])
    assert [(p["amount"], p.get("variable_amount")) for p in pos] == [(30, None), (0, "1 can")]


def test_estimate_amount_known_first_then_claude_once():
    from app.ai import ConversionGuess
    from app.importer import Pending, estimate_amount
    g = grocy()
    flour = product(g, "Flour", "g")
    p = Pending(id="0" * 32, status="ready", source="x")
    calls = []
    ai = FakeAI()
    ai.guess_conversion = lambda *a: calls.append(a) or ConversionGuess(factor=125, explanation="")
    assert estimate_amount(g, ai, p, flour, 2, "cups") == 250 and estimate_amount(g, ai, p, flour, 1, "cup") == 125
    assert calls == [("Flour", "cup", "g")] and p.estimates == {f"{flour}:cup": 125}
    assert estimate_amount(g, ai, p, flour, None, "cup") is None  # to taste
    assert estimate_amount(g, ai, p, flour, 1, "packet") is None and len(calls) == 1  # packets are never guessed
    add_conversion(g, flour, "cup", 120)  # known by now: it wins, and the unused estimate is dropped
    assert estimate_amount(g, ai, p, flour, 2, "cup") == 240 and p.estimates == {}
    for bad in (FakeAI(mode="free"), FakeAI(error=AIError("down")),
                FakeAI(conversion=ConversionGuess(factor=0, explanation=""))):
        assert estimate_amount(g, bad, p, flour, 1, "tbsp") is None and p.estimates == {}


def test_add_conversion_creates_unknown_unit_and_updates_existing():
    g = grocy()
    pid = product(g, "Beans", "g")
    add_conversion(g, pid, "Jar", 300)
    add_conversion(g, pid, "jar", 350)
    jar = ids(g).unit["jar"]
    rows = [c for c in g.objects("quantity_unit_conversions") if c.get("product_id") == pid]
    assert len(rows) == 1 and rows[0]["from_qu_id"] == jar and rows[0]["factor"] == 350
    assert rows[0]["to_qu_id"] == ids(g).unit["g"]


@pytest.mark.parametrize("factor", [0, -1])
def test_add_conversion_rejects_non_positive_factor(factor):
    g = grocy()
    pid = product(g, "Beans", "g")
    before = g.objects("quantity_unit_conversions")
    with pytest.raises(ValueError, match="positive"):
        add_conversion(g, pid, "can", factor)
    assert g.objects("quantity_unit_conversions") == before


@pytest.mark.parametrize("unit", ["packet", "Packets"])
def test_add_conversion_rejects_packaging_unit(unit):
    g = grocy()
    pid = product(g, "Sour cream", "g")
    before = g.objects("quantity_unit_conversions")
    with pytest.raises(ValueError, match="packet|packaging"):
        add_conversion(g, pid, unit, 30)
    assert g.objects("quantity_unit_conversions") == before
    assert "packet" not in ids(g).unit


def test_cfe_prompt_forbids_packets():
    from app.ai import CFE_PROMPT
    assert "packet" in CFE_PROMPT.lower() and "est." in CFE_PROMPT


def test_save_blocks_invalid_table_and_missing_match():
    g = grocy()
    pid = product(g, "Egg", "piece")
    d = make_draft([(1, "", "egg"), (2, "", "egg")])
    with pytest.raises(ValueError, match=r"Pick a product for i1\b"):
        save_recipe(g, d, [IngredientMatch(0, pid, 1)], None, None)
    d.table.ops[0].inputs = ["i0"]
    with pytest.raises(ValueError, match="i1"):
        save_recipe(g, d, [IngredientMatch(0, pid, 1), IngredientMatch(1, pid, 2)], None, None)


def test_save_writes_positions_and_cfe_userfield(tmp_path):
    g = grocy()
    flour, egg = product(g, "Flour", "g"), product(g, "Egg", "piece")
    g.create("recipes", {"name": "Soup", "base_servings": 2})
    g.create("recipes", {"name": "Soup (2)", "base_servings": 2})
    pending = tmp_path / "pending"
    pending.mkdir()
    pdf = pending / "abc.pdf"
    pdf.write_bytes(b"%PDF-1")
    d = make_draft([(250, "g", "flour"), (2, "large", "egg")], servings=6)
    d.table.ingredients[1].note = "beaten"
    rid = save_recipe(g, d, [IngredientMatch(1, egg, 2), IngredientMatch(0, flour, 250)],
                      "https://example.com/soup", pdf)
    r = g.get_object("recipes", rid)
    assert r["name"] == "Soup (3)" and r["base_servings"] == 6
    assert r["description"] == "<ol><li>Chop &amp; stir</li><li>Serve &lt;hot&gt;</li></ol>"
    pos = sorted(g.objects("recipes_pos", recipe_id=rid), key=lambda p: p["id"])
    assert [(p["product_id"], p["amount"], p["qu_id"]) for p in pos] == [
        (flour, 250, ids(g).unit["g"]), (egg, 2, ids(g).unit["piece"])]
    assert pos[0]["note"] == "250 g flour" and pos[1]["note"] == "2 large egg, beaten"
    uf = g.userfields("recipes", rid)
    assert CfeTable.model_validate_json(uf["cfe_table"]) == d.table
    assert uf["source_url"] == "https://example.com/soup" and uf["source_pdf"] == f"sources/{rid}.pdf"
    assert (tmp_path / "sources" / f"{rid}.pdf").read_bytes() == b"%PDF-1"


def test_create_generic_creates_and_reuses():
    g = grocy()
    settings = Settings("", "", "", "KEY", None, 6, Path("."), 3)
    fdc = {"foods": [{"foodNutrients": [{"nutrientId": 1008, "unitName": "KCAL", "value": 20}]}]}
    http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fdc)))
    guess = ProductGuess(generic_name="Canned tomatoes", is_new_generic=True, stock_unit="g", package_amount=None,
                         location="Attic", best_before_days=700, g_per_unit=1)
    pid = create_generic(g, FakeAI(guess=guess), http, settings, "Crushed tomatoes")
    p = g.get_object("products", pid)
    assert p["name"] == "Crushed tomatoes" and not p.get("parent_product_id")
    assert p["qu_id_stock"] == ids(g).unit["g"] and p["location_id"] == ids(g).location["Pantry"]
    assert p["default_best_before_days"] == 700
    uf = g.userfields("products", pid)
    assert "package_amount" not in uf and uf["g_per_unit"] == 1 and uf["kcal_100"] == 20
    assert create_generic(g, FakeAI(error=AIError("not called")), http, settings, "crushed TOMATOES") == pid


def test_stock_amount_for_hand_picked_product():
    g = grocy()
    flour = product(g, "Flour", "g")
    add_conversion(g, flour, "cup", 125)
    assert stock_amount_for(g, flour, 2, "cups") == 250
    assert stock_amount_for(g, flour, 2, "tbsp.") is None  # no conversion known
    assert stock_amount_for(g, flour, None, "cup") is None


class FailingGrocy(FakeGrocy):
    """Fails the n-th create of `entity` with a GrocyError (an injected Grocy outage mid-save)."""

    def __init__(self, entity, n=1):
        super().__init__()
        self.fail_entity, self.fail_n = entity, n

    def create(self, entity, data):
        if entity == self.fail_entity:
            self.fail_n -= 1
            if self.fail_n == 0:
                from app.grocy import GrocyError
                raise GrocyError(f"POST /objects/{entity} -> 500")
        return super().create(entity, data)


def test_save_failure_midway_leaves_no_half_recipe():
    from app.grocy import GrocyError
    g = FailingGrocy("recipes_pos", n=2)
    bootstrap(g)
    flour, egg = product(g, "Flour", "g"), product(g, "Egg", "piece")
    d = make_draft([(250, "g", "flour"), (2, "", "egg")])
    with pytest.raises(GrocyError):
        save_recipe(g, d, [IngredientMatch(0, flour, 250), IngredientMatch(1, egg, 2)], None, None)
    assert g.objects("recipes") == [] and g.objects("recipes_pos") == []
    g.fail_entity = None  # Grocy back: a retry saves under the plain title, not "Soup (2)"
    rid = save_recipe(g, d, [IngredientMatch(0, flour, 250), IngredientMatch(1, egg, 2)], None, None)
    assert g.get_object("recipes", rid)["name"] == "Soup"


def test_save_checks_every_product_before_creating_anything():
    g = grocy()
    flour = product(g, "Flour", "g")
    d = make_draft([(250, "g", "flour"), (2, "", "egg")])
    with pytest.raises(ValueError, match="no longer exists"):
        save_recipe(g, d, [IngredientMatch(0, flour, 250), IngredientMatch(1, 999, 2)], None, None)
    assert g.objects("recipes") == []


# ---- dish photos ---------------------------------------------------------------------------------------------------
import io

from PIL import Image

import app.importer as importer
from app.importer import fetch_photo, pdf_photo, photo_url, to_jpeg

DNS = {"x.com": ["93.184.216.34"], "example.com": ["93.184.216.34", "2606:2800:220:1::1"],
       "nas.lan": ["192.168.1.20"], "box.tailnet": ["100.101.102.103"], "localhost": ["127.0.0.1", "::1"],
       "mixed.com": ["93.184.216.34", "10.0.0.5"]}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Tests never touch real DNS: hosts resolve from DNS (unknown ones fail like a real lookup)."""
    def resolve(host):
        if host not in DNS:
            raise OSError(f"no such host {host}")
        return DNS[host]
    monkeypatch.setattr(importer, "_resolve", resolve)


def png(w, h, color="red", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, fmt)
    return buf.getvalue()


def ld(image):
    import json
    return f'<script type="application/ld+json">{json.dumps({"@type": "Recipe", "name": "S", "image": image})}</script>'


def test_photo_url_from_jsonld_string_list_object_and_og():
    assert photo_url(ld("https://x.com/a.jpg"), "https://x.com/r") == "https://x.com/a.jpg"
    assert photo_url(ld(["/b.jpg", "/c.jpg"]), "https://x.com/r/1") == "https://x.com/b.jpg"  # relative resolved
    assert photo_url(ld({"@type": "ImageObject", "url": "https://x.com/d.jpg"}), "https://x.com/") == "https://x.com/d.jpg"
    assert photo_url(ld([{"url": "https://x.com/e.jpg"}]), "https://x.com/") == "https://x.com/e.jpg"
    og = '<html><head><meta property="og:image" content="https://x.com/og.jpg"></head><body>Pie</body></html>'
    assert photo_url(og, "https://x.com/") == "https://x.com/og.jpg"
    assert photo_url(ld("https://x.com/a.jpg") + og, "https://x.com/") == "https://x.com/a.jpg"  # JSON-LD wins
    assert photo_url("<p>no photo</p>", "https://x.com/") is None


def test_to_jpeg_shrinks_long_edge():
    img = Image.open(io.BytesIO(to_jpeg(png(3200, 1000))))
    assert img.format == "JPEG" and img.size == (1600, 500)
    assert Image.open(io.BytesIO(to_jpeg(png(300, 200)))).size == (300, 200)


def test_pdf_photo_largest_image_on_first_two_pages():
    pages = [Image.new("RGB", (150, 150), "green"), Image.new("RGB", (400, 300), "red"),  # small one is ignored
             Image.new("RGB", (900, 900), "blue")]  # third page: never looked at
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:])
    img = Image.open(io.BytesIO(pdf_photo(buf.getvalue())))
    assert img.size == (400, 300) and img.getpixel((200, 150))[0] > 200
    buf = io.BytesIO()
    Image.new("RGB", (150, 150)).save(buf, "PDF")
    assert pdf_photo(buf.getvalue()) is None and pdf_photo(b"not a pdf") is None


def test_fetch_photo_checks_type_and_size():
    big = b"x" * (5 * 1024 * 1024 + 1)

    def handler(req):
        return {"/ok.png": httpx.Response(200, content=png(300, 200), headers={"content-type": "image/png"}),
                "/page": httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
                "/big": httpx.Response(200, content=big, headers={"content-type": "image/jpeg"})
                }.get(req.url.path, httpx.Response(404))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert Image.open(io.BytesIO(fetch_photo(http, "https://x.com/ok.png"))).format == "JPEG"
    for path in ("/page", "/big", "/gone"):
        assert fetch_photo(http, f"https://x.com{path}") is None
    assert fetch_photo(http, None) is None and fetch_photo(http, "file:///etc/passwd") is None


def test_fetch_photo_stays_on_the_public_internet():
    asked = []

    def handler(req):
        asked.append(req.url.host)
        if req.url.path == "/hop":
            return httpx.Response(302, headers={"Location": "http://nas.lan/secret.png"})
        if req.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        return httpx.Response(200, content=png(300, 200), headers={"content-type": "image/png"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    for url in ("http://192.168.1.20/a.png", "http://nas.lan/a.png", "http://box.tailnet/a.png",
                "http://100.64.0.1/a.png", "http://localhost/a.png", "http://127.0.0.1/a.png", "http://[::1]/a.png",
                "http://mixed.com/a.png", "http://unknown.example/a.png"):
        assert fetch_photo(http, url) is None, url
    assert asked == []  # none of those was even asked
    assert fetch_photo(http, "https://x.com/hop") is None and asked == ["x.com"]  # redirect to the LAN: refused
    asked.clear()
    assert fetch_photo(http, "https://x.com/loop") is None and len(asked) == 4  # the URL and 3 redirects at most
    assert fetch_photo(http, "https://example.com/a.png") is not None  # public, IPv6 too


def test_fetch_photo_gives_up_after_its_deadline(monkeypatch):
    clock = iter(range(0, 10000, 20))  # every look at the clock is 20 s later
    monkeypatch.setattr(importer.time, "monotonic", lambda: next(clock))

    def handler(req):
        return httpx.Response(200, content=httpx.ByteStream(png(300, 200)), headers={"content-type": "image/png"})

    assert fetch_photo(httpx.Client(transport=httpx.MockTransport(handler)), "https://x.com/slow.png") is None


def _png_header(w, h):
    """Just a PNG's signature and size header: enough to open, far too big to decode."""
    import struct
    import zlib
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    signature = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10])
    return signature + struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))


def test_huge_images_are_refused_before_decoding():
    with pytest.raises(Exception):
        to_jpeg(_png_header(7000, 7000))  # 49M pixels
    with pytest.raises(Exception):
        to_jpeg(_png_header(40000, 40000))
    pages = [Image.new("RGB", (1000, 1000), "blue"), Image.new("RGB", (400, 300), "red")]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:])
    pdf = buf.getvalue().replace(b"/Width 1000", b"/Width 9000").replace(b"/Height 1000", b"/Height 9000")
    assert Image.open(io.BytesIO(pdf_photo(pdf))).size == (400, 300)  # the 81M-pixel one is skipped


def test_process_keeps_photo_and_save_puts_it_in_grocy(tmp_path):
    page = ld("https://example.com/soup.png").replace('"name": "S"', '"name": "S", "recipeIngredient": ["1 egg"]')

    def handler(req):
        if req.url.path == "/soup.png":
            return httpx.Response(200, content=png(300, 200), headers={"content-type": "image/png"})
        return httpx.Response(200, text=page)

    store = PendingStore(tmp_path / "pending")
    p = store.new("https://example.com/soup")
    process(store, FakeAI(draft=make_draft([(1, "", "egg")])), httpx.Client(transport=httpx.MockTransport(handler)),
            p.id, "https://example.com/soup", None)
    assert store.photo_path(p.id).read_bytes()[:2] == b"\xff\xd8"
    q = store.new("https://example.com/nophoto")
    process(store, FakeAI(draft=make_draft([(1, "", "egg")])),
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<p>soup</p>"))),
            q.id, "https://example.com/nophoto", None)
    assert store.get(q.id).status == "ready" and store.photo_path(q.id) is None

    g = grocy()
    egg = product(g, "Egg", "piece")
    rid = save_recipe(g, make_draft([(1, "", "egg")]), [IngredientMatch(0, egg, 1)], None, None,
                      photo=store.photo_path(p.id))
    name = g.get_object("recipes", rid)["picture_file_name"]
    assert re.fullmatch(rf"recipe-{rid}-[0-9a-f]+\.jpg", name)
    assert g.recipe_picture(name, 400)[0] == store.photo_path(p.id).read_bytes()
    store.delete(p.id)
    assert not (tmp_path / "pending" / f"{p.id}.jpg").exists()


def saved_without_amounts(g):
    """A recipe saved in free mode: flour waits for an estimate, salt is to taste, sauce is a packet."""
    flour, salt, sauce = product(g, "Flour", "g"), product(g, "Salt", "g"), product(g, "Sauce", "g")
    d = make_draft([(2, "cup", "flour"), (None, "", "salt"), (1, "packet", "sauce")])
    rid = save_recipe(g, d, [IngredientMatch(0, flour, None), IngredientMatch(1, salt, None),
                             IngredientMatch(2, sauce, None)], None, None)
    return rid, flour, sauce


def positions(g, rid):
    return [(p["amount"], p.get("variable_amount") or "")
            for p in sorted(g.objects("recipes_pos", recipe_id=rid), key=lambda p: p["id"])]


def test_fill_estimates_once_claude_is_back():
    from app.ai import ConversionGuess
    from app.importer import fill_estimates
    g = grocy()
    rid, flour, sauce = saved_without_amounts(g)
    assert positions(g, rid) == [(0, "2 cup"), (0, ""), (0, "1 packet")]
    tried = {}
    fill_estimates(g, FakeAI(mode="free"), tried, now=0)
    assert positions(g, rid) == [(0, "2 cup"), (0, ""), (0, "1 packet")]  # free mode: nothing asked
    calls = []
    ai = FakeAI()
    ai.guess_conversion = lambda *a: calls.append(a) or ConversionGuess(factor=125, explanation="")
    fill_estimates(g, ai, tried, now=60)
    assert positions(g, rid) == [(250, ""), (0, ""), (0, "1 packet")]  # salt to taste and the packet stay as they are
    assert calls == [("Flour", "cup", "g")]
    [conv] = g.objects("quantity_unit_conversions", product_id=flour)
    assert (conv["from_qu_id"], conv["factor"]) == (ids(g).unit["cup"], 125)
    assert not g.objects("quantity_unit_conversions", product_id=sauce)


def test_fill_estimates_waits_a_day_after_a_failure():
    from app.ai import ConversionGuess
    from app.importer import FILL_RETRY, fill_estimates
    g = grocy()
    rid, _, _ = saved_without_amounts(g)
    calls = []

    def guess(*a):
        calls.append(a)
        if len(calls) == 1:
            raise AIError("Claude didn't answer")
        return ConversionGuess(factor=125, explanation="")
    ai = FakeAI()
    ai.guess_conversion = guess
    tried = {}
    fill_estimates(g, ai, tried, now=0)
    fill_estimates(g, ai, tried, now=60)  # the next tick: not asked again
    assert len(calls) == 1 and positions(g, rid)[0] == (0, "2 cup")
    fill_estimates(g, ai, tried, now=FILL_RETRY + 1)
    assert len(calls) == 2 and positions(g, rid)[0] == (250, "")


def test_tick_fills_estimates(tmp_path):
    from app.ai import ConversionGuess
    from app.importer import tick
    g = grocy()
    rid, _, _ = saved_without_amounts(g)
    tick(PendingStore(tmp_path), FakeAI(conversion=ConversionGuess(factor=125, explanation="")), None, g, {})
    assert positions(g, rid)[0] == (250, "")


# ---- the accuracy check (Task 3) ---------------------------------------------------------------------------------
def two_step():
    """garlic, chicken -> o1 (sear); oil -> o2 (fry o1 in it)."""
    return CfeTable(pre=[], ingredients=[Ingredient(qty=2, unit="clove", name="garlic"),
                                         Ingredient(qty=1, unit="lb", name="chicken"),
                                         Ingredient(qty=1, unit="tbsp", name="oil")],
                    ops=[Op(id="o1", label="Sear 5 min", inputs=["i0", "i1"]),
                         Op(id="o2", label="Fry", inputs=["o1", "i2"])])


def test_check_corrects_table(tmp_path):
    from app.ai import Doubt, TableCheck
    from app.importer import apply_check
    t = two_step()
    fixed = t.model_copy(deep=True)
    fixed.ingredients[0].qty, fixed.ops[0].label = 3, "Sear 6 min"
    doubts = [Doubt(ref="i0", reason="The card's garlic is smudged."), Doubt(ref="o2", reason="No time given."),
              Doubt(ref="", reason="The card lists parsley; no row has it."), Doubt(ref="i9", reason="gone"),
              Doubt(ref="o7", reason="gone")]
    table, kept = apply_check(t, TableCheck(table=fixed, doubts=doubts))
    assert table == fixed and [d.ref for d in kept] == ["i0", "o2", ""]  # unknown refs dropped

    # process: the check reads the same source, its corrections replace the table, its doubts are kept
    store = PendingStore(tmp_path)
    p = store.new("chicken.pdf", pdf=b"%PDF-c")
    ai = FakeAI(draft=RecipeDraft(title="Chicken", servings=2, steps=["Sear"], table=t),
                check=TableCheck(table=fixed, doubts=doubts[:2]))
    process(store, ai, httpx.Client(), p.id, None, b"%PDF-c")
    got = store.get(p.id)
    assert got.status == "ready" and got.draft.table == fixed
    assert got.doubts == [{"ref": "i0", "reason": "The card's garlic is smudged."},
                          {"ref": "o2", "reason": "No time given."}]
    assert ai.checked["pdf"] == b"%PDF-c" and ai.checked["table"] == t and ai.checked["servings"] == 2

    q = store.new("https://example.com/pie")  # a page: the check reads the text Claude structured
    http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<p>Pie: bake it.</p>")))
    process(store, ai, http, q.id, "https://example.com/pie", None)
    assert "Pie: bake it." in ai.checked["text"] and ai.checked["pdf"] is None


@pytest.mark.parametrize("change", ["swap rows", "drop row", "add row", "reorder steps", "invalid"])
def test_check_rejects_reordered_table_as_doubt(change):
    from app.ai import Doubt, TableCheck
    from app.importer import MISFIT, apply_check
    t = two_step()
    bad = t.model_copy(deep=True)
    if change == "swap rows":  # same count, rows moved: product picks would land on the wrong rows
        bad.ingredients[0], bad.ingredients[1] = bad.ingredients[1], bad.ingredients[0]
    elif change == "drop row":
        bad.ingredients.pop()
        bad.ops[1].inputs = ["o1"]
    elif change == "add row":
        bad.ingredients.append(Ingredient(qty=1, unit="", name="parsley"))
        bad.ops[1].inputs = ["o1", "i2", "i3"]
    elif change == "reorder steps":
        bad.ops[0].id, bad.ops[1].id = "o2", "o1"
        bad.ops[1].inputs = ["o2", "i2"]
    else:
        bad.ops[1].inputs = ["o1"]  # oil in no step
    table, doubts = apply_check(t, TableCheck(table=bad, doubts=[Doubt(ref="i0", reason="Garlic: 3 cloves?")]))
    assert table == t
    # the cells aren't marked (their rows don't line up), but nothing the check said is lost
    assert [(d.ref, d.reason) for d in doubts] == [("", MISFIT), ("", "Garlic: 3 cloves?")]
    assert MISFIT == "The check suggested changes that didn't fit; compare with the card."


def test_check_failure_keeps_table(tmp_path):
    from app.ai import AIPaused
    for err in (AIError("Claude unavailable"), AIPaused()):
        store = PendingStore(tmp_path / type(err).__name__)
        p = store.new("chicken.pdf", pdf=b"%PDF-c")
        ai = FakeAI(draft=RecipeDraft(title="Chicken", servings=2, steps=["Sear"], table=two_step()), check=err)
        process(store, ai, httpx.Client(), p.id, None, b"%PDF-c")
        got = store.get(p.id)
        assert got.status == "ready" and got.draft.table == two_step() and got.doubts == []


def test_check_flags_renamed_rows():
    from app.ai import TableCheck
    from app.importer import apply_check
    t = two_step()
    fixed = t.model_copy(deep=True)
    fixed.ingredients[1].name = "chicken thighs"
    table, doubts = apply_check(t, TableCheck(table=fixed, doubts=[]))
    assert table == fixed  # taken, but never silently
    assert [(d.ref, d.reason) for d in doubts] == [("i1", "Renamed from chicken; compare with the card.")]


def test_check_renumbers_claudes_step_ids_like_the_form(tmp_path):
    from app.ai import Doubt, TableCheck
    t = CfeTable(pre=[], ingredients=two_step().ingredients,
                 ops=[Op(id="sear", label="Sear", inputs=["i0", "i1"]), Op(id="fry", label="Fry", inputs=["sear", "i2"])])
    store = PendingStore(tmp_path)
    p = store.new("chicken.pdf", pdf=b"%PDF-c")
    ai = FakeAI(draft=RecipeDraft(title="Chicken", servings=2, steps=["Sear"], table=t),
                check=TableCheck(table=t, doubts=[Doubt(ref="fry", reason="No time."), Doubt(ref="sear", reason="Hot?")]))
    process(store, ai, httpx.Client(), p.id, None, b"%PDF-c")
    got = store.get(p.id)
    assert [(o.id, o.inputs) for o in got.draft.table.ops] == [("o1", ["i0", "i1"]), ("o2", ["o1", "i2"])]
    assert [d["ref"] for d in got.doubts] == ["o2", "o1"]
    ai.check = AIError("down")  # unchecked tables are renumbered too
    q = store.new("chicken.pdf", pdf=b"%PDF-c")
    process(store, ai, httpx.Client(), q.id, None, b"%PDF-c")
    assert [o.id for o in store.get(q.id).draft.table.ops] == ["o1", "o2"]


def test_imports_queue_in_order_one_at_a_time(monkeypatch):
    import threading
    import time as _time
    from concurrent.futures import wait
    from app import importer
    seen, busy, overlap = [], threading.Lock(), []

    def slow(store, ai, http, pid, url, pdf, grocy=None):
        if not busy.acquire(blocking=False):
            overlap.append(pid)
            return
        _time.sleep(0.02)
        seen.append(pid)
        busy.release()

    monkeypatch.setattr(importer, "process", slow)
    first = [importer.enqueue(None, None, None, f"a{i}", None, b"") for i in range(3)]
    second = [importer.enqueue(None, None, None, f"b{i}", None, b"") for i in range(2)]  # a later upload waits its turn
    wait(first + second)
    assert seen == ["a0", "a1", "a2", "b0", "b1"] and overlap == []


def test_create_generic_with_a_brands_name_uses_its_generic(tmp_path):
    """Grocy's product names are unique across brands and generics: an ingredient named like a brand (a scanned
    "Sour cream") must not be created again, which Grocy refuses."""
    g = FakeGrocy()
    bootstrap(g)
    i = ids(g)
    generic = g.create("products", {"name": "sour cream", "qu_id_stock": i.unit["g"]})
    g.create("products", {"name": "Daisy Sour Cream", "qu_id_stock": i.unit["g"], "parent_product_id": generic})
    ai = FakeAI(guess=ProductGuess(generic_name="x", is_new_generic=True, stock_unit="g", package_amount=None,
                                   location="Pantry", best_before_days=1, g_per_unit=1))
    s = Settings("", "", "", "KEY", None, 6, tmp_path, 3)
    assert create_generic(g, ai, httpx.Client(), s, "daisy sour cream ") == generic
    details = {"generic": "Daisy Sour Cream", "stock_unit": "g", "package_amount": None, "location": "Pantry",
               "category": "food"}
    assert create_generic(g, ai, httpx.Client(), s, "Daisy sour cream", details) == generic  # free mode's form too


def test_create_generic_made_meanwhile_is_used_not_refused(tmp_path):
    """Two Saves at once: the other made the product while Claude was guessing; Grocy refuses the second create."""
    g = FakeGrocy()
    bootstrap(g)
    guess = ProductGuess(generic_name="x", is_new_generic=True, stock_unit="g", package_amount=None,
                         location="Pantry", best_before_days=1, g_per_unit=1)

    class Racing(FakeAI):
        def guess_product(self, info, generics, locations, image=None):
            self.made = g.create("products", {"name": "tomato", "qu_id_stock": ids(g).unit["g"]})
            return guess

    ai = Racing()
    s = Settings("", "", "", "KEY", None, 6, tmp_path, 3)
    assert create_generic(g, ai, httpx.Client(), s, "tomato") == ai.made
    assert [p["name"] for p in g.objects("products")].count("tomato") == 1


def test_create_generic_with_an_orphan_brands_name_uses_that_brand(tmp_path):
    """A brand whose generic was deleted still holds its name in Grocy: use it, never create it again."""
    g = FakeGrocy()
    bootstrap(g)
    i = ids(g)
    gone = g.create("products", {"name": "lime", "qu_id_stock": i.unit["piece"]})
    brand = g.create("products", {"name": "Limes", "qu_id_stock": i.unit["piece"], "parent_product_id": gone})
    g.delete("products", gone)
    s = Settings("", "", "", "KEY", None, 6, tmp_path, 3)
    assert create_generic(g, FakeAI(), httpx.Client(), s, "limes") == brand


def test_create_generic_refused_name_found_by_grocys_own_match(tmp_path):
    """Grocy says the name is taken but the lookup didn't match it (a name stored differently): ask Grocy by name."""
    g = FakeGrocy()
    bootstrap(g)
    held = g.create("products", {"name": "lime", "qu_id_stock": ids(g).unit["piece"]})
    real = g.objects
    g.objects = lambda entity, **where: [p for p in real(entity, **where) if where or p["id"] != held]  # lookup misses it
    ai = FakeAI(guess=ProductGuess(generic_name="x", is_new_generic=True, stock_unit="g", package_amount=None,
                                   location="Pantry", best_before_days=1, g_per_unit=1))
    s = Settings("", "", "", "KEY", None, 6, tmp_path, 3)
    assert create_generic(g, ai, httpx.Client(), s, "lime") == held


def test_chosen_servings_reach_claude_and_fill_a_missing_count(tmp_path):
    """Import for 4: Claude is asked for the card's 4 column, and a draft without a count is for 4, not 2."""
    store = PendingStore(tmp_path)
    p = store.new("box.pdf", pdf=b"%PDF-4", servings=4)
    ai = RecordingAI(draft=make_draft([(1, "", "egg")], servings=None))
    process(store, ai, httpx.Client(), p.id, None, b"%PDF-4")
    assert ai.seen["servings"] == 4 and store.get(p.id).draft.servings == 4
    q = store.new("card.pdf", pdf=b"%PDF-2", servings=4)
    process(store, RecordingAI(draft=make_draft([(1, "", "egg")], servings=2)), httpx.Client(), q.id, None, b"%PDF-2")
    assert store.get(q.id).draft.servings == 2  # Claude's amounts are for the count it names: never relabelled


def test_servings_ask_is_sent_with_the_recipe():
    from app.ai import _recipe_content
    content = _recipe_content(pdf=b"%PDF", servings=4)
    assert content[-1]["text"].startswith("Make it for 4 servings and set servings to 4.")
    assert "column" not in _recipe_content(pdf=b"%PDF")[-1]["text"]  # no choice: as the recipe says


def test_process_matches_products_ahead_so_the_review_opens_fast(tmp_path):
    g = grocy()
    garlic = product(g, "Garlic", "piece")
    store = PendingStore(tmp_path)
    p = store.new("card.pdf", pdf=b"%PDF")
    ai = RecordingAI(draft=make_draft([(2, "cloves", "garlic, minced")]),
                     picks=Picks(items=[IngredientPick(index=0, product_id=garlic)]))
    process(store, ai, httpx.Client(), p.id, None, b"%PDF", g)
    got = store.get(p.id)
    assert got.status == "ready" and got.ai_picks == {"garlic, minced": garlic}  # Claude asked now, not on the review
    ai.asked = None
    propose_matches(g, ai, got.draft, got.ai_picks)
    assert ai.asked is None  # the review page reuses the pick: no second Claude call
