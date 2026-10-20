from unittest.mock import MagicMock, patch

from django.test import TestCase


class FirebaseProxyTests(TestCase):
    @patch.dict("os.environ", {"FIREBASE_PROJECT_ID": "demo-project"})
    @patch("store.firebase_proxy.urlopen")
    def test_auth_iframe_can_be_framed_by_this_site_only(self, urlopen):
        reply = MagicMock(status=200, headers={"Content-Type": "text/html"})
        reply.read.return_value = b"<html></html>"
        urlopen.return_value.__enter__.return_value = reply
        response = self.client.get("/__/auth/iframe?apiKey=x")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(urlopen.call_args[0][0].full_url,
                         "https://demo-project.firebaseapp.com/__/auth/iframe?apiKey=x")
