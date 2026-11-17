"""What search engines and link previews see.

The storefront is a single-page app, so every address returns the same
index.html and the page fills itself in with JavaScript. Google renders that
eventually, but WhatsApp, Facebook and X previews never run JavaScript, and a
shell that says "Default title" on every product is a weak first impression for
a crawler too. So the shell is rewritten per address here: its title,
description, canonical link, Open Graph and Twitter tags, robots directive and
schema.org data all describe the page actually asked for.

A product, category, post or page that does not exist answers 404 rather than
200, so a crawler does not index a "not found" screen as a real page.

The domain used to be a Shopify store, and Google still holds its addresses
(/products/..., /collections/..., /pages/about-us). Those answer with a
permanent redirect to the page that replaced them, so the ranking they built
moves across instead of being thrown away as a 404.
"""
import json
import re
from functools import lru_cache
from html import escape, unescape

from django.conf import settings
from django.http import HttpResponse, HttpResponsePermanentRedirect
from django.utils.html import strip_tags
from django.views.decorators.cache import cache_page

from .management.commands.import_3devolution import MENU, slugify
from .models import BlogPost, Category, Product, ServicePage, StoreLocation, StoreSettings

DEFAULT_DESCRIPTION = (
    "3D printers, resin printers, filament, resin and maker supplies, stocked and "
    "shipped across India by 3D Evolution."
)
DEFAULT_IMAGE = "/3d-evolution-logo.png"
# How people type the name into a search box. Google reads these as the same
# site as the store name, which is what puts the homepage first for them.
ALTERNATE_NAMES = ["3devolution", "3devolution.in", "3D Evolution India"]

# Pages that belong to one shopper or to staff. They render, but are never indexed.
PRIVATE_PREFIXES = ("/checkout", "/account", "/bag", "/signin", "/staff")
# Sitemap and robots both list these, so they are written once.
#
# The public API is deliberately left crawlable. Google renders the storefront
# by running its JavaScript, and that renderer obeys robots.txt for every fetch:
# with all of /api/ disallowed it got "We couldn't load the shop" on every page
# and filed the homepage as a soft 404. Only the API a shopper's or staff
# member's own data passes through is closed. API responses carry
# X-Robots-Tag: noindex (store.middleware), so the JSON is read, never listed.
PRIVATE_PATHS = (
    "/staff", "/checkout", "/account", "/bag", "/signin", "/admin/",
    "/api/v1/staff/", "/api/v1/account/", "/api/v1/orders/", "/api/v1/checkout/",
    "/api/v1/payments/", "/api/v1/returns/", "/api/v1/notifications/", "/api/v1/contact/",
)

POLICIES = {
    "privacy-policy": ("Privacy policy", "What 3D Evolution collects when you order, and what we do with it."),
    "terms": ("Terms of service", "The terms you agree to when you buy from 3D Evolution."),
    "shipping": ("Shipping and delivery", "What delivery costs, how long it takes, and what happens if a parcel goes wrong."),
    "returns": ("Returns and refunds", "When an order can be returned, and how a refund is made."),
}


# Shopify's own addresses, mapped onto this store's. Anything not listed here or
# handled in legacy_redirect still 404s, so a mistyped address is not passed off
# as the homepage.
LEGACY_PATHS = {
    "/home": "/", "/index": "/",
    "/collections": "/shop", "/collections/all": "/shop", "/collections/frontpage": "/shop",
    "/products": "/shop", "/search": "/shop", "/cart": "/bag",
    "/pages/about": "/about", "/pages/about-us": "/about",
    "/pages/contact": "/contact", "/pages/contact-us": "/contact",
    "/policies/terms-of-service": "/policies/terms",
    "/policies/shipping-policy": "/policies/shipping",
    "/policies/refund-policy": "/policies/returns",
}
# Shopify collection handle -> the category that took it over. A brand or
# material sub-collection lands on its range's page.
LEGACY_COLLECTIONS = {handle: slugify(label) for handle, label, _ in MENU}
LEGACY_COLLECTIONS.update({sub: slugify(label) for _, label, subs in MENU for sub in subs})


