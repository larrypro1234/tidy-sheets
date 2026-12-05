# Tidy Sheets

A small app for vendor inventory spreadsheets. Upload a vendor's file and it:

- **Reads PDF price lists** too (dragged in, uploaded or from the Downloads bar), when the PDF is a table with UPCs: columns, wrapped descriptions and product photos come through as if it were a spreadsheet. Card-style flyers and catalogs aren't tables; those need converting first.
- **Opens quirky exports**: some systems (e.g. The Bazaar's InventoryBalance export) write cell addresses in lowercase, which Excel tolerates but other readers reject; the app repairs that copy in memory and reads it.
- **Shows product pictures** that suppliers put in their sheets (a Photo column; hover to enlarge), and long web links as short clickable links.
- **Cleans it up**: finds the header row, removes blank rows, duplicates and totals rows, trims spaces, and reads numbers, prices and dates.
- **Offer mode**: for suppliers who want you to name a price. Instead of ROI on their cost, the app shows **Max offer**: the most to pay per unit for 40% ROI ((Amazon price − fees) ÷ 1.40, divided by the pack size of the Amazon listing). On by itself when a file has no price column; the Offer mode switch turns it on for any file. The **% ROI box** next to the switch sets the ROI target (40% by default; type 100 for a 100% ROI offer). It's remembered on this Mac.
- **Take-all lot**: for a seller who wants one price for the whole manifest. The switch checks **every** line on Amazon (no 300-unit minimum), turns Offer mode on, and adds up the lot: **Take-all offer = each line's units × its Max offer**, at your ROI target. Lines not on Amazon, or with no room for profit, count as $0; the total of just the products that pass the price, rank and sales checks is shown too.
- **Shades under a product line**: when a supplier lists a product once with its price and its shades underneath with only a UPC and quantity (Rare Beauty style), each shade gets the product's price and name ("Soft Pinch Blush Powder – Cheer"); the product line and category rows are dropped.
- **One row per UPC**: when a vendor lists the same UPC more than once at the same price (for example at several warehouses), the quantities are added up and the row is marked "×3 added" (hover to see each location). At different prices, the app keeps the listing with enough stock and the lowest cost, marked ×2, ×3…
- **Uses the right price as our cost**: a special price filled in for most rows ("Red Dot Special", "Promo", "Sale Price", "Clearance") beats the regular "Base Price"; a "Sell/Offer/Asking Price" beats an "Orig Cost"; a price with tariff or landing included beats the base price.
- **Rejects low stock**: products with less than 300 units available (the available-quantity column; when it counts cases, cases × pack size).
- **Remembers each company**: a company whose name is written in the file name wins ("Bazaar 12-01-26 …" → The Bazaar, "BetterCloseouts-…" → Better close outs); otherwise the start of the file name you used for a company before (e.g. `BAZ-…` → The Bazaar), or chosen from the Company menu. Month names and words like "merged" or "scan" don't count as a company. A file-name start belongs to one company only, so picking the right company once undoes an earlier wrong pick.
- **Warns about the wrong company**: when the file name names a different company than the one chosen, a red line says so with a **Switch** button.
- **Fix in History**: each History row has a **Fix** button that moves that whole file (that day's upload) to the right company.
- **Applies that company's bans**: any product whose text contains a banned word or brand.
- **Marks new products**: ones you haven't seen from that company before.
- **Scan on Keepa**: checks each remaining UPC on Amazon and keeps only products that are on Amazon, at least $6.99, at least 40% ROI, a sales rank of 350,000 or better, and 50+ bought in at least one month of the past year (from Amazon's "bought in past month" figure). Listings without that figure are judged by how often their sales rank dropped in the last 30/90 days (shown as "~N/mo est."), and are only rejected if that estimate is under 50; with no data at all, the sales rank rule decides. Products with no sales rank are rejected. Products listed **without a UPC** but with a brand and **model / part number** (e.g. a "Model #" column) are found with a Keepa product search instead (about 10 tokens each); only a listing whose model or part number matches is accepted, shown as "matched by model #", or "close model match, check" when only the color/region letters at the end differ. When a supplier gives a 14-digit case code (the shipping-box barcode, e.g. 10023100121847) that Amazon doesn't list, the scan also looks up the single unit's UPC it contains (023100121840) and shows "unit UPC …" under the ASIN.
  ROI = (Amazon price − referral fee − FBA fee − our cost) ÷ our cost, where our cost is the supplier's unit cost times the number of units in the Amazon listing (a 12-pack listing of a single tube costs 12 tubes), using each product's fees from Keepa (15% + $3.50 when Keepa has none).
  Amazon price = the lowest of the buy box, Amazon's own offer and the cheapest FBA offer, so ROI is never overstated.
  Results never expire, so a product is only scanned once. **Refresh prices** re-checks just the products in Kept.
- **Re-checks old Amazon prices**: Amazon results more than 7 days old are checked again when you press Scan, including products that didn't pass. One that passes now goes back to Kept, tagged **"price went up (was $X)"** (or "now on Amazon"). Products you rejected by hand stay hidden.
- **Price watch** (button next to History): looks at every company's offers from the last 60 days (you can change it), re-checks on Keepa the ones that were too cheap on Amazon or short on ROI, and lists the ones that pass now: company, UPC, our cost, qty, Amazon price then and now, ROI now. About 1 Keepa token per product; products you rejected or banned are skipped.
- **Picks up where you left off**: the last uploaded file, its company and your tab come back after a refresh, an update or reopening the app.
- **Post to your public catalog**: the Post button on a product in Kept or New opens a box with the brand, Amazon photo (from Keepa, 1 token) and UPC filled in; the price (our cost per unit), MOQ (the total qty) and EXP (the best-by date) are filled in from the row and can be changed; it is added as a new row to the catalog sheet. Only those fields are sent, never the vendor. One-time setup: a small Apps Script in the catalog sheet (Tidy Sheets shows the steps and the script). A UPC already in the catalog is not added twice.
- **History**: every product in every uploaded file is recorded (UPC, company, date, our cost, qty, file). Click **History** and look up a UPC (any format, or part of one) or words from the product name to see every company that offered it and when.
- **Reject products by hand**: the Reject button on any product hides it from that company for good, even when the same file comes again. The **You rejected** tab has an Undo button.

Your data (companies, bans, products seen, Keepa key and results) is saved in `~/TidySheetsData/tidy.db` on your computer and is never uploaded to GitHub.

## Install (Mac, once)
Paste this into Terminal and press Enter:

```bash
mkdir -p ~/TidySheets && curl -fsSL https://raw.githubusercontent.com/larrypro1234/tidy-sheets/main/app.py -o ~/TidySheets/app.py && printf '#!/bin/bash\ncd ~/TidySheets && python3 app.py\n' > ~/Desktop/"Tidy Sheets.command" && chmod +x ~/Desktop/"Tidy Sheets.command" && open ~/Desktop/"Tidy Sheets.command"
```

On first run it brings over anything saved in the earlier Tidy Sheets Chrome extension (Keepa key, companies, bans, products seen, Keepa results).

## Running it
Double-click **Tidy Sheets** on the Desktop. The app opens in your browser. Click **Quit app** in the top right to turn it off.

## Updates
The app checks this repository for a newer `VERSION` when it starts (and every 30 minutes while open) and shows an **Update now** bar.
To ship a change: edit `app.py`, increase `VERSION`, and push to `main`.
