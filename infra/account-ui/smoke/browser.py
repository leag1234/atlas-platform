import argparse
import json
import re
import time
import uuid
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def mailpit_code(address: str) -> str:
    for _ in range(60):
        with urlopen("http://127.0.0.1:8025/api/v1/messages?limit=20") as response:
            messages = json.load(response).get("messages", [])
        messages = [message for message in messages if not message.get("Read")]
        for message in messages:
            recipients = message.get("To") or []
            recipient_addresses = [
                recipient.get("Address", "")
                for recipient in recipients
                if isinstance(recipient, dict)
            ]
            if address in recipient_addresses:
                with urlopen(
                    "http://127.0.0.1:8025/api/v1/message/" + message["ID"]
                ) as response:
                    body = json.load(response).get("Text", "")
                match = re.search(r"\b(\d{6})\b", body)
                if match:
                    return match.group(1)
        time.sleep(1)
    raise RuntimeError("verification code not found")


def mailpit_message(address: str) -> dict:
    for _ in range(60):
        with urlopen("http://127.0.0.1:8025/api/v1/messages?limit=20") as response:
            messages = json.load(response).get("messages", [])
        for message in messages:
            recipients = message.get("To") or []
            recipient_addresses = [
                recipient.get("Address", "")
                for recipient in recipients
                if isinstance(recipient, dict)
            ]
            if address in recipient_addresses:
                return message
        time.sleep(1)
    raise RuntimeError("verification message not found")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:8099")
    args = parser.parse_args()
    address = f"atlas.smoke.{uuid.uuid4().hex[:10]}@example.test"
    password = "correct-horse-battery-staple"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(locale="fr-FR")
        page = context.new_page()
        errors = []
        page.on(
            "console",
            lambda message: errors.append(f"{message.type}: {message.text}")
            if message.type == "error" and "404" not in message.text
            else None,
        )
        page.on(
            "requestfailed",
            lambda request: errors.append(f"request failed: {request.url}"),
        )
        page.on(
            "response",
            lambda response: errors.append(f"HTTP {response.status}: {response.url}")
            if response.status >= 400
            and response.url != args.origin + "/account/config.json"
            else None,
        )
        page.on("pageerror", lambda error: errors.append(str(error)))

        static_response = page.request.get(args.origin + "/account/js/account.js")
        if static_response.status != 200:
            raise RuntimeError("account static file status: " + str(static_response.status))
        cache_control = static_response.headers.get("cache-control", "")
        if cache_control.lower() != "no-cache":
            raise RuntimeError("account static cache-control: " + cache_control)

        page.goto(
            args.origin + "/account/api/self-service/registration/browser",
            wait_until="domcontentloaded",
        )
        page.wait_for_url("**/account/pages/sign-up?flow=*")
        page.wait_for_timeout(1000)
        if errors:
            raise RuntimeError("browser errors: " + "; ".join(errors))
        page.screenshot(path="/tmp/account-signup.png")
        if not page.locator('[name="traits.email"]').count():
            raise RuntimeError(
                "sign-up fields missing; url="
                + page.url
                + "; status="
                + page.locator("[data-account-status]").inner_text()
            )
        expect(page.locator("h1")).to_have_text("Créer un compte")
        page.wait_for_function(
            "() => Boolean(document.querySelector('[name=\"altcha\"]')"
            " && document.querySelector('button[type=\"submit\"]'))"
        )
        page.wait_for_function(
            "() => document.querySelector('[name=\"altcha\"]')?.value.startsWith('{')"
        )
        field_order = page.evaluate(
            "() => Array.from("
            "document.querySelectorAll('[data-account-fields] input, "
            "[data-account-fields] button[type=\"submit\"]'))"
            ".map((node) => node.name || node.getAttribute('name') || '')"
        )
        expected_order = [
            "csrf_token",
            "traits.email",
            "password",
            "invitation_code",
            "altcha",
            "method",
        ]
        if field_order != expected_order:
            raise RuntimeError("sign-up field order: " + ", ".join(field_order))
        page.fill('[name="traits.email"]', address)
        page.fill('[name="password"]', password)
        invitation = page.locator('[name="invitation_code"]')
        if invitation.count():
            invitation.fill("atlas-smoke-invitation-113")
        page.wait_for_function(
            "document.querySelector('[name=\\\"altcha\\\"]') && document.querySelector('[name=\\\"altcha\\\"]').value.startsWith('{')"
        )
        page.click('[data-account-fields] button[type="submit"]')
        page.wait_for_url("**/account/pages/verification?flow=*")
        page.wait_for_load_state("domcontentloaded")
        page.screenshot(path="/tmp/account-after-signup.png")

        verification_message = mailpit_message(address)
        subject = verification_message.get("Subject", "")
        if "Atlas" not in subject or "Please verify your email address" == subject:
            raise RuntimeError("verification subject: " + subject)
        code = mailpit_code(address)
        page.goto(args.origin + "/account/api/self-service/verification/browser")
        page.wait_for_url("**/account/pages/verification?flow=*")
        page.wait_for_selector('[name="email"]')
        expect(page.locator('[for="field-email"]')).to_have_text("Adresse e-mail")
        page.fill('[name="email"]', address)
        page.click('[data-account-fields] button[type="submit"]')
        page.wait_for_selector('[name="code"]')
        expect(
            page.locator('[data-account-fields] button[type="submit"]')
        ).to_have_text("Continuer")
        expect(page.locator('[for="field-code"]')).to_have_text("Code de vérification")
        code = mailpit_code(address)
        page.fill('[name="code"]', code)
        page.click('[data-account-fields] button[type="submit"]')
        page.wait_for_timeout(1000)
        page.screenshot(path="/tmp/account-after-verification.png")
        verification_status = page.locator("[data-account-status]").inner_text()
        if "vérifiée" not in verification_status.lower():
            raise RuntimeError("verification status: " + verification_status)
        if "Loading" in verification_status or "Chargement" in verification_status:
            raise RuntimeError("verification status is stuck: " + verification_status)
        expect(page.locator("[data-account-continue] a")).to_have_text(
            "Continuer vers Atlas"
        )
        if page.locator("[data-account-continue] a").get_attribute("href") != "/":
            raise RuntimeError("verified next step does not target Atlas")

        response = page.evaluate(
            "async () => {"
            "  const response = await fetch('/account/api/sessions/whoami',"
            "    { credentials: 'include', headers: { Accept: 'application/json' } });"
            "  return { status: response.status, body: await response.json() };"
            "}"
        )
        if response["status"] != 200 or not response["body"].get("active"):
            raise RuntimeError("registration did not create a session")

        page.goto(args.origin + "/account/api/self-service/login/browser")
        page.wait_for_url(args.origin + "/")
        page.goto(args.origin + "/account/pages/settings")

        page.wait_for_selector("[data-account-delete]")
        if page.locator("[data-account-delete-dialog]").evaluate("node => node.open"):
            raise RuntimeError("account deletion dialog is open on page load")
        if page.locator("[data-account-delete]").is_disabled():
            raise RuntimeError("account deletion is disabled")
        page.click("[data-account-delete]")
        page.wait_for_selector("[data-account-delete-dialog]")
        expect(page.locator("[data-account-delete-dialog] h2")).to_have_text(
            "Supprimer votre compte ?"
        )
        page.click("[data-account-delete-confirm]")
        page.wait_for_url("**/account/pages/goodbye*")
        page.wait_for_function(
            "document.querySelector('h1')?.textContent === 'Votre compte est supprimé'"
        )
        expect(page.locator("h1")).to_have_text("Votre compte est supprimé")
        response = page.evaluate(
            "async () => {"
            "  const response = await fetch('/account/api/sessions/whoami',"
            "    { credentials: 'include', headers: { Accept: 'application/json' } });"
            "  let body = null;"
            "  try { body = await response.json(); } catch (error) {}"
            "  return { status: response.status, body };"
            "}"
        )
        if response["status"] == 200 and response["body"].get("active"):
            raise RuntimeError("session remains active after deletion")
        print(json.dumps({"address": address, "active": True, "verified": True}))
        browser.close()


if __name__ == "__main__":
    main()
