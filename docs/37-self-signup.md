# 37. Self-service accounts

Status: design, awaiting owner decisions (section 6). Owner requirement 2026-12-11: self-service accounts are blocking
for a public release.

## 1. Today

- The front door is `infra/edge-gate/edge_gate.py`: an nginx `auth_request` service that accepts an HMAC cookie or HTTP
  Basic credentials checked against an htpasswd file. Every account is a line added to that file by an operator.
- The interface trusts the member name the gate passes (`X-Atlas-Gate-User`); the orchestrator applies per-user caps
  (`ATLAS_USER_MONTHLY_EUR`, `services/orchestrator/daily_budget.py`).
- There is no sign-up, no e-mail verification, no password reset, no account deletion by the person.

## 2. Requirements

1. Anyone can create an account with an e-mail address and a password, without an operator.
2. The address is verified before the first paid turn.
3. Password reset and account deletion by the person (GDPR: erasure and export).
4. Abuse resistance without a third-party tracker: no reCAPTCHA, no hCaptcha, no fingerprinting.
5. A new account starts with a bounded budget; the existing per-user caps keep working.
6. Self-hostable by any organisation installing Atlas, configured by a few settings (owner rule 2026-11-16).
7. Existing accounts keep working during and after the migration.
8. Every component on owned or EU infrastructure; no United States identity or e-mail provider in the path.

## 3. Existing projects surveyed

| Component | Licence | Fit |
|---|---|---|
| Ory Kratos | Apache-2.0, core without open-core restrictions | Self-service registration, verification, recovery, settings and deletion flows over an API; headless (we keep our own pages); sessions checked with `/sessions/whoami`, which fits the existing `auth_request` gate. CAPTCHA and SSO are in its paid enterprise tier, so CAPTCHA comes from ALTCHA. |
| Zitadel | AGPL-3.0 since v3 (2025) | Complete, but a second AGPL product to operate and a larger surface than needed. |
| Keycloak | Apache-2.0 | Complete; heavy (JVM), its own themed pages, more to operate. |
| Open WebUI built-in sign-up | (clean-room rule: features only) | Lives behind our gate, so it cannot be the gate; no e-mail verification flow we can rely on. |
| ALTCHA | MIT (widget, server libraries) | Proof-of-work challenge solved in the browser; no cookies, no tracking, self-hosted. |
| Scaleway Transactional Email | service (EU) | Verification and reset e-mails from the same provider as the infrastructure; usage-billed (a third-party directory lists 300 free e-mails a month, then about 0.25 EUR per 1,000: to confirm on Scaleway's price page). Any SMTP server can replace it. |

Sources: github.com/ory/kratos (README, licence), zitadel.com/blog/apache-to-agpl, altcha.org/open-source-captcha,
scaleway.com/en/transactional-email-tem.

## 4. Recommended design

- **Identity**: one Ory Kratos instance per Atlas instance, its own database (PostgreSQL already runs on the hosts), not
  reachable from outside except its public flow API behind nginx.
- **Pages**: Atlas serves its own sign-up, sign-in, verification, reset and account pages (same look as the interface,
  five interface languages), calling Kratos flows. ALTCHA protects sign-up and reset.
- **Gate**: `edge_gate.py` gains one more accepted credential: a Kratos session cookie, checked with `whoami` (cached a
  few seconds). The member name passed on is a stable identifier derived from the Kratos identity. Basic and the
  htpasswd file stay accepted during the migration, then become an operator-only fallback.
- **Budget**: a new verified account gets `ATLAS_NEW_ACCOUNT_MONTHLY_EUR` (owner decision) until an operator or a
  future billing step raises it; unverified accounts cannot run a turn.
- **Limits**: per-IP and per-address sign-up rate limits in nginx and the gate; disposable-domain blocking only if abuse
  is measured (no list by default).
- **Deletion**: the account page deletes the Kratos identity and calls the existing data deletion of the interface and
  the orchestrator; export uses the existing conversation export.
- **Configuration**: `ATLAS_SIGNUP=open|invite|off`, SMTP settings, `ATLAS_NEW_ACCOUNT_MONTHLY_EUR`. Default `off`, so an
  installation keeps today's behaviour until it opts in.

## 5. Plan

1. Kratos on staging with its database, flows reachable at `/account/` behind nginx; e-mail through the chosen sender.
2. Atlas pages for sign-up, verification, sign-in, reset (ALTCHA on sign-up and reset).
3. Gate accepts the Kratos session; tests with fictional accounts; the existing members keep working.
4. Budget for new accounts and rate limits; deletion and export.
5. Staging battery with a fresh self-registered account (end to end, real e-mail to a test mailbox), then production on
   the owner's decision.

## 6. Owner decisions

1. Opening: open sign-up, invitation code, or a waiting list approved by an operator.
2. Monthly budget of a new verified account (EUR).
3. E-mail sender: Scaleway Transactional Email on the Atlas domain, or another SMTP server.
4. Existing accounts: stay as they are (operator accounts), or are invited to move to self-service accounts.
