#!/usr/bin/env python3
"""Hide the "Ships From" option from shoppers, on a copy of the live theme.

The option stays in Shopify and in the page: the theme only stops showing it on the product
page, in quick add, in the sticky buy bar and in cart lines. On a product with several values
the shopper buys the value the theme has selected (its first variant in stock); those products
are listed in needs-review.md with that value and the choices that have no stock under it. The option's name is a theme setting (Theme settings → Variant pickers).

Dry run (default) checks every edit against the source theme and writes the review list.
--apply duplicates the source theme (once; later runs reuse the copy) and edits the copy.
--theme <id> edits that theme instead, for example the live one after the copy is approved.

Usage (from the repo root, production database):
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-11-hide-ships-from/apply.py [--apply] [--theme <id>]
"""
import json, pathlib, sys, time

HERE = pathlib.Path(__file__).resolve().parent
PLAN = json.loads((HERE / "plan.json").read_text())
# Same shop, same login and same Shopify API version as the 4 Dec change: use its helpers.
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import APPLY, DOMAIN, gql, mutate  # noqa: E402

GID = "gid://shopify/OnlineStoreTheme/"
POSITION = """{%- liquid
        capture hidden_option_position
          render 'hidden-option-position', product: PRODUCT
        endcapture
        assign hidden_option_position = hidden_option_position | plus: 0
      -%}"""
HIDDEN = "{% if product_option.position == hidden_option_position %}hidden{% endif %}"
TITLE = "{% render 'visible-variant-title', variant: VARIANT, product: PRODUCT %}"

# (file, text that must be there exactly once, what replaces it)
EDITS = [
    ("snippets/variant-main-picker.liquid",
     """<form class="variant-picker__form">
      {%- for product_option in""",
     """<form class="variant-picker__form">
      """ + POSITION.replace("PRODUCT", "product_resource") + """
      {%- for product_option in"""),
    # The three ways the theme draws an option: plain text (one value), buttons, dropdown.
    ("snippets/variant-main-picker.liquid",
     """data-testid="variant-option-single"
          >""",
     """data-testid="variant-option-single"
            """ + HIDDEN + """
          >"""),
    ("snippets/variant-main-picker.liquid",
     """ref="fieldsets[]"
            {{ option_id_attribute }}
          >""",
     """ref="fieldsets[]"
            {{ option_id_attribute }}
            """ + HIDDEN + """
          >"""),
    ("snippets/variant-main-picker.liquid",
     '<div class="variant-option variant-option--dropdowns">',
     '<div class="variant-option variant-option--dropdowns" ' + HIDDEN + '>'),
    # The bar names an out-of-stock choice from the ticked buttons: leave the hidden option out.
    ("assets/sticky-add-to-cart.js",
     "variantPicker.querySelectorAll('input:checked')",
     "variantPicker.querySelectorAll('.variant-option:not([hidden]) input:checked')"),
    ("snippets/variant-picker-styles.liquid",
     """  .variant-option + .variant-option {
    margin-top: var(--padding-lg);
  }
""",
     """  .variant-option + .variant-option {
    margin-top: var(--padding-lg);
  }

  .variant-option[hidden] {
    display: none;
  }

  .variant-option[hidden]:first-child + .variant-option {
    margin-top: 0;
  }
"""),
    ("sections/product-information.liquid",
     "{% assign variant_title = current_variant.title | escape %}",
     "{% capture variant_title %}" + TITLE.replace("VARIANT", "current_variant").replace("PRODUCT", "product")
     + "{% endcapture %}"),
    ("blocks/buy-buttons.liquid",
     "{{ closest.product.selected_or_first_available_variant.title }}",
     TITLE.replace("VARIANT", "closest.product.selected_or_first_available_variant").replace("PRODUCT", "closest.product")),
    ("snippets/cart-products.liquid",
     """<dl class="cart-items__variants">
                          {%- for option in item.options_with_values -%}
""",
     """{%- liquid
                          capture hidden_option_position
                            render 'hidden-option-position', product: item.product
                          endcapture
                          assign hidden_option_position = hidden_option_position | plus: 0
                          assign last_visible_option = item.options_with_values.size
                          if hidden_option_position == last_visible_option
                            assign last_visible_option = last_visible_option | minus: 1
                          endif
                        -%}
                        <dl class="cart-items__variants">
                          {%- for option in item.options_with_values -%}
                            {%- if forloop.index == hidden_option_position -%}
                              {%- continue -%}
                            {%- endif -%}
"""),
    ("snippets/cart-products.liquid",
     "{%- if forloop.last != true %},&nbsp;{% endif -%}",
     "{%- if forloop.index != last_visible_option %},&nbsp;{% endif -%}"),
]


def edited(name, text):
    for file, find, replace in EDITS:
        if file != name or replace in text:
            continue  # already applied on an earlier run
        if text.count(find) != 1:
            raise SystemExit(f"{name}: expected this text exactly once, found {text.count(find)} times:\n{find}")
        text = text.replace(find, replace)
    return text


