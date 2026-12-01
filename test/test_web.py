import os
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {"WB_PASSWORD": "test-only"}, clear=True), patch("dotenv.load_dotenv"), patch("os.makedirs"):
    import frontend


class FrontendTests(unittest.TestCase):
    def setUp(self):
        bridge = self.enterContext(patch.object(frontend, "WyzeBridge"))
        self.api = bridge.return_value.api
        self.api.auth = False
        self.client = frontend.create_app().test_client()

    def test_protected_route_uses_ingress_login_redirect(self):
        response = self.client.get("/", headers={"X-Ingress-Path": "/proxy/"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/proxy/login")

    def test_partial_login_does_not_replace_credentials(self):
        response = self.client.post("/login", data={"email": "test@example.invalid"})
        self.assertEqual(response.json, {"status": "missing credentials"})
        self.api.creds.update.assert_not_called()
        self.api.token_auth.assert_not_called()

    def test_refresh_login_does_not_overwrite_password(self):
        response = self.client.post("/login", data={"refresh": "example-token"})
        self.assertEqual(response.json, {"status": "success"})
        self.api.token_auth.assert_called_once_with(tokens=None, refresh="example-token")
        self.api.creds.update.assert_not_called()
