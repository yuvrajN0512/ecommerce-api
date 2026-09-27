# Yuvii Admin Dashboard — page-by-page build plan

**Project:** Yuvii clothing store (Men, Women, Kids)  
**Market:** India, INR, nationwide delivery where a PIN code is serviceable  
**Stack:** React admin UI, Django REST API, PostgreSQL  
**Payments:** Cash on delivery and Razorpay for UPI/cards/net banking  
**Catalogue:** approximately 100 owned-inventory products; actual photos and product data still need to be supplied  
**Customer checkout:** guest ordering remains available. Optional customer accounts are a separate decision; staff accounts are always required.

This is a **Shopify-inspired workflow**, not a copy of Shopify's interface. The goal is a clear left navigation, searchable list pages, focused detail pages, contextual actions, consistent statuses, and a useful home dashboard. Shopify's own admin groups orders, products, customers, analytics and discounts in its navigation; variants and stock are managed with products and inventory, while returns sit in the order workflow. Yuvii will adapt that structure to one clothing store and its actual launch needs.

## Navigation and shared layout

```text
Home
Orders
  All orders · Returns · Draft/manual orders (later)
Products
  All products · Inventory · Categories · Collections
Customers
Discounts
Payments
Shipping
Content
Reviews
Notifications
Analytics
Settings
```

Every page uses the same header: store name, global search, alerts, staff profile and a link to the storefront. Desktop has a persistent sidebar; mobile uses a compact menu with searchable navigation and tables that become cards or scroll safely. List pages have search, filters, saved views, pagination, bulk selection where safe, and export where useful. Detail pages have a primary action, a status badge, an activity timeline and a clear Save/Cancel pattern. Destructive actions require a review step and preserve order and inventory history.

Staff permissions should be role-based: **Owner** (all settings and financial actions), **Catalogue** (products/content), **Operations** (orders/shipping/stock), and **Support** (customer/return details with limited financial access). Keep a timestamped activity log for product changes, stock adjustments, order transitions, refunds and settings changes. Never expose customer contact details in public APIs.

## 1. Home / Overview — `/staff`

**Purpose:** Tell the owner what happened and what needs action today.

- KPI cards: total sales, gross order value, net sales after discounts/refunds, total orders, unique customers, active products, low-stock variants, out-of-stock variants and COD outstanding. Label each definition so a cancelled order is never counted as revenue.
- Date range: today, 7 days, 30 days, custom range; comparison with the previous equivalent period.
- Revenue chart: daily/weekly trend with separate order count and the selected date range. Empty state explains that sales appear after successful payment or COD collection, according to the reporting policy.
- Operational queue: new orders, orders awaiting packing, shipments awaiting tracking, return requests, failed/pending payments, low stock and unpublished products.
- Recent orders table: order number, date, customer, payment, total, fulfilment status and direct link to detail.
- Top-selling products: photo, product/SKU, units, sales and stock remaining; category summary.
- Status breakdown: placed, confirmed, processing, packed, shipped, delivered, cancelled, returned and refunded.
- Quick actions: add product, receive stock, add delivery PINs, create coupon and edit hero banner.

**Data rules:** Revenue calculations use immutable order-item price snapshots, discounts and refund records. The date/time zone is Asia/Kolkata; money is stored in paise and displayed as INR. Pending Razorpay payments and unpaid COD must not appear as collected revenue.

**Acceptance:** Cards match the Orders and Payments reports for the same date range; loading, zero-data and error states are visible.

## 2. Orders — `/staff/orders` and `/staff/orders/:id`

**List page:** Tabs or saved filters for All, New, Confirmed, Processing, Packed, Shipped, Delivered, Cancelled, Returns and Payment issues. Search by order number, mobile or customer name. Filter by date, amount, payment method/status, delivery PIN and fulfilment status. Show selected bulk actions only where the same transition is valid for every order.

**Order detail:**

