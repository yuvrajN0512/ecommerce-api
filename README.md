# 3D Evolution backend

Django REST Framework API for the 3D Evolution store. Use PostgreSQL in production. Customers sign in through Firebase before placing an order.

## Local setup

From `backend` in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Fill the database settings in `.env`, create the PostgreSQL database, then run:

```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

`YUVII_USE_SQLITE=1` is available for isolated local development and tests. Open the React staff dashboard at `/staff`; Django admin is at `http://127.0.0.1:8000/admin/`. The frontend Vite server proxies `/api` and `/admin` to Django. Configure products, variants, stock, store shipping fee, tax policy, manual payment and checkout in staff settings before accepting orders. New products start as drafts.

## Payments

Set `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` to test credentials in `.env`. Set `RAZORPAY_WEBHOOK_SECRET` separately. The checkout quote enables online payment only when both API keys exist. For online orders the server creates a Razorpay order, reserves inventory, and returns its ID. The React checkout opens Razorpay Checkout and sends the resulting signature to `/api/v1/payments/razorpay/verify/`; the server verifies the signature and fetches the captured payment before recording it as paid. Configure the `payment.captured` and `refund.processed` events to POST to `/api/v1/payments/razorpay/webhook/`. A return refund is requested through Razorpay from the staff returns endpoint.

**Operational rule:** An online order awaiting payment cannot be fulfilled or cancelled through the staff transition endpoint. This keeps its reserved stock from being released while a late payment might still capture. Review unresolved payments in Razorpay before manually resolving them. The `payment_expires_at` timestamp identifies attempts to review; it does not automatically void a Razorpay order. Never put Razorpay secrets in Vite variables or browser code. Use separate test and live credentials.

## Shipping

Staff dispatch an order through `POST /api/v1/staff/orders/{id}/ship_manually/`, recording the courier and tracking number supplied by the courier. The delivery PIN remains in the customer's address. No shipping provider API is required.

## Returns

A customer can request a return for a delivered order with its order number and mobile at `/api/v1/returns/request/`, then check `/api/v1/returns/status/`. Staff review requests under `/api/v1/staff/returns/`, approve or reject, mark an item received and issue a Razorpay refund or record the reference of a manual refund. Return eligibility and refund policy should be set by the store owner before launch.

The staff dashboard now includes Returns and Payments pages. Payments fetches the current Razorpay order and attempts. A pending checkout can be closed and its stock restored only after seven days beyond its local review timestamp, when Razorpay still reports a created order with zero attempts and zero paid amount. A later captured payment is requested for refund and flagged in staff notes. Provider calls still need test-account validation before this workflow is used operationally.

## Customer updates

The checkout offers an optional, unchecked WhatsApp opt-in for order and delivery updates. The order stores the choice and its timestamp. Only opted-in orders create WhatsApp notification events for captured online and manual payments, shipment and delivery changes, cancellation, and processed refunds. Events remain `pending` until explicitly submitted. The default sender supports Meta WhatsApp Cloud API. Set `WHATSAPP_GRAPH_VERSION`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, and `WHATSAPP_VERIFY_TOKEN` in `.env`. Configure one approved template name per event using the `WHATSAPP_TEMPLATE_*` variables. Each template's body must have exactly one text variable for the 3D Evolution order number. Use the language code matching the approved templates.

`python manage.py send_whatsapp` reports pending events without sending. `python manage.py send_whatsapp --send` submits up to 20 pending events to Meta. It is deliberately manual until a provider account and approved templates have been tested. A request with an uncertain result moves to `review` and is not automatically retried, preventing accidental duplicate messages. The webhook at `/api/v1/notifications/whatsapp/webhook/` verifies Meta's challenge token and signed status callbacks, then records sent, delivered, read, or failed. Configure that HTTPS URL in the Meta app once hosted. Meta accepting a message is recorded as `submitted`, not delivered.
An inbound `STOP` or `UNSUBSCRIBE` message from the customer's number disables future WhatsApp messages for that number and suppresses pending WhatsApp events.

