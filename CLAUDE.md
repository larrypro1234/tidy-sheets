# Notes for Claude working on Tidy Sheets

## Supplier rules (from the user)
- **200+ units only:** when scraping a site or reporting new items/offers, leave out anything with fewer than 200 units. Don't list or mention the smaller ones.
- **Global** (the "global" company in Tidy Sheets): MOQ is **$3,500** by default. When converting or merging Global offer files, fill MOQ with `$3,500` for any item whose sheet gives no MOQ. If the sheet states an MOQ (e.g. "20 cases/SKU & $3,500 Total", "1 Pallet / Location"), keep the sheet's MOQ.
- **Shepher Toys** (shepher.com): our cost is the **Red Dot Special** price, not the Base Price. On shepher.com the Red Dot price is the Shopify `compare_at_price` (the regular `price` is the Base Price).

## PayWut (paywut.com) scans
The user buys high-quantity lots from PayWut. When asked to scan PayWut or "check what's new on PayWut":
- Run `python3 tools/paywut.py new` for **only new listings** (products not in `paywut/known.csv`; a few minutes).
  Run `python3 tools/paywut.py full` for the **whole store** with real stock (about an hour; ~9,000 products, run it in the background).
- `paywut/known.csv` is the memory of everything PayWut has listed (stock and UPC for products whose page was checked).
  Columns `og_stock` / `og_units` are the user's **original full scan of Nov 26, 2026** (281 products had 200+ then; 0 = sold out then; blank = listed after that). Never overwrite them. `stock` / `units` / `checked_at` are the latest check.
  A `full` run compares with the last check (restocks, products that newly reached 200+), and its spreadsheet shows "Units Last Check" and "Units Nov 26" next to today's units.
  **After every run, commit and push `paywut/known.csv`**, or the next chat won't know what was already seen. The scratchpad gets wiped, so the repo is the only lasting copy.
- What the user wants: products with **200+ units**. Units = stock left × pack size, but multiply **only separate retail items** (a 6-pack with 50 left = 300 units). A single package with a count inside (TENA 14 pack of underwear) counts as 1, and counts over 24 count as 1 (bulk). Unclear ones go on a "Check pack" tab. The script does this.
- Stock and UPC come from the product page (`?section_id=template--20167338754285__main`): `data-max` / "N Remaining", and JSON-LD `gtin`. products.json "available" is not reliable (sold-out items still say available), and its `updated_at` changes for every product at once, so it can't detect restocks; only a `full` run finds restocks.
- Be gentle: 2 threads, ~1s between pages. PayWut blocked us with 403 once; the script waits and retries.
- Give the user the spreadsheet from `paywut/out/` (UPC, Title, Unit Price = our cost, Units Available), which Tidy Sheets scans. No photos and no "NO AMAZON" labels.
- For long scans, tell the user when they finish, by phone notification if possible.