- Header with order number, timestamp, fulfilment and payment badges; action menu for cancel, print order summary, and (once configured) issue tax invoice.
- Items with product photo, SKU, size, colour, quantity, unit price, discount allocation and line total. Preserve these as purchase-time snapshots even if the product is later edited.
- Customer contact and delivery address, with a copy action. No email requirement for guest orders.
- Price summary: subtotal, coupon, shipping, tax breakdown when configured, total, paid/refunded/due amounts.
- Timeline: placement, payment attempts, confirmation, packing, shipment, delivery, return and refund events, actor and timestamp.
- Fulfilment card: mark confirmed/processing/packed; assign carrier and tracking; mark shipped/delivered. Prevent skipping required steps unless an owner uses a documented override.
- Payment card: Razorpay order/payment IDs and verified state; COD due/collected; reconciliation notes. Never mark a Razorpay payment as paid solely from a browser callback.
- Return card: requested items, reason, decision, inspection, restock choice, replacement or refund.
- Internal notes, visible only to staff; customer notifications shown separately.

**Lifecycle:** `placed → confirmed → processing → packed → shipped → delivered`. Cancellation is permitted before shipment with one-time stock restoration. Returns and refunds are separate linked processes rather than simply changing the fulfilment badge. Invalid transitions return a clear API error.

**Invoice:** A printable order summary already exists. A legally valid GST invoice needs the store's GST details, invoice sequence, tax rules, place-of-supply treatment and a verified template before it is enabled as a tax invoice.

## 3. Products — `/staff/products` and `/staff/products/:id`

**List page:** Search by title, slug, SKU, tag or brand. Filter by Men/Women/Kids, category, brand, active/draft/archived, featured, missing photo and stock state. Columns: image, name, status, category, variants, price range, total stock and updated time. Bulk publish/archive/tag actions require a preview of affected products. Import/export CSV is important for the first ~100 products.

**Product editor:**

- Basics: name, slug, rich/plain description, department, category/subcategory, brand and tags.
- Media: primary photo, gallery, image ordering, alt text, upload progress and a missing-image warning. Real Yuvii product photos replace concept images before launch.
- Pricing per variant: selling price, compare-at/original price, calculated sale display, cost (staff-only, optional) and INR validation.
- Variants: combinations of size and colour, unique SKU, active state, optional variant image, weight and dimensions. Clothing size guide and garment measurements should be product-specific.
- Inventory card: on-hand, reserved, available and low-stock threshold by SKU. Stock changes go through an adjustment form with reason and history; editing a product must not silently overwrite stock.
- Discoverability: SEO title, meta description, clean URL, search preview and internal tags.
- Publishing: draft, active and archived; featured product and collection assignment. Preview before publishing and block publication when required name, price, SKU or photo is missing.

**Delete behavior:** Archive hides a product while retaining order and inventory history. Hard deletion is limited to never-sold draft records after a clear confirmation.

## 4. Inventory — `/staff/inventory`

- Variant-level table: photo, product, SKU, size, colour, on-hand, reserved, available, low-stock threshold and status.
- Views for Low stock, Out of stock and All; search and filters by category/brand.
- Receive stock, correction, damage and return-restock forms. Each adjustment records delta, reason, note, staff member and timestamp.
- History tab: purchase order/order/return reference, before/after balance, actor and reason. Export CSV.
- Order placement reserves or deducts stock atomically; cancellation restores exactly once. Pending online payments need a timed reservation and a release job so abandoned checkouts do not hold stock indefinitely.
- One warehouse/location is enough for Yuvii's first launch. Multi-location transfer, supplier purchase orders and forecasting can follow if operations require them.

## 5. Categories — `/staff/categories`

- Tree view for department → category → subcategory, e.g. Women → Tops → Shirts. Clothing-specific categories should come from actual inventory, not generic sample examples.
- Create/edit name, slug, parent, description, thumbnail, SEO text, sort order and active state.
- Drag or explicit sort controls for storefront menu order. Show product count and links to products in the category.
- Prevent cycles, duplicate slugs and deletion of categories still used by products. Hiding a category must not erase products.

