# Supplier stock and links (DSers)

**Social → Products** compares each option's shop stock with its supplier's, read from DSers once a day and by both
sync buttons (`catalog.suppliers` job). The server has its own DSers login, once:
`cli dsers-login` with the production environment (see "Running things" in `CLAUDE.md`). Tokens live beside the
database in `dsers-auth.json`. Without it the check is skipped.

When a supplier renames, removes or replaces options, DSers can't order ours any more ("SKU changed"):

- **Clear match:** relinked by the job itself. Every broken option of the product must still have the same supplier
  option id and a name that only gained words, and only one supplier option may fit.
- **Anything else:** "Fix supplier link" on the product. The local model suggests an option with its reason, the owner
  approves. The model never writes a link itself, because a wrong one sends the wrong item.
- **Listing gone:** the same place lists others who deliver to `catalog.supplier_country`. Choosing one lines up its
  options for approval; approving moves the whole product to that supplier.

DSers allows a limited number of requests a day per account (500 in December 2026, reset at midnight UTC, shared with
every DSers assistant). A check of 199 products uses about 240, so the sync buttons skip it within 12 hours of the last
one, and a check that hits the limit waits for the reset.

Links are read back after saving, and an unclear write is never repeated. Products on DSers' Advanced mapping are
relinked by hand in DSers. After a relink DSers may change the shop price, if its Automatic Price Update is on.

Code: `services/social_engine/catalog/{dsers,suppliers,supplier_links}.py`, `db/social_engine/supplier_stock.py`,
`test_social_engine_suppliers.py`, `app/routes/app.social.products.tsx`.