def with_setting(text):
    schema, s = json.loads(text), PLAN["setting"]
    group = next(g for g in schema if g.get("name") == s["group"])
    group["settings"] = [x for x in group["settings"] if x.get("id") != s["definition"]["id"]] + [s["definition"]]
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def target_theme():
    if "--theme" in sys.argv:
        return GID + sys.argv[sys.argv.index("--theme") + 1]
    themes = gql("{ themes(first:50){ nodes{ id name } } }")["themes"]["nodes"]
    copy = next((t["id"] for t in themes if t["name"] == PLAN["copy_name"]), None)
    if copy or not APPLY:
        return copy
    made = mutate("mutation($id:ID!,$n:String){ themeDuplicate(id:$id, name:$n){ newTheme{id} userErrors{field message} } }",
                  {"id": GID + PLAN["source_theme_id"], "n": PLAN["copy_name"]}, "themeDuplicate")
    copy = made["newTheme"]["id"]
    while gql("query($t:ID!){ theme(id:$t){ processing } }", {"t": copy})["theme"]["processing"]:
        time.sleep(3)
    return copy


def theme():
    target = target_theme()
    read_from = target or GID + PLAN["source_theme_id"]   # dry run before the copy exists: check against the source
    print("Theme", read_from.split("/")[-1], "" if target else "(source; the copy is made with --apply)")
    names = sorted({e[0] for e in EDITS}) + ["config/settings_schema.json"]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:20){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""",
                {"t": read_from, "f": names + [f"snippets/{s}" for s in PLAN["snippets"]]})["theme"]["files"]["nodes"]
    now = {n["filename"]: n["body"]["content"] for n in nodes}
    files = {f"snippets/{s}": (HERE / s).read_text() for s in PLAN["snippets"]}
    # The setting before the files that read it.
    files = {"config/settings_schema.json": with_setting(now["config/settings_schema.json"]), **files}
    files.update({name: edited(name, now[name]) for name in names[:-1]})
    for name, text in files.items():
        if now.get(name) == text:
            print(f"  {name}: already done")
            continue
        print(f"  {name}: {'write' if APPLY else 'would write'}{' (new)' if name not in now else ''}")
        out = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
          upsertedThemeFiles{filename} userErrors{filename code message} } }""",
                     {"t": target, "f": [{"filename": name, "body": {"type": "TEXT", "value": text}}]}, "themeFilesUpsert")
        if out is not None and not out["upsertedThemeFiles"]:
            raise SystemExit(f"{name} was not written: " + json.dumps(out)[:600])
    if target:
        number = target.split("/")[-1]
        print(f"  Preview: https://{DOMAIN}?preview_theme_id={number}")


def review():
    """List the products where hiding the option also hides a real choice (several values)."""
    wanted, cursor, one, several, near = PLAN["setting"]["definition"]["default"].strip().lower(), None, 0, [], []
    while True:
        page = gql("""query($c:String){ products(first:50, after:$c){ pageInfo{hasNextPage endCursor}
          nodes{ handle title status options{ name values }
            variants(first:250){ nodes{ availableForSale selectedOptions{ name value } } } } } }""", {"c": cursor})["products"]
        for p in page["nodes"]:
            for o in p["options"]:
                name = o["name"].strip().lower()
                if name == wanted and len(o["values"]) == 1:
                    one += 1
                elif name == wanted:
                    several.append((p, o))
                elif "ship" in name or "warehouse" in name:
                    near.append((p, o))
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    def row(p, o):
        # By stock only: a market that does not sell the first variant gets its own first one.
        variants = [({s["name"]: s["value"] for s in v["selectedOptions"]}, v["availableForSale"]) for v in p["variants"]["nodes"]]
        rest = lambda opts: " / ".join(v for k, v in opts.items() if k != o["name"]) or "the product"
        chosen = next((opts[o["name"]] for opts, ok in variants if ok), None)
        buyable = {rest(opts) for opts, ok in variants if ok and opts[o["name"]] == chosen}
        lost = sorted({rest(opts) for opts, ok in variants if ok} - buyable)
        return (f"| [{p['title']}](https://{DOMAIN}/products/{p['handle']}) | {p['status'].lower()} | {', '.join(o['values'])} "
                f"| {chosen or 'nothing in stock'} | {'; '.join(lost) or 'none'} |")

    name = PLAN["setting"]["definition"]["default"]
    lines = [f"# \"{name}\" option: products to review", "",
             f"Written by `apply.py` on {time.strftime('%Y-%m-%d')}. The option is hidden on every product. {one} products have one value, "
             f"so nothing changes for the shopper. {len(several)} have several: there the shopper can no longer choose and buys the "
             "selected value, the product's first variant in stock. Choices in stock only under another value cannot be bought "
             "until the product's variants are tidied (keep one value per product).", "",
             "## Several values", "", "| Product | Status | Values | Shopper gets | In stock only under another value |", "|---|---|---|---|---|"]
    lines += [row(p, o) for p, o in sorted(several, key=lambda x: (x[0]["status"], x[0]["title"]))]
    lines += ["", "## Similar option names that are not hidden", "", "| Product | Status | Option | Values |", "|---|---|---|---|"]
    lines += [f"| [{p['title']}](https://{DOMAIN}/products/{p['handle']}) | {p['status'].lower()} | {o['name']} | {', '.join(o['values'])} |"
              for p, o in near] or ["| none | | | |"]
    (HERE / PLAN["review_file"]).write_text("\n".join(lines) + "\n")
    print(f"Products with the option: {one} with one value, {len(several)} to review (several values), "
          f"{len(near)} with a similar name. List: {PLAN['review_file']}")


if __name__ == "__main__":
    print("APPLYING to a copy of the live theme" if APPLY else "DRY RUN (add --apply to make the copy and edit it)")
    theme()
    review()
