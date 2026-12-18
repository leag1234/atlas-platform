"""Static and browser tests for the self-service account pages."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
import subprocess
import unittest
from typing import Any
from urllib.parse import urlparse

import yaml
from browser_lifecycle import SharedPlaywright

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = ROOT / "infra/account-ui"
ORIGIN = "https://atlas.test"
PAGES = ["sign-up", "sign-in", "verification", "recovery", "settings", "error"]


class AccountPagesStaticTest(unittest.TestCase):
    def test_every_page_exists_and_uses_only_local_references(self) -> None:
        for name in PAGES:
            page = (ACCOUNT / "pages" / f"{name}.html").read_text()
            self.assertIn("<!doctype html>", page)
            self.assertIn('data-page="' + name + '"', page)
            self.assertNotRegex(page, r"https?://")
            self.assertIn('href="/account/assets/account.css"', page)
            self.assertIn('src="/account/assets/atlas-symbol.svg"', page)

    def test_visible_page_strings_exist_in_all_five_languages(self) -> None:
        script = (ACCOUNT / "js/translations.js").read_text()
        blocks = dict(re.findall(r"(fr|en|de|es|it): \{(.*?)\n    \}", script, re.S))
        self.assertEqual(set(blocks), {"fr", "en", "de", "es", "it"})
        for key in [
            "signup.title",
            "signin.title",
            "verification.title",
            "recovery.title",
            "settings.title",
            "error.title",
            "action.sign-up",
            "action.sign-in",
            "action.verify",
            "action.recover",
            "action.save",
            "action.delete",
            "delete.note",
            "status.loading",
            "status.solving",
            "field.invitation",
            "verification.continue",
            "verification.sign-in",
        ]:
            for language in ["fr", "en", "de", "es", "it"]:
                self.assertIn(f'"{key}":', blocks[language])

    def test_kratos_label_ids_are_translated_in_all_five_languages(self) -> None:
        script = (ACCOUNT / "js/translations.js").read_text()
        blocks = dict(re.findall(r"(fr|en|de|es|it): \{(.*?)\n    \}", script, re.S))
        for key in ["message.1010022", "message.1070009", "message.1070011"]:
            for language in ["fr", "en", "de", "es", "it"]:
                self.assertIn(f'"{key}":', blocks[language])

    def test_config_template_documents_both_flags(self) -> None:
        config = json.loads((ACCOUNT / "config.example.json").read_text())
        self.assertEqual(
            config,
            {
                "signup_mode": "open",
                "account_deletion_enabled": False,
            },
        )

    def test_kratos_compose_uses_static_config_and_environment_overrides(self) -> None:
        compose = yaml.safe_load(
            (ROOT / "infra/kratos/compose.example.yml").read_text()
        )
        kratos = compose["services"]["kratos"]
        self.assertEqual(kratos["image"], "oryd/kratos:v1.3.1")
        self.assertEqual(kratos["command"][:2], ["serve", "-c"])
        self.assertIn("./kratos.yml:/app/kratos.yml:ro", kratos["volumes"])
        self.assertNotIn("python", " ".join(kratos["command"]).lower())
        environment = kratos["environment"]
        for key in [
            "DSN",
            "SERVE_PUBLIC_BASE_URL",
            "SELFSERVICE_FLOWS_REGISTRATION_ENABLED",
            "COURIER_SMTP_CONNECTION_URI",
            "COURIER_SMTP_FROM_ADDRESS",
            "SECRETS_DEFAULT",
        ]:
            self.assertIn(key, environment)
        self.assertNotIn("COURIER_TEMPLATES_ROOT", environment)
        self.assertIn(
            "./courier/templates:/etc/config/courier/templates:ro",
            kratos["volumes"],
        )
        migrate = compose["services"]["kratos-migrate"]
        self.assertIn(
            "./courier/templates:/etc/config/courier/templates:ro",
            migrate["volumes"],
        )
        self.assertNotIn("COURIER_TEMPLATES_ROOT", migrate["environment"])

    def test_kratos_uses_session_hook_and_root_return_url(self) -> None:
        config = yaml.safe_load((ROOT / "infra/kratos/kratos.yml").read_text())
        hooks = config["selfservice"]["flows"]["registration"]["after"]["password"][
            "hooks"
        ]
        self.assertEqual([hook["hook"] for hook in hooks], ["web_hook", "session"])
        self.assertEqual(
            config["selfservice"]["default_browser_return_url"],
            "http://127.0.0.1:4433/",
        )
        self.assertEqual(
            config["courier"]["template_override_path"],
            "/etc/config/courier/templates",
        )

    def test_documented_account_location_disables_browser_caching(self) -> None:
        readme = (ACCOUNT / "README.md").read_text()
        self.assertIn('add_header Cache-Control "no-cache" always;', readme)

    def test_courier_templates_cover_all_code_variants_in_french_and_english(
        self,
    ) -> None:
        root = ROOT / "infra/kratos/courier/templates"
        for flow in ("verification_code", "recovery_code"):
            for variant in ("valid", "invalid"):
                folder = root / flow / variant
                for suffix in ("subject", "body", "body.plaintext"):
                    content = (folder / f"email.{suffix}.gotmpl").read_text()
                    if suffix == "subject":
                        self.assertRegex(content, r"Atlas .* / .* Atlas")
                    else:
                        self.assertIn("EN / FR", content)
                        self.assertIn("Bonjour", content)
                        self.assertIn("Hello", content)
                self.assertIn("{{ .To }}", (folder / "email.body.gotmpl").read_text())
                if variant == "valid":
                    code_field = (
                        "{{ .VerificationCode }}"
                        if flow == "verification_code"
                        else "{{ .RecoveryCode }}"
                    )
                    self.assertIn(
                        code_field, (folder / "email.body.gotmpl").read_text()
                    )

    def test_javascript_regressions_run_with_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        result = subprocess.run(
            [node, "--test", str(ROOT / "tests/account-ui-render.test.js")],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class AccountPagesBrowserTest(unittest.TestCase):
    browser: Any
    playwright: Any

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.browser, cls.playwright = SharedPlaywright.start()
        except Exception as error:  # noqa: BLE001
            raise unittest.SkipTest(f"no browser: {type(error).__name__}")

    @classmethod
    def tearDownClass(cls) -> None:
        SharedPlaywright.stop()

    def setUp(self) -> None:
        self.context = self.browser.new_context(locale="fr-FR")
        self.page = self.context.new_page()
        self.errors: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.serve_files()

    def tearDown(self) -> None:
        self.context.close()

    def serve_files(self) -> None:
        def serve(route: Any) -> None:
            parsed = urlparse(route.request.url)
            path = parsed.path
            if (
                path.startswith("/account/api/self-service/registration/flows")
                and route.request.method == "GET"
            ):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "ui": {
                                "nodes": [
                                    {
                                        "type": "input",
                                        "attributes": {
                                            "name": "csrf_token",
                                            "type": "hidden",
                                            "value": "csrf-1",
                                        },
                                    },
                                    {
                                        "type": "input",
                                        "attributes": {
                                            "name": "traits.email",
                                            "type": "email",
                                            "autocomplete": "email",
                                        },
                                        "meta": {
                                            "label": {
                                                "id": 1070002,
                                                "text": "E-mail address",
                                                "type": "info",
                                            }
                                        },
                                    },
                                    {
                                        "type": "input",
                                        "attributes": {
                                            "name": "password",
                                            "type": "password",
                                            "autocomplete": "new-password",
                                        },
                                        "meta": {
                                            "label": {
                                                "id": 1070001,
                                                "text": "Password",
                                                "type": "info",
                                            }
                                        },
                                    },
                                    {
                                        "type": "input",
                                        "attributes": {
                                            "name": "password",
                                            "type": "submit",
                                            "value": "password",
                                        },
                                        "meta": {
                                            "label": {
                                                "id": 1040001,
                                                "text": "Create account",
                                                "type": "info",
                                            }
                                        },
                                    },
                                ],
                                "messages": [],
                            }
                        }
                    ),
                )
                return
            if path.startswith("/account/config.json"):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"signup_mode":"invite","account_deletion_enabled":false}',
                )
                return
            if path == "/account/hook/challenge":
                self.requests.append({"path": path})
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "algorithm": "SHA-256",
                            "challenge": "03ec85b114b705ca047057cbd0d06a111e52c19fcce84c03850c0dfed1c1c523",
                            "maxnumber": 2,
                            "salt": "test-salt",
                            "signature": "test-signature",
                        }
                    ),
                )
                return
            if (
                path == "/account/api/self-service/registration"
                and route.request.method == "POST"
            ):
                self.requests.append(
                    {
                        "path": path,
                        "body": route.request.post_data_json,
                        "csrf": route.request.headers.get("x-csrf-token"),
                        "csrf_body": route.request.post_data_json.get("csrf_token"),
                    }
                )
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "ui": {"nodes": [], "messages": []},
                            "continue_with": [
                                {
                                    "action": "show_verification_ui",
                                    "flow": {
                                        "id": "vf-1",
                                        "url": "/account/pages/verification?flow=vf-1",
                                    },
                                }
                            ],
                        }
                    ),
                )
                return
            if path.startswith("/account/api/self-service/verification/flows"):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "id": "vf-1",
                            "state": "sent_email",
                            "ui": {"nodes": [], "messages": []},
                        }
                    ),
                )
                return
            relative = path.removeprefix("/account/")
            file = ACCOUNT / relative
            if file.is_file():
                content_type = "text/html; charset=utf-8"
                if file.suffix == ".js":
                    content_type = "text/javascript; charset=utf-8"
                elif file.suffix == ".css":
                    content_type = "text/css; charset=utf-8"
                route.fulfill(
                    status=200,
                    content_type=content_type,
                    body=file.read_text(),
                )
                return
            route.fulfill(status=404, body="")

        self.context.route("**/*", serve)

    def test_signup_renders_generic_fields_solves_altcha_and_submits_json(self) -> None:
        self.page.goto(ORIGIN + "/account/pages/sign-up.html?flow=reg-1")
        self.page.wait_for_selector('[name="traits.email"]')
        self.assertEqual(self.page.locator("h1").inner_text(), "Créer un compte")
        self.assertEqual(
            self.page.locator('[for="field-traits-email"]').inner_text(),
            "Adresse e-mail",
        )
        self.assertEqual(
            self.page.locator('[name="csrf_token"]').input_value(), "csrf-1"
        )
        self.page.fill('[name="traits.email"]', "person@example.test")
        self.page.fill('[name="password"]', "correct-horse-battery")
        self.page.fill('[name="invitation_code"]', "fictional-invite")
        self.page.wait_for_function(
            "() => document.querySelector('[name=\"altcha\"]')?.value.startsWith('{')"
        )
        field_order = self.page.evaluate(
            "() => Array.from(document.querySelectorAll('[data-account-fields] input'))"
            ".map((node) => node.name || node.getAttribute('name') || '')"
        )
        self.assertEqual(
            field_order,
            [
                "csrf_token",
                "traits.email",
                "password",
                "invitation_code",
                "altcha",
            ],
        )
        self.assertEqual(
            self.page.locator('[data-account-fields] button[type="submit"]').count(),
            1,
        )
        self.page.click('[data-account-fields] button[type="submit"]')
        self.page.wait_for_url("**/account/pages/verification?flow=vf-1")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]["path"], "/account/hook/challenge")
        self.assertEqual(self.requests[1]["csrf"], "csrf-1")
        self.assertEqual(self.requests[1]["csrf_body"], "csrf-1")
        self.assertEqual(self.requests[1]["body"]["password"], "password")
        self.assertEqual(
            self.requests[1]["body"]["traits.email"], "person@example.test"
        )
        self.assertEqual(
            self.requests[1]["body"]["transient_payload"]["invitation_code"],
            "fictional-invite",
        )
        self.assertEqual(
            self.requests[1]["body"]["transient_payload"]["altcha"]["algorithm"],
            "SHA-256",
        )
        self.assertEqual(
            self.requests[1]["body"]["transient_payload"]["altcha"]["number"], 0
        )
        self.assertEqual(self.errors, [])

    def test_sign_in_without_self_service_accounts_uses_the_front_door(self) -> None:
        sent: list[Any] = []

        def gate(route: Any) -> None:
            sent.append(route.request.post_data_json)
            route.fulfill(
                status=200, content_type="application/json", body='{"ok":true}'
            )

        self.context.route("**/account/gate/sign-in", gate)
        self.page.goto(ORIGIN + "/account/pages/sign-in.html?return_to=/c/fictional")
        self.page.get_by_label("Identifiant ou adresse e-mail").fill("ada")
        self.page.get_by_label("Mot de passe").fill("first-pass")
        with self.page.expect_request("**/c/fictional"):
            self.page.get_by_role("button", name="Se connecter").click()
        self.assertEqual(sent, [{"identifier": "ada", "password": "first-pass"}])
        self.assertTrue(self.page.locator("a[href*='sign-up']").is_hidden())
        self.assertEqual(self.errors, [])

    def test_sign_in_never_returns_to_another_site(self) -> None:
        self.context.route(
            "**/account/gate/sign-in",
            lambda route: route.fulfill(
                status=200, content_type="application/json", body="{}"
            ),
        )
        self.page.goto(
            ORIGIN + "/account/pages/sign-in.html?return_to=//elsewhere.test/x"
        )
        self.page.get_by_label("Identifiant ou adresse e-mail").fill("ada")
        self.page.get_by_label("Mot de passe").fill("first-pass")
        with self.page.expect_request(ORIGIN + "/"):
            self.page.get_by_role("button", name="Se connecter").click()

    def test_settings_delete_is_disabled_behind_config_flag(self) -> None:
        self.page.goto(ORIGIN + "/account/pages/settings.html")
        self.page.wait_for_selector("[data-account-delete]")
        self.page.wait_for_function(
            "!document.querySelector('[data-account-delete]').disabled === false"
        )
        self.assertTrue(self.page.locator("[data-account-delete]").is_disabled())
        self.assertFalse(
            self.page.evaluate(
                "document.querySelector('[data-account-delete-dialog]').open"
            )
        )
        self.assertFalse(self.page.locator("[data-account-delete-note]").is_hidden())


if __name__ == "__main__":
    unittest.main()