## 6. Collections — `/staff/collections` and `/staff/collections/:id`

- List with image, title, product count, featured/active status and sort order.
- Manual collection editor: title, description, banner image, SEO, product picker, product order, featured flag and publication state.
- Future automatic rules (for example tag = Linen or price range) can be added after manual collections work reliably.
- Published collections appear on the storefront Collections page and can be used in home sections and coupons. Drafts never appear in public APIs.

## 7. Customers — `/staff/customers` and `/staff/customers/:id`

- For the agreed guest flow, group orders by verified mobile number. Show name(s), masked mobile in list, order count, first/last order and lifetime value; reveal full contact only to permitted staff.
- Detail: order history, delivery addresses used, returns, total paid/refunded and internal support notes. Avoid silently merging two different people who share a phone number.
- Email remains optional, not a checkout field. Do not invent an account status for a guest.
- **Optional-account decision:** If requested, add customer registration/login, saved addresses, wishlist and profile while keeping guest checkout. Account identity, phone verification, consent and account deletion need a separate design and tests.

## 8. Discounts — `/staff/discounts` and `/staff/discounts/:id`

- List of active, scheduled, expired and paused codes with redemptions and total discount given.
- Create percentage, fixed-amount and free-shipping codes. Define minimum order, start/end date, total usage limit, optional per-customer limit, applicable products/categories/collections, and first-order eligibility if customer identity can be established.
- Preview eligible cart and calculated discount before activation. Decide whether codes can combine; MVP uses **one code per order** and no stacking.
- Validate eligibility and usage under a database lock at order placement, not only in the browser. Restore usage appropriately if an order is cancelled before fulfilment under the agreed policy.

## 9. Payments — `/staff/payments`

- Tabs: All, Paid, Pending, Failed, Refunded and COD due. Link every row to the related order.
- Razorpay setup card: test/live mode, key ID (masked), webhook health, capture settings and last event time. Secret values are environment variables and never returned to React.
- Payment attempt detail: Yuvii order, Razorpay order/payment IDs, amount/currency, method, authorised/captured/failed state, timestamps and verified webhook/event log.
- Create the Razorpay order server-side using the final backend-calculated amount; open Razorpay Checkout in the browser; verify signatures server-side and reconcile captured status using a webhook or provider API. Make callbacks/webhooks idempotent.
- COD: due amount, delivered amount and staff-recorded collection. Do not count COD as collected when merely placed.
- Refund action: permissions, reason, amount not exceeding captured/collected balance, provider response/reference and final state. A browser button must not merely relabel a payment as refunded.

**Launch gate:** Razorpay test keys, test transactions, webhook secret, capture/reconciliation tests, and then live credentials from the owner. Until configured, online methods are visibly unavailable; COD can operate where the PIN allows it.

## 10. Shipping — `/staff/shipping`

- Serviceability: search/add/edit PIN, bulk import courier PIN list, active status and COD eligibility. “All India” means checking actual coverage, not automatically accepting every six-digit PIN.
- Rate rules: fee by PIN/zone, free-shipping threshold, exceptions and preview of a cart/address quote.
- Shipment queue: packed orders awaiting dispatch, carrier, service, tracking number, label/reference, pickup and delivery status.
- The first version may enter tracking manually. A courier integration such as Shiprocket or a direct carrier API is selected only after the fulfilment provider and account are known.
- Exception view for failed delivery, RTO and address corrections; record the actor and timeline.

## 11. Returns & refunds — `/staff/returns` and `/staff/returns/:id`

- Queue by Requested, Approved, Rejected, In transit, Received, Inspected, Refund pending, Refunded, Replacement and Closed.
- Request detail: original order/item/size/quantity, reason, photos if permitted, policy eligibility, requested resolution, customer contact and chronology.
- Staff decision with reason; instructions/tracking; receive and inspect actual goods; choose whether and how much to restock; arrange replacement or initiate refund.
- Separate the return status from the financial refund status. A return approval does not mean a refund has occurred.
- Customer-facing request form can use a secure order lookup with phone verification or an authenticated account. Do not reveal order data from a guessable order number alone.
- Configure an explicit return window and exclusions with the owner before enabling automatic eligibility or public promises.

