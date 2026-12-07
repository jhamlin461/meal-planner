import re
from pathlib import Path

import jinja2

from app.cfe import CfeTable, Ingredient, Op, layout, ncols, steps, validate

BROWNIE = CfeTable(
    pre=["Butter and flour an 8x8-in pan", "Preheat oven to 350°F (170°C)"],
    ingredients=[Ingredient(qty=4, unit="oz", name="unsalted butter"), Ingredient(qty=1, unit="cup", name="sugar"),
                 Ingredient(qty=0.25, unit="tsp", name="vanilla extract"), Ingredient(qty=4, unit="tbsp", name="espresso"),
                 Ingredient(qty=2, unit="piece", name="large eggs"), Ingredient(qty=0.5, unit="cup", name="all-purpose flour"),
                 Ingredient(qty=1/3, unit="cup", name="cocoa powder"), Ingredient(qty=0.25, unit="tsp", name="baking soda"),
                 Ingredient(qty=0.25, unit="tsp", name="table salt")],
    ops=[Op(id="o1", label="melt", inputs=["i0"]), Op(id="o2", label="mix", inputs=["o1", "i1", "i2", "i3"]),
         Op(id="o3", label="mix", inputs=["o2", "i4"]), Op(id="o4", label="fold in", inputs=["o3", "i5", "i6", "i7", "i8"]),
         Op(id="o5", label="bake 350°F 30 to 40 min", inputs=["o4"])])


def shape(grid): return [[(c.text, c.rowspan, c.colspan) for c in row] for row in grid]


def test_brownie_layout():
    g = shape(layout(BROWNIE))
    assert g[0] == [("4 oz unsalted butter", 1, 1), ("melt", 1, 1), ("mix", 4, 1), ("mix", 5, 1), ("fold in", 9, 1), ("bake 350°F 30 to 40 min", 9, 1)]
    assert g[1] == [("1 cup sugar", 1, 1), ("", 3, 1)]
    assert g[4] == [("2 large eggs", 1, 1), ("", 1, 2)]
    assert g[5] == [("1/2 cup all-purpose flour", 1, 1), ("", 4, 3)]
    assert g[8] == [("1/4 tsp table salt", 1, 1)]


def test_layout_scales_quantities():
    assert layout(BROWNIE, scale=2)[0][0].text == "8 oz unsalted butter"


def test_validate_catches_unused_and_noncontiguous():
    bad = BROWNIE.model_copy(update={"ops": [Op(id="o1", label="mix", inputs=["i0", "i2"])]})
    errs = validate(bad)
    assert any("contiguous" in e for e in errs) and any("i1" in e for e in errs)


def test_repeated_ingredient_rows_are_valid():
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=1, unit="cup", name="sugar"), Ingredient(qty=2, unit="piece", name="eggs"),
                                      Ingredient(qty=1, unit="tbsp", name="sugar")],
                 ops=[Op(id="a", label="whip", inputs=["i0", "i1"]), Op(id="b", label="sprinkle", inputs=["a", "i2"])])
    assert validate(t) == []


def test_partial_renders_brownie():
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(Path(__file__).parent.parent / "app" / "templates"))
    html = env.get_template("_cfe_table.html").render(pre=BROWNIE.pre, grid=layout(BROWNIE), ncols=ncols(BROWNIE))
    assert 'rowspan="9"' in html and f'colspan="{ncols(BROWNIE)}"' in html and "Preheat oven" in html


def test_validate_flags_op_without_inputs():
    t = BROWNIE.model_copy(update={"ops": BROWNIE.ops + [Op(id="o6", label="rest", inputs=[])]})
    assert "o6 has no inputs" in validate(t)


def test_op_where_round_trips_and_renders():
    t = BROWNIE.model_copy(update={"ops": [o.model_copy(update={"where": "in a small pot"}) if o.id == "o1" else o
                                           for o in BROWNIE.ops]})
    back = CfeTable.model_validate_json(t.model_dump_json())
    assert back.ops[0].where == "in a small pot" and back.ops[1].where == ""
    old = CfeTable.model_validate({"pre": [], "ingredients": [{"qty": 1, "unit": "", "name": "egg"}],
                                   "ops": [{"id": "o1", "label": "beat", "inputs": ["i0"]}]})  # saved before `where`
    assert old.ops[0].where == ""
    cells = [c for row in layout(t) for c in row]
    melt = next(c for c in cells if c.text == "melt")
    assert melt.where == "in a small pot" and melt.ref == "o1" and cells[0].ref == "i0"
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(Path(__file__).parent.parent / "app" / "templates"))
    html = env.get_template("_cfe_table.html").render(pre=t.pre, grid=layout(t), ncols=ncols(t))
    assert 'melt<span class="cfe-where">in a small pot</span>' in html
    assert html.count('class="cfe-where"') == 1  # steps without a where render as before


def test_packet_text():
    from app.cfe import packet_text
    assert [packet_text(n) for n in (1, 2, 0.5, 1.5, 0.25)] == \
        ["1 packet", "2 packets", "half a packet", "1 1/2 packets", "1/4 packet"]


