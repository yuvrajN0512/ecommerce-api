from django.test import TestCase
from rest_framework.test import APIClient
from store.models import HomeBanner, StoreLocation, ServicePage
from store.serializers import AdminBannerSerializer


class StorefrontContentTests(TestCase):
    def test_only_visible_active_branches_are_public(self):
        visible = StoreLocation.objects.create(name='Branch', address='Market Road', contact_phone='123', contact_email='branch@example.com', show_on_storefront=True)
        StoreLocation.objects.create(name='Warehouse', show_on_storefront=False)
        StoreLocation.objects.create(name='Closed', show_on_storefront=True, is_active=False)
        response = APIClient().get('/api/v1/locations/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [visible.id])
        self.assertEqual(response.data[0]['contact_email'], 'branch@example.com')
        visible.delete()
        self.assertEqual(APIClient().get('/api/v1/locations/').data, [])

    def test_popup_publication_and_banner_image_replacement(self):
        banner = HomeBanner.objects.create(title='Festival', placement='popup', image='banners/old.jpg', is_active=True)
        serializer = AdminBannerSerializer(banner, data={'image_url':'https://example.com/new.jpg'}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        response = APIClient().get('/api/v1/banners/?placement=popup')
        self.assertEqual(response.data['results'][0]['image'], 'https://example.com/new.jpg')
        banner.delete()
        self.assertEqual(APIClient().get('/api/v1/banners/?placement=popup').data['results'], [])

    def test_published_page_exposes_edited_contact_copy(self):
        page = ServicePage.objects.create(title='Design', slug='design-test', menu='services', status='published', contact_heading='New heading', contact_body='New body')
        response = APIClient().get('/api/v1/pages/')
        item = next(row for row in response.data if row['slug'] == page.slug)
        self.assertEqual((item['contact_heading'], item['contact_body']), ('New heading', 'New body'))
    def test_favicon_saved_in_settings_is_public_and_removable(self):
        from store.models import StoreSettings
        from store.serializers import AdminSettingsSerializer
        settings = StoreSettings.current()
        for value in ('/media/pages/favicon.png', ''):
            serializer = AdminSettingsSerializer(settings, data={'favicon_url': value}, partial=True)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            settings = serializer.save()
            self.assertEqual(APIClient().get('/api/v1/policies/').data['favicon_url'], value)