## 12. Content — `/staff/content`

- Home hero slides: desktop/mobile image, headline, supporting copy, CTA label/link, sort order, schedule and draft/published state.
- Home sections: department tiles, New Arrivals selection, editorial tiles, brand story, featured products and collections. Each section has a preview and publish control.
- Pages: About, Contact, shipping policy, return/refund policy, privacy policy and terms. Store logo, social links and footer details belong here or in Settings.
- Media library with image dimensions, alt text, file ownership and unused-image visibility. Actual inventory photos are a launch prerequisite.
- Published content is served by public APIs; drafts remain staff-only. Cache invalidation and rollback/version history are later refinements.

## 13. Reviews — `/staff/reviews`

- Queue for Pending, Approved, Hidden and Rejected. Show product, rating, comment, purchase verification, submission date and moderation reason.
- Approve/reject/hide with audit trail. Only approved reviews appear on product pages.
- Guest review submission should require a verified completed order or a secure invitation token to avoid spam and fake reviews. Do not publish unmoderated input.
- Product rating aggregates update from approved reviews only; a product with no reviews displays no fabricated score.

## 14. Notifications — `/staff/notifications`

- Templates and event toggles for order placed, payment captured/failed, shipped, delivered, cancelled, return decision and refund completed.
- Channels: SMS/WhatsApp to the mobile number, and email only when voluntarily supplied. Include consent/opt-out handling as applicable.
- Delivery log with event, recipient (masked), channel, provider ID, sent/failed state, attempts and last error. Retry only safe idempotent events.
- Integrate a selected messaging provider after account, sender/template approval and credentials are available. Do not show “message sent” for a queued or failed event.

## 15. Analytics & reports — `/staff/analytics`

- Sales report by day/week/month with gross, discounts, refunds, shipping, net collected, COD due and average order value.
- Orders report by status, payment method, location/PIN and fulfilment time.
- Product and category report: units sold, revenue, returns, sell-through and low-stock list.
- Customer report: guest repeat purchase by mobile, cohort/retention only after identity and privacy rules are settled.
- Coupon and shipping reports: redemptions, discount cost, free-shipping use, delivery costs and RTO.
- Export CSV with date filters and access control. Definitions must be documented and match dashboard cards; reports use Asia/Kolkata calendar dates.

## 16. Settings — `/staff/settings`

- **General:** store name, logo, contact, support hours, address, timezone and INR currency.
- **Tax/invoice:** GST registration, product tax category/rate, inclusive/exclusive pricing, invoice numbering, business address and verified invoice template. Consult the store's accountant before activation.
- **Checkout:** enable/disable switch, guest flow, COD switch, order limits, cancellation rules and one-coupon policy.
- **Payments:** Razorpay mode/health (secrets remain on server), COD collection policy and refund method.
- **Shipping:** PIN coverage import, rate rules, free-shipping threshold, carrier credentials and tracking URL template.
- **Returns:** eligibility window, exclusions, refund timing and written policy.
- **Notifications:** provider/channel settings and template approval status.
- **Staff & security:** invite/deactivate staff, roles, session management, two-factor authentication, audit log and backup/export controls.
- **Policies:** About/contact/footer/privacy/terms links, with publication and change history.

Use a visible confirmation for changes that immediately enable checkout, change payment mode or alter shipping rates. Keep an audit event for every such change.

## Customer-facing dependencies

The storefront path is **Home → Category/Collection → Product → Bag → Delivery → Payment → Review → Confirmation → Order lookup/tracking**. Search, filters and responsive mobile pages are part of the launch flow. Guest checkout uses name, 10-digit mobile and six-digit PIN, without a mandatory email or customer account. A secure order lookup/tracking view should show fulfilment and return eligibility without exposing another shopper's address. Wishlist, saved addresses, profile and account order history belong to the optional account phase if approved.

