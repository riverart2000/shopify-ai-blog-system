# Supplier stock and links (DSers)

**Social → Products** compares each option's shop stock with its supplier's, read from DSers once a day and by both
sync buttons (`catalog.suppliers` job). The server has its own DSers login, once:
`cli dsers-login` with the production environment (see "Running things" in `CLAUDE.md`). Tokens live beside the
database in `dsers-auth.json`. Without it the check is skipped.

When a supplier renames, removes or replaces options, DSers can't order ours any more ("SKU changed"):

- **Clear match:** relinked by the job itself. Every broken option of the product must still have the same supplier
  option id and a name that only gained words, and only one supplier option may fit.
- **Anything else:** "Fix supplier link" on the product. The local model suggests an option with its reason, the owner
  approves, because a wrong link sends the wrong item.
- **Option sold out:** an option still on sale while its supplier has 0 is set to 0. DSers' own stock updates normally do
  this first; it is the safety net if they are off or late. DSers puts the stock back when the supplier restocks.
- **Listing gone:** the product's shop stock goes to 0 first, so nobody can buy it in the meantime. It is set to the
  supplier's stock again when a new supplier is linked (by the job or the owner) or the old one comes back.
- **Fast delivery first:** in every country the product is sold in, a new supplier must either ship from inside it
  (within `catalog.auto_supplier_local_days`) or arrive in under 8 days (`catalog.auto_supplier_abroad_days`). Slower
  suppliers are only listed for the owner, below the fast ones.
- **Listing gone, same product found:** the product moves to the first supplier that passes every check. The local model
  compares the main photos of all 20 listings DSers finds (each once), then matches every option by photo and name (none may be left over or shared). Then each
  option may cost at most `catalog.auto_supplier_cost_change_pct` more than the cost Shopify has for ours, and delivery at
  most `catalog.auto_supplier_shipping_pct` of our price (`supplier_cost.py`, at the European Central Bank's daily rate).
  Moves are in the activity log. "Use this supplier" runs the same checks and links at once when they pass. Products
  with more than 12 option photos in total are left to the owner.
- **Listing gone, otherwise:** the same place lists others who deliver to `catalog.supplier_country`. Choosing one lines up its
  options for approval; approving moves the whole product to that supplier.
- **Sold out:** when the supplier still lists the product but had none of an option at two checks running, the check
  looks for another supplier under the same rules, and the new one must have `catalog.sold_out_min_stock` of every
  option. No clear match: the suppliers found are offered in the same place. Each check looks up at most
  `catalog.sold_out_searches` products, fully sold-out ones first, and each again after `catalog.sold_out_retry_days`.
  It stops once `catalog.dsers_optional_requests` requests were logged that day (UTC), which keeps the rest for the
  stock check and the owner. Products on Advanced mapping or with several suppliers are left alone.

DSers allows a limited number of requests a day per account (500 in December 2026, reset at midnight UTC, shared with
every DSers assistant), so stock is read for ten products a request, using the option links stored at the last full read
(`links_json`). DSers counts stock per delivery country, so each product is asked for in its own. A product is read in
full, one request, when its links are unknown or changed, and otherwise once in `catalog.full_read_checks` checks. The sync
buttons skip it within 12 hours of the last one, and a check that hits the limit waits for the reset.

A product without any supplier stock is looked into (full read, links, other suppliers) once, then again only when its
supplier, that supplier's listing or options, our options or its markets change, or after `catalog.broken_link_recheck_days`.
Its listing is still read every check, in bulk. A link repaired by hand in DSers to the same supplier shows no such
change: "Check now" on the product reads it at once (`catalog.supplier_check` job, about 10 requests). Products with only
some options broken are read every check, because the others still sell.

Links are read back after saving, and an unclear write is never repeated. Products on DSers' Advanced mapping are
relinked by hand in DSers. After a relink DSers may change the shop price, if its Automatic Price Update is on.

Code: `services/social_engine/catalog/{dsers,suppliers,supplier_links,supplier_cost}.py`, `db/social_engine/supplier_stock.py`,
`test_social_engine_suppliers.py`, `app/routes/app.social.products.tsx`.