## Core endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/products/`, `/api/v1/products/{slug}/` | Active catalogue |
| GET | `/api/v1/collections/`, `/api/v1/banners/` | Storefront content |
| POST | `/api/v1/checkout/quote/` | Server-priced bag and shipping |
| POST | `/api/v1/orders/` | Signed-in manual/online order; requires UUID `Idempotency-Key` |
| POST | `/api/v1/payments/razorpay/verify/` | Verify checkout payment |
| POST | `/api/v1/payments/razorpay/webhook/` | Signed provider events |
| POST | `/api/v1/returns/request/` | Guest return request |
| GET | `/api/v1/returns/status/` | Guest return status |
| GET | `/api/v1/staff/dashboard/` | Staff overview |
| GET/POST | `/api/v1/staff/returns/` | Staff return workflow |

Staff routes require a Django staff session and CSRF protection. Product images use local `media/` in development. Staff can manage products, categories, variants, inventory adjustments, collections, coupons, banners, orders and store settings through the `/api/v1/staff/` routes.

## Verify

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py test
```

Before taking live orders, test one Razorpay payment and refund and one manual shipment with the chosen courier. Confirm shipping charges, GST/tax, product photos and return policy. Deploying PostgreSQL, persistent product-media storage, provider webhooks and monitoring is a separate hosting step.

## Shipping rates by state

`StoreSettings` holds two delivery rates. `standard_shipping_fee_paise` applies to the rest of India, and `home_state_shipping_fee_paise` applies when the delivery address state matches `home_state` (default `Tamil Nadu`). The match ignores case, spacing and punctuation, so `tamilnadu` and `TAMIL NADU` both resolve. A null home-state rate means the owner has not set one and the rest-of-India rate applies; an explicit `0` is a deliberate free rate for that state. A quote with a blank or unknown state falls back to the rest-of-India rate so it never under-charges before the customer has entered an address. `free_shipping_threshold_paise` still waives the rate in both zones. Staff edit both rates on the Shipping and delivery page of the React dashboard; `PATCH /api/v1/staff/settings/` carries the fields.

## Sample catalogue for local development


## Sample orders for local development


## Dashboard daily series

`GET /api/v1/staff/dashboard/` returns two daily series covering the selected period. `revenue_chart` carries collected sales per day, counted against `paid_at`. `activity_chart` carries `orders`, `customers` and `products` per day: orders and customers are counted against the day the order was placed so they match the headline figures, customers are distinct mobile numbers, and products counts records created that day. Both arrays always contain one entry per day in the period, with zeros for quiet days, so the client can plot them without filling gaps.

## Bulk order actions

`POST /api/v1/staff/orders/bulk-transition/` takes `{"ids": [...], "status": "..."}` and moves every selected order to that status, walking the stages in between so staff pick an outcome rather than each step. Every hop still runs `change_order_status`, so payment, stock and tracking rules all apply. `POST /api/v1/staff/orders/bulk-capture/` records payment for the selection: an online order is re-checked against Razorpay and marked paid only when the provider reports a capture, while a manual order is skipped because each needs its own reference. `GET /api/v1/staff/orders/invoices/?ids=1,2,3` returns one printable page holding each order summary. All three report `updated`/`captured` and `skipped` with a reason per order instead of failing the whole batch; a provider error on one online order does not stop the rest. At most 100 orders per call.

`on_hold` is an order status. An order can be held from placed, confirmed, processing or packed, and resumes to confirmed, processing or packed. Shipping is only reachable once it is packed again, so a held order cannot be dispatched by mistake.

## Payment methods

The store has two: `online` (Razorpay, which offers the customer UPI, card and net banking at its own screen) and `manual`, the catch-all for money collected outside the store. Migration `0016` collapsed the former `upi`, `card` and `netbanking` orders into `online`; migration `0065` folded `cod` into `manual` and retired the `cod_due` payment status with it.

Manual payment is offered at checkout as "pay later" when the owner enables it, and is also recorded by staff against any unpaid order. Nothing is fulfilled until it is recorded: cash on delivery was the one method that shipped unpaid, and folding it in retired that exception. `POST /api/v1/staff/orders/{id}/record-manual-payment/` takes a `reference` and marks the order paid, storing it in `manual_payment_reference`. It requires a reference, refuses an order that is already paid or closed, and refuses one whose Razorpay attempt is still pending, so the same money is never counted twice. Bulk capture deliberately skips manual orders, because each needs its own reference.

A manual order behaves like an online one for fulfilment: nothing ships until the payment is recorded, enforced by the existing rule that blocks fulfilment while payment is pending. An unpaid manual order can still be cancelled without gateway reconciliation, since no provider holds the money.

## Staff permissions

`store/permissions.py` holds the catalogue: 20 permissions in 7 groups (Orders, Products, Customers, Discounts, Content, Shipping and delivery, Settings), plus the roles Owner, Manager, Fulfilment staff, Read only and Custom. It is the single source of truth — `GET /api/v1/staff/permissions/` serves it to the admin, so the settings screen cannot drift from what the server enforces.

Enforcement is server-side. Viewsets declare `permission_map` per action with `StaffPermission`; the function-based staff views use `@require_permission`. A view that declares neither is refused rather than left open, so a new endpoint cannot be forgotten into being public. The delivery rates are granted apart from the rest of the store settings: `staff_settings` accepts a PATCH touching only `SHIPPING_SETTING_FIELDS` with `shipping.rates`, and anything wider needs `settings.manage`.

A `StaffProfile` stores each account's role and its effective permission list. The list is stored rather than derived from the role, so ticking a box for one person never changes anyone else who shares their role. A superuser is the store owner and always holds every permission; they cannot be demoted and nobody can edit their own access. A staff account created before this feature and having no profile falls back to the Manager set rather than silently losing access — narrow it from Settings.

`GET /api/v1/staff/members/` lists staff, `PATCH /api/v1/staff/members/{id}/` sets a role and permissions, both requiring `staff.manage`. The session endpoint returns the signed-in account's permissions so the admin can hide what it cannot use.

## Image uploads

Staff choose pictures from their computer; the admin has no image URL fields. `POST /api/v1/staff/uploads/` takes a multipart `image` and a `folder` from `UPLOAD_FOLDERS` (products, collections, banners, categories) and returns the stored URL, which the form then saves on its record. Uploading is independent of the record, so a picture can be chosen before a new product or category has been created.

Every upload is validated the same way, through `save_uploaded_image`: 5 MB maximum, and the file is opened and verified with Pillow so a renamed non-image is refused rather than stored. The folder is checked against the whitelist, so an upload cannot be written outside the media directories. The permission needed is any one of products.edit, collections.manage, categories.manage or content.manage, so an account that cannot edit anything with a picture cannot upload one. The product gallery action shares the same helper.

## The 3D Evolution catalogue

`python manage.py import_3devolution` loads the live catalogue from the store's public Shopify feed at `3devolution.in/products.json`, or from a saved copy with `--file`. It imports titles, descriptions, prices, compare-at prices, SKUs, tags and image URLs, and records stock for variants the feed reports as available. `--clear` removes the imported catalogue, refusing if any stock movement belongs to a real order.

The feed leaves `product_type` empty on every product, so categories are derived from the title and tags by `CATEGORY_RULES` — longest match first, so "Resin Printer" is not swallowed by "Resin" — and the brand is matched against a known list. A handful of feed rows carry nonsense prices and are skipped rather than imported. Images are referenced at their Shopify CDN URLs; they are not copied into this project's media directory.

Migration `0018` reshaped the catalogue away from clothing: `Product.department` (Men/Women/Kids) is gone in favour of `category` plus `brand`, and `Variant.size`/`color` became the free-form `option_one`/`option_two`, which hold things like "Combo (with AMS)". `OrderItem` stores the same pair, and both models expose an `option_label` that joins them for display. A checkout line now sends `option` rather than `size`.