def legacy_redirect(path):
    """Where an address from the old Shopify store now lives, or None."""
    if path in LEGACY_PATHS:
        return LEGACY_PATHS[path]
    parts = path.strip("/").split("/")
    # /products/<handle> and /collections/<range>/products/<handle>: product
    # slugs are the Shopify handles, so the same product is found by name.
    if len(parts) in (2, 4) and parts[-2] == "products" and (len(parts) == 2 or parts[0] == "collections"):
        handle = parts[-1]
        live = Product.objects.filter(slug=handle, status=Product.Status.ACTIVE).exists()
        return f"/product/{handle}" if live else "/shop"
    if parts[0] == "collections" and len(parts) >= 2:
        slug = LEGACY_COLLECTIONS.get(parts[1], parts[1])
        return f"/category/{slug}" if Category.objects.filter(slug=slug, is_active=True).exists() else "/shop"
    if parts[0] == "blogs" and len(parts) >= 2:
        if len(parts) == 3 and BlogPost.objects.filter(slug=parts[2], status=BlogPost.Status.PUBLISHED).exists():
            return f"/blog/{parts[2]}"
        return "/blog"
    if parts[0] == "pages" and len(parts) == 2:
        page = ServicePage.objects.filter(slug=parts[1], status=ServicePage.Status.PUBLISHED).first()
        return page.path if page else None
    return None


def site_url(request):
    """The public origin, without a trailing slash.

    SITE_URL is preferred: behind a proxy the request's own host can be an
    internal name, and a canonical link must name the one address to index.
    """
    return settings.SITE_URL or request.build_absolute_uri("/").rstrip("/")


def _absolute(base, url):
    if not url:
        return base + DEFAULT_IMAGE
    return base + url if url.startswith("/") else url


def _summary(text, limit=160):
    """Plain text for a meta description: tags removed, whitespace collapsed, cut on a word."""
    text = re.sub(r"\s+", " ", unescape(strip_tags(text or ""))).strip()
    if len(text) <= limit:
        return text
    return text[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"


def _breadcrumbs(base, trail):
    return {
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": index, "name": name, "item": base + path}
            for index, (name, path) in enumerate(trail, start=1)
        ],
    }


def _organization(base, store):
    data = {
        "@context": "https://schema.org", "@type": "Organization",
        "name": store.store_name, "alternateName": ALTERNATE_NAMES,
        "url": base + "/", "logo": base + DEFAULT_IMAGE,
    }
    if store.contact_email:
        data["email"] = store.contact_email
    if store.contact_phone:
        data["telephone"] = store.contact_phone
    if store.store_address:
        data["address"] = re.sub(r"\s+", " ", store.store_address).strip()
    return data


def _location_meta(base, store):
    branches = StoreLocation.objects.filter(is_active=True, show_on_storefront=True).order_by("id")
    schema = []
    for branch in branches:
        data = {
            "@context": "https://schema.org", "@type": "Store", "name": f"{store.store_name} — {branch.name}",
            "url": base + "/location", "image": base + DEFAULT_IMAGE,
            "parentOrganization": {"@type": "Organization", "name": store.store_name, "url": base + "/"},
            "address": {
                "@type": "PostalAddress", "streetAddress": re.sub(r"\s+", " ", branch.address).strip(),
                "addressLocality": branch.city, "addressRegion": branch.state,
                "postalCode": branch.pincode, "addressCountry": "IN",
            },
        }
        if branch.contact_phone or store.contact_phone:
            data["telephone"] = branch.contact_phone or store.contact_phone
        if branch.contact_email:
            data["email"] = branch.contact_email
        if branch.map_url:
            data["hasMap"] = branch.map_url
        schema.append(data)
    cities = ", ".join(dict.fromkeys(b.city for b in branches if b.city))
    return {
        "title": "Store locations",
        "description": f"Visit {store.store_name}" + (f" in {cities}" if cities else "")
        + ": addresses, phone numbers and directions to our 3D printing stores.",
        "schema": schema,
    }