SAUCE = CfeTable(pre=[], ingredients=[Ingredient(qty=2, unit="tbsp", name="umami ginger sauce", note="(est.)", packets=1),
                                      Ingredient(qty=0.25, unit="tsp", name="salt", note="(for the chicken)"),
                                      Ingredient(qty=5, unit="clove", name="garlic", note="minced")],
                 ops=[Op(id="o1", label="Cook sauce & garlic 2 min", inputs=["i0", "i1", "i2"])])


def test_ingredient_packets_round_trip_and_scale():
    back = CfeTable.model_validate_json(SAUCE.model_dump_json())  # a 2-serving card: 1 packet
    assert back.ingredients[0].packets == 1 and back.ingredients[1].packets is None
    old = CfeTable.model_validate({"pre": [], "ingredients": [{"qty": 1, "unit": "", "name": "egg", "note": ""}],
                                   "ops": [{"id": "o1", "label": "beat", "inputs": ["i0"]}]})  # saved before packets
    assert old.ingredients[0].packets is None
    sauce, salt, _ = (row[0] for row in layout(SAUCE, scale=1.5))  # 3 servings
    assert (sauce.amount, sauce.name, sauce.packets) == ("3 tbsp", "umami ginger sauce", "1 1/2 packets")
    assert sauce.text == "3 tbsp umami ginger sauce" and salt.packets == ""


def test_table_cell_shows_packet_pill():
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(Path(__file__).parent.parent / "app" / "templates"))
    html = env.get_template("_cfe_table.html").render(pre=[], grid=layout(SAUCE), ncols=ncols(SAUCE))
    assert re.search(r'<span class="cfe-amt">2 tbsp</span>\s*<span class="packet">1 packet</span>\s*umami ginger sauce'
                     r'<span class="cfe-note"> \(est\.\)</span>', html), html
    assert re.search(r'1/4 tsp</span>\s*salt<span class="cfe-note"> \(for the chicken\)</span>', html)
    assert re.search(r'5 clove</span>\s*garlic<span class="cfe-note">, minced</span>', html)
    assert html.count('class="packet"') == 1


def test_contiguous_reorders_rows_so_each_step_covers_neighbours():
    from app.cfe import contiguous
    ing = [Ingredient(qty=1, unit="", name=n) for n in ("pork", "salt", "rice", "water", "pepper")]
    # o1 takes pork, salt and pepper (rows 0, 1, 4): not next to each other; o2 cooks rice in water; o3 plates both
    t = CfeTable(pre=[], ingredients=ing, ops=[Op(id="o1", label="Season", inputs=["i0", "i1", "i4"]),
                                                Op(id="o2", label="Simmer", inputs=["i2", "i3"]),
                                                Op(id="o3", label="Plate", inputs=["o1", "o2"])])
    assert any("non-contiguous" in e for e in validate(t))
    fixed, refs = contiguous(t)
    assert validate(fixed) == [] and [g.name for g in fixed.ingredients] == ["pork", "salt", "pepper", "rice", "water"]
    assert refs == {"i0": "i0", "i1": "i1", "i4": "i2", "i2": "i3", "i3": "i4"}
    assert [o.inputs for o in fixed.ops] == [["i0", "i1", "i2"], ["i3", "i4"], ["o1", "o2"]]  # steps unchanged
    assert contiguous(fixed) == (fixed, {})  # already fine: left alone
    broken = t.model_copy(update={"ops": t.ops[:2]})  # two last steps: more than order is wrong
    assert contiguous(broken) == (broken, {})


def test_steps_finish_each_branch_then_name_it_where_it_joins():
    t = CfeTable(pre=[], ingredients=[Ingredient(qty=2, unit="piece", name="eggs"), Ingredient(qty=1, unit="cup", name="milk"),
                                      Ingredient(qty=1, unit="piece", name="onion"), Ingredient(qty=None, unit="", name="salt")],
                 ops=[Op(id="c", label="combine", inputs=["w", "o", "i3"]), Op(id="o", label="chop", inputs=["i2"]),
                      Op(id="w", label="whisk", inputs=["i0", "i1"], where="in a bowl")])
    s = steps(t, scale=2)
    assert [(x.n, x.label) for x in s] == [(1, "whisk"), (2, "chop"), (3, "combine")]
    assert s[0].where == "in a bowl" and [u.amount for u in s[0].uses] == ["4", "2 cup"]
    assert [u if isinstance(u, int) else u.ref for u in s[2].uses] == [1, 2, "i3"]


def test_phone_steps_cross_off_with_the_table():
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(Path(__file__).parent.parent / "app" / "templates"))
    html = env.get_template("_cfe_table.html").render(pre=BROWNIE.pre, grid=layout(BROWNIE), ncols=ncols(BROWNIE),
                                                     steps=steps(BROWNIE), cross="k")
    assert "has-steps" in html and "What you made in step 3" in html
    assert html.count('data-cross="o1"') == 2 and html.count('data-cross="i0"') == 2 and html.count("data-cross-key") == 1
