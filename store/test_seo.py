import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from .models import BlogPost, Category, Product, ServicePage, StoreLocation, Variant
from .seo import frontend_shell

SHELL = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="description" content="Default description" />
    <title>Default title</title>
  </head>
  <body><div id="root"></div></body>
</html>"""


@override_settings(SITE_URL="https://3devolution.in")
class SeoTests(TestCase):
    def setUp(self):
        # sitemap.xml is cached for an hour; one test's must not answer another's.
        cache.clear()
        self.category = Category.objects.create(name="3D Printer", slug="3d-printer", is_active=True)
        self.product = Product.objects.create(
            slug="bambu-a1", name="Bambu Lab A1", category="3D Printer", category_ref=self.category,
            brand="Bambu Lab", description="<p>Fast, quiet & reliable.</p>", status="active",
            image_url="https://cdn.example.com/a1.jpg")
        Variant.objects.create(product=self.product, sku="A1", price_paise=2899900, stock_on_hand=4)
        self.draft = Product.objects.create(slug="secret-draft", name="Draft", category="3D Printer", status="draft")
        Variant.objects.create(product=self.draft, sku="D1", price_paise=100, stock_on_hand=1)
        self.dist = TemporaryDirectory()
        (Path(self.dist.name) / "index.html").write_text(SHELL)
        self.factory = RequestFactory()

    def tearDown(self):
        self.dist.cleanup()

    def render(self, path):
        with override_settings(FRONTEND_DIST=Path(self.dist.name)):
            response = frontend_shell(self.factory.get(path))
        return response, response.content.decode()

    def json_ld(self, html):
        return [json.loads(block) for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]

    def test_robots_allows_the_store_and_points_at_the_sitemap(self):
        body = self.client.get("/robots.txt").content.decode()
        self.assertIn("Disallow: /staff", body)
        self.assertIn("Disallow: /checkout", body)
        self.assertIn("Sitemap: https://3devolution.in/sitemap.xml", body)
        # Google renders the shop by fetching the public API; blocking all of
        # it made every page render as "couldn't load the shop".
        self.assertNotIn("Disallow: /api/\n", body)
        self.assertIn("Disallow: /api/v1/staff/", body)
        self.assertIn("Disallow: /api/v1/account/", body)

    def test_api_responses_are_crawlable_but_not_indexed(self):
        response = self.client.get("/api/v1/categories/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_sitemap_lists_live_pages_only(self):
        BlogPost.objects.create(title="Choosing filament", slug="choosing-filament", status="published")
        BlogPost.objects.create(title="Unfinished", slug="unfinished", status="draft")
        ServicePage.objects.create(menu="services", slug="printing", title="Printing service", status="published")
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response["Content-Type"], "application/xml")
        body = response.content.decode()
        for url in ("https://3devolution.in/", "https://3devolution.in/shop", "https://3devolution.in/product/bambu-a1",
                    "https://3devolution.in/category/3d-printer", "https://3devolution.in/blog/choosing-filament",
                    "https://3devolution.in/services/printing"):
            self.assertIn(f"<loc>{url}</loc>", body)
        self.assertNotIn("secret-draft", body)
        self.assertNotIn("unfinished", body)

    def test_product_page_carries_its_own_tags_and_structured_data(self):
        response, html = self.render("/product/bambu-a1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(html.count("<title>"), 1)
        self.assertIn("<title>Bambu Lab A1 | 3D Evolution</title>", html)
        self.assertIn('<meta name="description" content="Fast, quiet &amp; reliable.">', html)
        self.assertIn('<link rel="canonical" href="https://3devolution.in/product/bambu-a1">', html)
        self.assertIn('<meta property="og:image" content="https://cdn.example.com/a1.jpg">', html)
        self.assertNotIn("Default description", html)
        self.assertNotIn("noindex", html)
        product = next(item for item in self.json_ld(html) if item["@type"] == "Product")
        self.assertEqual(product["offers"]["price"], "28999.00")
        self.assertEqual(product["offers"]["priceCurrency"], "INR")
        self.assertEqual(product["offers"]["availability"], "https://schema.org/InStock")
        self.assertEqual(product["brand"]["name"], "Bambu Lab")

    def test_missing_or_draft_product_is_a_real_404(self):
        for path in ("/product/secret-draft", "/product/nothing-here", "/no-such-page"):
            response, html = self.render(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertIn('content="noindex', html)

    def test_private_pages_are_not_indexed(self):
        for path in ("/checkout", "/checkout/payment", "/account", "/bag", "/signin", "/staff", "/staff/orders"):
            response, html = self.render(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn('<meta name="robots" content="noindex,nofollow">', html)

    def test_home_describes_the_store(self):
        response, html = self.render("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("noindex", html)
        types = {item["@type"] for item in self.json_ld(html)}
        self.assertEqual(types, {"Organization", "WebSite"})

    def test_a_test_environment_is_kept_out_of_search(self):
        with override_settings(SEO_NOINDEX=True):
            robots = self.client.get("/robots.txt").content.decode()
            response, html = self.render("/product/bambu-a1")
        self.assertIn("Disallow: /\n", robots)
        self.assertNotIn("Sitemap:", robots)
        self.assertEqual(response.status_code, 200)
        self.assertIn('<meta name="robots" content="noindex,nofollow">', html)
        self.assertNotIn('rel="canonical"', html)

    def test_text_cannot_break_out_of_the_tags(self):
        self.product.name = '</title><script>alert(1)</script>'
        self.product.save()
        _, html = self.render("/product/bambu-a1")
        self.assertNotIn("<script>alert(1)", html)
        self.assertNotIn("</title><script>", html)

    def test_old_shopify_addresses_move_permanently_to_their_new_pages(self):
        BlogPost.objects.create(title="Choosing filament", slug="choosing-filament", status="published")
        ServicePage.objects.create(menu="about", slug="about", title="About us", status="published")
        Category.objects.create(name="Filament", slug="filament", is_active=True)
        for old, new in (
            ("/products/bambu-a1", "/product/bambu-a1"),
            ("/collections/3d-printer/products/bambu-a1", "/product/bambu-a1"),
            ("/products/secret-draft", "/shop"),
            ("/collections/3d-printer", "/category/3d-printer"),
            ("/collections/bambulab", "/category/3d-printer"),
            ("/collections/tinkerx-petg", "/category/filament"),
            ("/collections/gone-forever", "/shop"),
            ("/collections/all", "/shop"),
            ("/pages/about-us", "/about"),
            ("/pages/contact", "/contact"),
            ("/blogs/news/choosing-filament", "/blog/choosing-filament"),
            ("/blogs/news", "/blog"),
            ("/policies/refund-policy", "/policies/returns"),
            ("/home", "/"),
            ("/shop/", "/shop"),
        ):
            response, _ = self.render(old)
            self.assertEqual(response.status_code, 301, old)
            self.assertEqual(response["Location"], new, old)
        response, _ = self.render("/search?q=pla")
        self.assertEqual(response["Location"], "/shop?q=pla")
        response, _ = self.render("/pages/never-existed")
        self.assertEqual(response.status_code, 404)

    def test_location_page_is_indexed_with_each_visible_branch(self):
        StoreLocation.objects.create(name="Tirunelveli", address="5, Kamaraj Colony", city="Tirunelveli",
                                     state="Tamil Nadu", pincode="627002", show_on_storefront=True)
        StoreLocation.objects.create(name="Warehouse", city="Chennai", show_on_storefront=False)
        response, html = self.render("/location")
        self.assertEqual(response.status_code, 200)
        stores = [item for item in self.json_ld(html) if item["@type"] == "Store"]
        self.assertEqual(len(stores), 1)
        self.assertEqual(stores[0]["address"]["postalCode"], "627002")
        self.assertIn("<loc>https://3devolution.in/location</loc>", self.client.get("/sitemap.xml").content.decode())

    def test_home_names_the_ways_people_search_for_the_store(self):
        _, html = self.render("/")
        site = next(item for item in self.json_ld(html) if item["@type"] == "WebSite")
        self.assertIn("3devolution", site["alternateName"])
        self.assertIn("3devolution.in", html.split('name="description"')[1].split(">")[0])

    def test_search_console_verification_tag_is_written_when_configured(self):
        _, html = self.render("/")
        self.assertNotIn("google-site-verification", html)
        with override_settings(GOOGLE_SITE_VERIFICATION="abc123"):
            _, html = self.render("/")
        self.assertIn('<meta name="google-site-verification" content="abc123">', html)

    @override_settings(SEO_REDIRECT_HOSTS={"www.3devolution.in"}, ALLOWED_HOSTS=["3devolution.in", "www.3devolution.in"])
    def test_www_moves_permanently_to_the_main_address(self):
        response = self.client.get("/shop?q=pla", HTTP_HOST="www.3devolution.in", secure=True)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "https://3devolution.in/shop?q=pla")
        self.assertEqual(self.client.get("/robots.txt", HTTP_HOST="3devolution.in", secure=True).status_code, 200)