def _product_meta(base, slug, store):
    product = (Product.objects.filter(slug=slug, status=Product.Status.ACTIVE)
               .select_related("category_ref").prefetch_related("variants").first())
    variants = [v for v in product.variants.all() if v.is_active] if product else []
    if not variants:
        return None
    price = min(v.price_paise for v in variants)
    if any(v.available > 0 for v in variants):
        availability = "InStock"
    else:
        availability = "PreOrder" if product.is_preorder else "OutOfStock"
    image = _absolute(base, product.image.url if product.image else product.image_url)
    images = [image] + [_absolute(base, url) for url in (product.gallery_urls or []) if isinstance(url, str)]
    # Most of the catalogue has no SEO description and many products no
    # description at all, so the fallback says what a searcher wants to know.
    maker = " ".join(part for part in (product.brand, product.category) if part and part.lower() not in product.name.lower())
    description = product.seo_description or _summary(product.description) or _summary(
        f"Buy {product.name} online in India for ₹{price / 100:,.0f}"
        + (f" — {maker}" if maker else "")
        + f". {'In stock and shipped' if availability == 'InStock' else 'Delivered'} across India by {store.store_name}.")
    path = f"/product/{product.slug}"
    data = {
        "@context": "https://schema.org", "@type": "Product",
        "name": product.name, "image": images[:10], "description": _summary(product.description, 5000) or description,
        "sku": variants[0].sku, "url": base + path,
        "offers": {
            "@type": "Offer", "url": base + path, "priceCurrency": "INR",
            "price": f"{price / 100:.2f}", "availability": f"https://schema.org/{availability}",
            "itemCondition": "https://schema.org/NewCondition",
            "seller": {"@type": "Organization", "name": store.store_name},
        },
    }
    if product.brand:
        data["brand"] = {"@type": "Brand", "name": product.brand}
    trail = [("Home", "/")]
    if product.category_ref and product.category_ref.is_active:
        trail.append((product.category_ref.name, f"/category/{product.category_ref.slug}"))
    trail.append((product.name, path))
    return {
        "title": product.seo_title or product.name, "description": description, "image": image,
        "type": "product", "price": price, "schema": [data, _breadcrumbs(base, trail)],
    }


def _category_meta(base, slug, store):
    category = Category.objects.filter(slug=slug, is_active=True).first()
    if not category:
        return None
    path = f"/category/{category.slug}"
    return {
        "title": category.seo_title or category.headline or category.name,
        "description": category.seo_description or _summary(category.description)
        or f"Shop {category.name} online in India at {store.store_name}. Genuine products, shipped across India.",
        "image": _absolute(base, category.image_url) if category.image_url else None,
        "schema": [_breadcrumbs(base, [("Home", "/"), (category.name, path)])],
    }


def _blog_meta(base, slug, store):
    post = BlogPost.objects.filter(slug=slug, status=BlogPost.Status.PUBLISHED).first()
    if not post:
        return None
    image = _absolute(base, post.image_url) if post.image_url else None
    data = {
        "@context": "https://schema.org", "@type": "BlogPosting", "headline": post.title[:110],
        "url": f"{base}/blog/{post.slug}", "dateModified": post.updated_at.isoformat(),
        "author": {"@type": "Organization", "name": store.store_name},
        "publisher": {"@type": "Organization", "name": store.store_name, "logo": {"@type": "ImageObject", "url": base + DEFAULT_IMAGE}},
    }
    if post.published_at:
        data["datePublished"] = post.published_at.isoformat()
    if image:
        data["image"] = [image]
    return {
        "title": post.seo_title or post.title, "description": post.seo_description or _summary(post.excerpt),
        "image": image, "type": "article", "schema": [data],
    }


def _service_meta(base, menu, slug):
    pages = ServicePage.objects.filter(menu=menu, status=ServicePage.Status.PUBLISHED)
    page = pages.order_by("sort_order", "id").first() if slug is None else pages.filter(slug=slug).first()
    if not page:
        return None
    return {
        "title": page.seo_title or page.title, "description": page.seo_description or _summary(page.intro),
        "image": _absolute(base, page.hero_image_url) if page.hero_image_url else None,
    }


