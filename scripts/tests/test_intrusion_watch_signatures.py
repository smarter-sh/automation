"""Test scripts/intrusion_watch/signatures.py: which requests are obvious probes, and of which kind."""

import unittest

from intrusion_watch.signatures import classify, describe, normalize_path


def category_of(target: str) -> str | None:
    """The name of a target's category, or None."""
    category = classify(target)
    if category is None:
        return None
    return category.name


class ClassifyTest(unittest.TestCase):
    """Every probe seen in prod is classified, and the platform's own routes are not."""

    def test_secrets_and_hidden_files(self):
        for target in (
            "/.env",
            "/.env.production",
            "/.git/config",
            "/.git/HEAD",
            "/.aws/credentials",
            "/.vscode/sftp.json",
        ):
            with self.subTest(target=target):
                self.assertEqual(category_of(target), "secrets")

    def test_php_and_wordpress(self):
        for target in (
            "/wp-login.php",
            "/blog/wp-login.php",
            "/wp-content/plugins/contact-form-entries/readme.txt",
            "/livewire/livewire.js",
            "/sanctum/csrf-cookie",
            "/xmlrpc.php",
        ):
            with self.subTest(target=target):
                self.assertEqual(category_of(target), "php")

    def test_vpn_and_appliance_logins(self):
        for target in (
            "/global-protect/login.esp",
            "/%2BCSCOE%2B/logon.html",
            "/dana-na/auth/url_default/welcome.cgi",
            "/logon/LogonPoint/index.html",
            "/sslvpn/Login/Login",
            "/remote/login",
            "/vpn/index.html",
        ):
            with self.subTest(target=target):
                self.assertEqual(category_of(target), "vpn-login")

    def test_other_stacks_and_backups(self):
        self.assertEqual(category_of("/cgi-bin/welcome"), "other-stack")
        self.assertEqual(category_of("/actuator/env"), "other-stack")
        self.assertEqual(category_of("/backup.zip"), "backup")
        self.assertEqual(category_of("/site.tar.gz"), "backup")

    def test_traversal_and_injection_in_the_query_string(self):
        self.assertEqual(category_of("/static/%2e%2e/%2e%2e/etc/passwd"), "traversal")
        self.assertEqual(category_of("/search?q=${jndi:ldap://x/a}"), "injection")
        self.assertEqual(category_of("/items?id=1+UNION+SELECT+password"), "injection")

    def test_the_platforms_routes_are_not_probes(self):
        for target in (
            "/",
            "/login/",
            "/api/v1/cli/apply/",
            "/api/v1/cli/json-schema/Chat/",
            "/api/web/account/login/",
            "/api/v1/mcp/smarter-project/smarter/",
            "/dashboard/passthrough/",
            "/secrets/abc123/",
            "/keys/",
            "/static/css/app.css",
            "/robots.txt",
            "/favicon.ico",
            "/.well-known/security.txt",
            "/.well-known/acme-challenge/token",
            "/site.webmanifest?v=1.2.1",
        ):
            with self.subTest(target=target):
                self.assertIsNone(category_of(target))


class NormalizeTest(unittest.TestCase):
    """Paths are normalized as the sensitive files middleware does."""

    def test_decodes_lowercases_and_collapses(self):
        self.assertEqual(normalize_path("/%2BCSCOE%2B//Logon.html"), "/+cscoe+/logon.html")

    def test_resolves_traversal(self):
        self.assertEqual(normalize_path("/a/../.git/HEAD"), "/.git/head")

    def test_describe(self):
        self.assertIn(".env", describe("secrets"))
        self.assertEqual(describe("unknown"), "unknown")


if __name__ == "__main__":
    unittest.main()
