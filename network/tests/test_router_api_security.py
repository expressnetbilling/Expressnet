from django.test import SimpleTestCase

from network.services.provisioning import RouterConnectionManager, RouterOSAPIError


class RouterApiSecurityTests(SimpleTestCase):
    def setUp(self):
        self.manager = RouterConnectionManager()
        self.router = {
            "id": "tenant-1",
            "mikrotik_host": "router.example.test",
            "mikrotik_user": "expressnet",
            "mikrotik_pass": "not-used-by-this-test",
        }

    def test_defaults_to_verified_api_ssl_and_challenge_login(self):
        credentials, _ = self.manager.credentials_for(self.router)

        self.assertEqual(credentials.port, 8729)
        self.assertTrue(credentials.use_ssl)
        self.assertTrue(credentials.ssl_verify)
        self.assertFalse(credentials.plaintext_login)

    def test_never_permits_cleartext_or_unverified_router_api(self):
        with self.assertRaisesRegex(RouterOSAPIError, "Unencrypted"):
            self.manager.credentials_for({**self.router, "mikrotik_use_ssl": False})
        with self.assertRaisesRegex(RouterOSAPIError, "certificate verification"):
            self.manager.credentials_for({**self.router, "mikrotik_ssl_verify": False})
