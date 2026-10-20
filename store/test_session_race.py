from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase


@patch("store.customer_auth.verify_id_token",
       return_value={"uid": "uid-race", "email": "race@example.com", "email_verified": True, "name": "Race"})
class SessionRaceTests(TestCase):
    """A request still carrying the pre-sign-in cookie must not sign the shopper out.

    Signing in replaces the session (a fixation defence), which deletes the old
    session row. A request already in flight with the old cookie used to come
    back with "delete this cookie", and when it landed after the sign-in
    response it wiped the brand-new session: Google sign-in succeeded on the
    server and the shopper was signed out a second later.
    """

    def sign_in(self, client):
        client.get("/api/v1/account/session/")
        return client.post("/api/v1/account/login/", {"id_token": "t"}, content_type="application/json",
                           HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value)

    def test_a_request_with_the_replaced_cookie_does_not_delete_the_new_one(self, _verify):
        browser = Client(enforce_csrf_checks=True)
        # An earlier session in this browser, e.g. a staff sign-in.
        session = browser.session
        session["staff_expires_at"] = "2099-01-01T00:00:00+00:00"
        session.save()
        old_key = browser.cookies[settings.SESSION_COOKIE_NAME].value

        response = self.sign_in(browser)
        self.assertEqual(response.status_code, 200)
        new_key = response.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertNotEqual(new_key, old_key)

        # The request that left before the sign-in answered, with the old cookie.
        in_flight = Client()
        in_flight.cookies[settings.SESSION_COOKIE_NAME] = old_key
        late = in_flight.get("/api/v1/account/session/")
        self.assertEqual(late.json(), {"authenticated": False})
        self.assertNotIn(settings.SESSION_COOKIE_NAME, late.cookies)

        browser.cookies[settings.SESSION_COOKIE_NAME] = new_key
        self.assertTrue(browser.get("/api/v1/account/session/").json()["authenticated"])

    def test_signing_out_still_removes_the_cookie(self, _verify):
        browser = Client(enforce_csrf_checks=True)
        self.sign_in(browser)
        response = browser.post("/api/v1/account/logout/", content_type="application/json",
                                HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies[settings.SESSION_COOKIE_NAME].value, "")
        self.assertFalse(browser.get("/api/v1/account/session/").json()["authenticated"])