def page_meta(request, path):
    """The tags for one address, or None when nothing lives there."""
    base = site_url(request)
    store = StoreSettings.current()
    if path.startswith(PRIVATE_PREFIXES):
        return {"title": store.store_name, "full_title": True, "robots": "noindex,nofollow"}
    if path == "/":
        return {
            "title": f"{store.store_name} | 3D printers, filament and resin in India",
            "full_title": True,
            "description": f"{store.store_name} (3devolution.in) — buy 3D printers, resin printers, filament, "
                           "resin, 3D scanners, laser engravers and spare parts online, shipped across India.",
            "schema": [
                _organization(base, store),
                {"@context": "https://schema.org", "@type": "WebSite", "name": store.store_name,
                 "alternateName": ALTERNATE_NAMES, "url": base + "/",
                 "potentialAction": {"@type": "SearchAction", "target": base + "/shop?q={search_term_string}",
                                     "query-input": "required name=search_term_string"}},
            ],
        }
    fixed = {
        "/shop": ("All products", "Browse every 3D printer, resin printer, filament, resin and accessory we stock, with prices and delivery across India."),
        "/blog": ("Blog", f"Guides, reviews and tips on 3D printing from {store.store_name}."),
        "/contact": ("Contact us", f"Get in touch with {store.store_name} about an order, a product or a quote."),
    }
    if path in fixed:
        title, description = fixed[path]
        return {"title": title, "description": description}
    if path == "/about":
        return _service_meta(base, ServicePage.Menu.ABOUT, None)
    if path == "/location":
        return _location_meta(base, store)
    parts = path.strip("/").split("/")
    if len(parts) != 2 or not parts[1]:
        return None
    section, slug = parts
    if section == "product":
        return _product_meta(base, slug, store)
    if section == "category":
        return _category_meta(base, slug, store)
    if section == "blog":
        return _blog_meta(base, slug, store)
    if section in (ServicePage.Menu.SERVICES, ServicePage.Menu.SUPPORT):
        return _service_meta(base, section, slug)
    if section == "policies" and slug in POLICIES:
        title, description = POLICIES[slug]
        return {"title": title, "description": description}
    return None


@lru_cache(maxsize=4)
def _shell(path, mtime):
    html = path.read_text(encoding="utf-8")
    # The build's own defaults are removed rather than left beside the
    # page's: two titles or two descriptions and a crawler picks one at random.
    html = re.sub(r"\s*<title>.*?</title>", "", html, flags=re.S)
    return re.sub(r'\s*<meta\s+name="(?:description|robots)"[^>]*>', "", html)


