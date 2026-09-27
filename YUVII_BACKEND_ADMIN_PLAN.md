# Yuvii backend and admin build plan

**Version:** 1.0 · 22 September 2026  
**Scope:** Django REST API, PostgreSQL, and a Shopify-style management panel for Yuvii's own clothing store. Hosting and deployment are intentionally left for a later discussion.

## Decisions already made

| Area | Yuvii decision |
| --- | --- |
| Store | One own-brand store with about 100 products across Men, Women, and Kids |
| Customer checkout | Guest checkout; no customer account or email address required |
| Contact | Mobile number for order communication |
| Address | Indian delivery address with an exactly six-digit numeric PIN code |
| Currency | INR |
| Payment choices | Online payment and cash on delivery (COD), subject to provider and serviceability setup |
| Inventory | Yuvii already has physical stock; track each sellable size/colour SKU |
| Admin access | Only Yuvii owner and authorized staff sign in |
| Delivery | India-wide intent; each PIN code still needs a serviceability check |

The current React storefront is a preview. Its sample products, prices, images, bag, and three-step checkout are not yet connected to live stock, payments, or order creation.

## What “like Shopify” means for Yuvii

Build a familiar, efficient **management workflow**, not a copy of Shopify's branding or every Shopify feature. Shopify's product area combines products, variants, media, collections, inventory, and bulk management; its order area supports filtering, payment and fulfillment statuses, returns, and refunds. Yuvii should implement the subset that an own-brand, roughly 100-product store needs. The Django admin can serve as a protected operational fallback, while a custom React admin gives staff the polished dashboard, navigation, filters, and guided forms they expect. [Shopify products](https://help.shopify.com/en/manual/products), [Shopify orders](https://help.shopify.com/en/manual/fulfillment/managing-orders).

### Proposed admin navigation

1. **Overview** — new orders, orders to pack, low stock, sales snapshots, and recent activity.
2. **Orders** — search, filter, inspect, confirm, cancel, pack, ship, mark delivered, and handle returns/refunds.
3. **Products** — create/edit products, images, prices, sizes, colours, SKU variants, status, and collections.
4. **Inventory** — stock by SKU, adjustments with reasons, low-stock alerts, and import/export.
5. **Collections** — Men/Women/Kids and curated groups used by the storefront.
6. **Customers** — guest order contact records, searched primarily by mobile number; no customer login.
7. **Discounts** — simple codes and scheduled offers, added only after core checkout is reliable.
8. **Content** — hero slides, homepage sections, and basic store pages.
9. **Reports** — orders, sales, best-selling SKUs, and stock movement.
10. **Settings** — staff roles, shipping/PIN rules, COD rules, payment configuration, taxes, and policies.

Each list page should have search, useful filters, sorting, pagination, status badges, bulk actions where safe, and a clear detail page. Use the existing Yuvii visual language rather than imitating Shopify's exact interface.

## Architecture

```text
React storefront ───────┐
                        ├── Django REST API ── PostgreSQL
React admin panel ───────┘          │
                                   ├── Product image storage
                                   ├── Payment provider (selected later)
                                   ├── SMS provider (selected later)
                                   └── Shipping partner (selected later)
```

- Keep **`frontend/`** and **`backend/`** separate. The custom admin can live in the React project under protected `/admin/*` routes, with separate admin components and API clients.
- Django is the sole authority for product prices, stock, shipping eligibility, discounts, and order totals. React only presents the server's result.
- PostgreSQL holds transactional records. Images are files/object storage references, not database blobs.
- Use Django REST Framework for versioned JSON endpoints. Use Django migrations for schema changes.
- Retain Django's built-in admin as an emergency back-office tool, but do not rely on it as the final Shopify-style staff experience.
- Customer checkout never creates a login. Admin accounts are separate and require strong authentication.

### Suggested backend modules

```text
backend/
├── config/                 # settings, URLs, security, API versioning
├── apps/
│   ├── staff/              # admin identity, roles, audit trail
│   ├── catalog/            # products, variants, categories, collections, media
│   ├── inventory/          # stock levels and movement ledger
│   ├── checkout/           # quote, PIN checks, guest checkout validation
│   ├── orders/             # orders, items, statuses, cancellations, returns
│   ├── payments/           # COD records, online provider and webhooks
│   ├── shipping/           # serviceability, charges, parcels and tracking
│   ├── promotions/         # discount codes, after core ordering
│   └── content/            # homepage banners and pages
├── tests/
├── manage.py
└── .env.example
```

## Core data model

| Entity | Essential fields and rules |
| --- | --- |
| Product | title, slug, department, category, description, fabric/care, status, SEO fields |
| Variant | product, unique SKU, size, colour, price in INR minor units, compare-at price if used, active flag |
| Product media | product/variant, file URL, alt text, sort order; real inventory photos replace concept images |
| Collection | title, slug, description, image, manual/automatic membership, publication state |
| Inventory balance | variant, location, on-hand, reserved; available = on-hand minus reserved |
| Stock movement | variant, quantity delta, reason, actor, related order, timestamp; append-only audit record |
| Guest contact | name, mobile number; email omitted entirely from required checkout data |
| Address snapshot | recipient, phone, street, city, state, six-digit PIN; copied into each order |
| Order | human-readable number, status, payment/fulfillment status, INR totals, payment method, timestamps |
| Order item | SKU, title, size, colour, unit price, quantity, discount/tax snapshots |
| Payment attempt | order, provider reference, method, status, idempotency key, amount; never card numbers |
| Shipment | order, courier/service, tracking number, packed/shipped/delivered events |
| Return/refund | order items, quantities, reason, approval state, refund amount and provider reference |
| Staff/audit event | staff user, role, action, target, before/after summary, time and IP where appropriate |

Use decimal-safe money calculations or integer paise; do not use floating-point amounts. Make SKU unique, prevent negative available stock, and preserve order-line price snapshots after catalogue edits.

## Guest checkout and order rules

1. **Bag and address:** React sends SKU/quantity and guest name, mobile, and address. Backend rejects missing or invalid values. PIN validation requires exactly six ASCII digits; a syntactically valid PIN is not proof of deliverability.
2. **Quote:** Django recalculates item prices, active discounts, stock availability, tax configuration, shipping charge, and COD eligibility. Return an expiring quote with line-item breakdown.
3. **Payment choice:** COD or a supported online method. For online payments, the provider handles card/UPI collection; Yuvii must not store raw payment credentials.
4. **Place order:** Accept the quote once, with an idempotency key. In a database transaction, recheck stock and reserve/decrement it according to the agreed policy. Duplicate requests must return the same order rather than create two.
5. **Confirm:** COD orders may enter an awaiting-fulfillment state after checks. Online orders become paid only after the payment provider's verified server-side callback/webhook.
6. **Guest receipt and lookup:** Issue an order number and use mobile-based communication. Before exposing order details through a public lookup, design a phone verification/OTP or equally safe access method.
7. **Failure paths:** Handle out-of-stock, price changed, non-serviceable PIN, COD unavailable, payment failure, timeout, and duplicate webhook without creating incorrect orders.

The admin must show **order**, **payment**, and **fulfillment** statuses separately. A useful first state map is draft/placed/cancelled for order; pending/paid/failed/refunded/COD-due for payment; unfulfilled/packed/shipped/delivered/returned for fulfillment. Final transitions should be locked down during implementation.

## Staff roles and safety

| Role | Scope |
| --- | --- |
| Owner | Full store settings, staff permissions, refunds, and all records |
| Catalog manager | Products, collections, media, and stock adjustments |
| Fulfillment staff | View orders and addresses; pack, ship, tracking, delivery updates |
| Support staff | Read orders and guest contact; initiate approved cancellation/return workflows |

Require server-side permission checks on every admin endpoint. Use secure staff sessions or a carefully designed token flow, MFA for the owner, CSRF protection where cookies are used, rate limits, audit logging, and least-privilege access. Mask guest mobile numbers in broad lists where full digits are unnecessary. Never expose admin functions through the public storefront API.

## API contract to build first

**Storefront**

- `GET /api/v1/products/`, `GET /api/v1/products/{slug}/`, `GET /api/v1/collections/`
- `POST /api/v1/checkout/quote/` — authoritative total and stock/serviceability result
- `POST /api/v1/orders/` — idempotent guest order creation
- `POST /api/v1/payments/{order}/start/` — online provider session when integrated
- `POST /api/v1/payments/webhook/` — signed provider callback
- `POST /api/v1/order-lookup/request/` and `POST /api/v1/order-lookup/verify/` — only after safe phone verification is selected

**Protected admin**

- `/api/v1/admin/overview/`
- `/api/v1/admin/products/`, `/variants/`, `/collections/`, `/media/`
- `/api/v1/admin/inventory/`, `/inventory/adjustments/`
- `/api/v1/admin/orders/`, `/orders/{id}/actions/`, `/shipments/`, `/returns/`
- `/api/v1/admin/discounts/`, `/content/`, `/settings/`, `/staff/`

Exact names can evolve, but the contract must document request/response examples, pagination, errors, permissions, and idempotency before the React admin connects.

## Build phases and acceptance gates

| Phase | Work | Demonstrable completion gate |
| --- | --- | --- |
| **0. Confirm operating rules** | Finalize shipping/COD coverage, tax treatment, cancellation/return policy, payment and SMS providers, stock location(s), and product import fields. | Decision register signed off; unknown rules are not presented as promises. |
| **1. Foundation** | Create Django project in `backend/`, PostgreSQL connection, environment settings, migrations, API skeleton, staff login and roles, CI checks. | Local API starts, database migrations run, protected endpoint denies non-staff. |
| **2. Catalogue and inventory** | Products, variants, images, collections, SKU stock ledger, bulk CSV import for ~100 products, low-stock rules. | Staff imports sample CSV, correct size/colour stock appears, invalid rows report errors without partial corruption. |
| **3. Admin core** | Custom React admin shell, overview, product/variant editor, inventory page, role-aware navigation, Django admin fallback. | Staff can publish a product and adjust a SKU with a reason; storefront reflects it. |
| **4. Guest checkout and COD** | Quote API, six-digit PIN validation, serviceability rules, stock-safe order creation, COD eligibility, order-number generation. | Guest places a COD test order without email/account; totals and stock are correct under repeat/concurrent submissions. |
| **5. Orders and fulfillment** | Admin order queue, details, status actions, packing, tracking, cancellations, returns, stock release/restock. | Staff can move a test order from placed to dispatched and handle a cancellation with an audit trail. |
| **6. Online payment** | Choose provider, integrate provider-hosted payment flow, signed webhooks, reconciliation, refunds and failure recovery. | Test-mode UPI/card payment marks order paid once; failed/duplicate callbacks do not corrupt stock or order state. |
| **7. Merchandising and reports** | Discounts, homepage content, collection ordering, basic sales and inventory reports. | Staff updates a hero slide and a promotion with preview; customer totals remain server-validated. |
| **8. Launch-readiness testing** | Import actual catalogue/media, accessibility and mobile checks, security review, backup/restore drill, load/concurrency tests, operational runbooks. | End-to-end test matrix passes with real Yuvii data and documented manual operating procedures. |

Build the **admin core early**, alongside the catalogue, so Yuvii can enter the real 100-product inventory before checkout work depends on it. A Shopify-like admin should not be postponed until after the store is otherwise complete.

## Admin screen details for the first usable release

### Overview

Show new orders, pending packing, failed payments, low-stock variants, and a recent activity feed. Revenue figures must state the time period and whether they include COD-due orders. No fabricated analytics.

### Product editor

Use a guided form with title, description, department/category, media gallery, variant table for size/colour/SKU/price/stock, collection membership, and draft/active status. Validate duplicate SKUs and missing variant prices. Offer save draft and publish actions. Bulk import should preview changes before applying them.

### Inventory

Show available/on-hand/reserved quantities per SKU with search and low-stock filters. Adjustment requires a reason (received stock, correction, damage, return, etc.). Order-related stock movements are generated by order workflows, not edited manually.

### Order detail

Show buyer name/mobile, address snapshot, item and charge breakdown, payment status, fulfillment timeline, staff notes, and allowed actions. Make cancellation/refund actions explicit and permission-gated. Keep a record of who made every change.

### Settings

Keep operational rules editable: delivery zones/PIN table or courier integration, shipping charge calculation, COD availability, tax settings confirmed by the business/accountant, order notifications, and store policies. Secrets belong in environment configuration, not ordinary admin forms.

## Test matrix

- Product has multiple sizes/colours; each SKU stock changes independently.
- Two shoppers request the last unit simultaneously; only one succeeds.
- Repeated order request or repeated payment webhook creates no duplicate order/charge.
- Invalid PINs (letters, five digits, seven digits) fail; a valid-format but non-serviceable PIN receives the correct message.
- No checkout field or API validation requires an email or customer account.
- COD available/unavailable by rules; online payment pending/failed/successful states remain distinct.
- Price, discount, shipping, and tax totals are recalculated server-side.
- Admin role cannot access actions outside its permission set.
- Cancelled/returned orders release or restock inventory only under the agreed rules.
- Product imports report row-level errors and can be corrected safely.

## Decisions Yuvii still needs to provide

1. Product spreadsheet with real names, SKUs, sizes, colours, prices, stock, descriptions, and images.
2. Stock location(s), reorder thresholds, and who may make stock adjustments.
3. Shipping partner or initial manual serviceability list, shipping charges, and COD eligibility by PIN/value.
4. Payment provider for UPI/card/net banking and refund handling.
5. SMS provider and wording for order confirmations and secure guest order lookup.
6. Cancellation, return/exchange, refund, and tax/invoice policies confirmed by the business.
7. Which staff members need owner, catalogue, fulfillment, or support access.

These decisions do not block the catalogue, inventory, staff auth, or admin shell. They **do** block declaring live checkout and payments ready.

## Reference basis

- [Shopify product administration](https://help.shopify.com/en/manual/products): products, variants, media, collections, inventory, and bulk management.
- [Shopify order management](https://help.shopify.com/en/manual/fulfillment/managing-orders): order search/filter, fulfillment, refunds, and returns.
- [Shopify customer records](https://help.shopify.com/en/manual/customers): an order can create a customer record without requiring a shopper account.
- [Shopify discounts](https://help.shopify.com/en/manual/discounts): codes and automatic discounts as a later merchandising phase.

These are feature references. Yuvii's admin will be original and sized to a single-brand clothing operation.