The frontend must never use mock catalogue IDs to place real orders. It switches to backend catalogue data only after actual inventory, sizes, prices, photos and delivery PIN rules have been loaded and reviewed. The backend always recalculates totals and checks stock.

## Build phases and review gates

| Phase | Deliverable | Exit check |
| --- | --- | --- |
| 0. Foundation | Staff sign-in, roles, audit events, migrations, environment configuration | Unauthorized users cannot read or change staff data; backups and secrets are defined |
| 1. Catalogue | Products, variants, images, categories, collections, CSV import for ~100 items | Real product data and photos reviewed; no broken images, duplicate SKUs or missing prices |
| 2. Inventory & shipping | Variant stock, adjustment history, low-stock thresholds, PIN coverage, fees and COD flags | Oversell and double-restock tests; real coverage list imported and spot-checked |
| 3. Guest COD checkout | Quote, coupon, address, order, idempotency, confirmation and order lookup | End-to-end mobile/desktop test from live product to COD order and staff fulfilment |
| 4. Razorpay | Test order creation, hosted Checkout, signature/webhook verification, capture reconciliation, refund path | Test success/failure/retry/duplicate webhook/abandoned payment scenarios pass before live keys |
| 5. Admin operations | Full order detail, packing/shipping/tracking, customers, printable documents, returns | Staff can resolve normal and exception orders without editing the database directly |
| 6. Content & growth | Home CMS, reviews, messaging, analytics and reports | Published content appears correctly; reports reconcile; notifications have delivery logs |
| 7. Launch readiness | Legal policies/tax invoice, accessibility, performance, backups, monitoring and support runbook | Owner signs off actual inventory, payments, courier coverage, policies and test orders |

The phases can overlap where dependencies allow, but **hosting is deliberately outside this plan** as requested earlier. Each phase should be demonstrated in the browser and backed by API tests for its financial, inventory and permission rules.

## Current state versus planned work

The existing code already has a React staff area with sign-in, overview cards, product and variant editing, basic orders, inventory adjustments/history, categories, coupons, guest-customer grouping, delivery PINs, banners and store settings. Django has PostgreSQL configuration, staff APIs, guest COD order/quote logic and an audit trail for stock. The storefront defaults to sample products until `VITE_DATA_SOURCE=api` and real inventory are configured. This is a **working foundation**, not a launched store.

The next concrete work is to finish the catalogue/collections and real-data integration, complete the COD end-to-end flow, then implement the selected Razorpay payment lifecycle. Returns, reviews, notifications, full content management, courier automation and legally valid tax invoices still require the workflows and information described above. No live payment or message should be claimed before the provider credentials, verification and operational tests exist.

## Decisions needed from the owner

1. Supply the first product catalogue with SKU, name, department/category, colour, size, price, stock and actual photos; confirm whether image upload or a shared folder will be used.
2. Provide the courier/PIN coverage and shipping price rules, plus COD exclusions, return window and policy.
3. Configure Razorpay test credentials and webhook secret, then later live credentials after test sign-off. Secrets go only into backend environment variables.
4. Confirm GST registration, tax-inclusive pricing and invoice details with the business accountant.
5. Confirm whether optional customer accounts should be added while preserving guest checkout.
6. Choose any courier and notification providers when those integrations become necessary.

## Reference basis

The information architecture and operational patterns are adapted from Shopify's public documentation: [admin navigation](https://help.shopify.com/en/manual/shopify-admin/shopify-admin-overview), [Home metrics](https://help.shopify.com/en/manual/shopify-admin/shopify-home), [products and variants](https://help.shopify.com/en/manual/products), [inventory](https://help.shopify.com/en/manual/products/inventory/setup), and [returns](https://help.shopify.com/en/manual/fulfillment/managing-orders/returns). Yuvii's implementation and branding remain its own.