def _json_ld(data):
    # A "<" inside a string could end the script element early; \u003c is
    # the same character to a JSON parser and nothing at all to an HTML one.
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def render_head(request, path, meta):
    base = site_url(request)
    store = StoreSettings.current()
    status = 200
    if meta is None:
        status = 404
        meta = {"title": "Page not found", "robots": "noindex,follow"}
    elif settings.SEO_NOINDEX:
        # A staging copy must not compete with the real store in search.
        meta = {**meta, "robots": "noindex,nofollow"}
    title = meta["title"]
    # An admin-written SEO title often names the store already.
    if not meta.get("full_title") and store.store_name.lower() not in title.lower():
        title = f"{title} | {store.store_name}"
    description = meta.get("description") or DEFAULT_DESCRIPTION
    url = base + path
    image = meta.get("image") or base + DEFAULT_IMAGE
    tags = [
        f"<title>{escape(title)}</title>",
        # Search Console's HTML-tag proof of ownership. Harmless on every page,
        # and it means verification does not depend on which page Google checks.
        *([f'<meta name="google-site-verification" content="{escape(settings.GOOGLE_SITE_VERIFICATION)}">']
          if settings.GOOGLE_SITE_VERIFICATION else []),
        f'<meta name="description" content="{escape(description)}">',
        f'<meta name="robots" content="{meta.get("robots", "index,follow,max-image-preview:large")}">',
    ]
    if status == 200 and "robots" not in meta:
        tags += [
            f'<link rel="canonical" href="{escape(url)}">',
            f'<meta property="og:site_name" content="{escape(store.store_name)}">',
            f'<meta property="og:type" content="{meta.get("type", "website")}">',
            f'<meta property="og:title" content="{escape(title)}">',
            f'<meta property="og:description" content="{escape(description)}">',
            f'<meta property="og:url" content="{escape(url)}">',
            f'<meta property="og:image" content="{escape(image)}">',
            '<meta property="og:locale" content="en_IN">',
            '<meta name="twitter:card" content="summary_large_image">',
            f'<meta name="twitter:title" content="{escape(title)}">',
            f'<meta name="twitter:description" content="{escape(description)}">',
            f'<meta name="twitter:image" content="{escape(image)}">',
        ]
        if meta.get("price") is not None:
            tags += [
                f'<meta property="product:price:amount" content="{meta["price"] / 100:.2f}">',
                '<meta property="product:price:currency" content="INR">',
            ]
        tags += [f'<script type="application/ld+json">{_json_ld(item)}</script>' for item in meta.get("schema", [])]
    return "\n    ".join(tags), status


def frontend_shell(request, *args, **kwargs):
    index = settings.FRONTEND_DIST / "index.html"
    html = _shell(index, index.stat().st_mtime)
    path = "/" + request.path.lstrip("/")
    if path != "/":
        path = path.rstrip("/")
    query = request.META.get("QUERY_STRING", "")
    target = legacy_redirect(path)
    # A trailing slash is the same page under a second address; one is enough.
    if target is None and path != request.path:
        target = path
    if target is not None:
        return HttpResponsePermanentRedirect(target + (f"?{query}" if query else ""))
    head, status = render_head(request, path, page_meta(request, path))
    html = html.replace("</head>", f"    {head}\n  </head>", 1)
    return HttpResponse(html, status=status, content_type="text/html; charset=utf-8")


def robots_txt(request):
    if settings.SEO_NOINDEX:
        return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain; charset=utf-8")
    lines = ["User-agent: *", "Allow: /"]
    lines += [f"Disallow: {path}" for path in PRIVATE_PATHS]
    lines += ["", f"Sitemap: {site_url(request)}/sitemap.xml", ""]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


@cache_page(60 * 60)
def sitemap_xml(request):
    base = site_url(request)
    entries = [("/", None), ("/shop", None), ("/blog", None), ("/contact", None)]
    if StoreLocation.objects.filter(is_active=True, show_on_storefront=True).exists():
        entries.append(("/location", None))
    entries += [(f"/policies/{slug}", None) for slug in POLICIES]
    entries += [(f"/product/{slug}", updated) for slug, updated in
                Product.objects.filter(status=Product.Status.ACTIVE, variants__is_active=True)
                .distinct().order_by("slug").values_list("slug", "updated_at")]
    # A child carrying a brand filter is a link into /shop, not a page of its own.
    entries += [(f"/category/{slug}", None) for slug in
                Category.objects.filter(is_active=True, brand_filter="").order_by("sort_order", "slug").values_list("slug", flat=True)]
    entries += [(f"/blog/{slug}", updated) for slug, updated in
                BlogPost.objects.filter(status=BlogPost.Status.PUBLISHED).values_list("slug", "updated_at")]
    pages = ServicePage.objects.filter(status=ServicePage.Status.PUBLISHED)
    entries += [(page.path, page.updated_at) for page in pages]
    seen, rows = set(), []
    for path, updated in entries:
        if path in seen:
            continue
        seen.add(path)
        lastmod = f"<lastmod>{updated.date().isoformat()}</lastmod>" if updated else ""
        rows.append(f"<url><loc>{escape(base + path)}</loc>{lastmod}</url>")
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(rows) + "\n</urlset>\n")
    return HttpResponse(body, content_type="application/xml")
