# Front-door gate (nginx auth_request)

Why: Chrome sends HTTP Basic credentials with page navigations but not with every fetch()
the page makes; the interface's own calls got 401 and a Chrome member never got signed in
(2026-12-05). Firefox sends them every time.

- `edge_gate.py`: answers nginx `auth_request`. Allows a valid `atlas_gate` cookie (HMAC-SHA256,
  14 days, revoked when the login leaves the htpasswd file) or HTTP Basic credentials checked
  against the htpasswd file (passlib, bcrypt or apr1, cached 10 minutes); on Basic success it
  returns the cookie for nginx to set. `/api-key` lets `Bearer` requests through (the key edge
  behind nginx checks the key). Never logs a credential or a cookie.
- Optional Kratos sessions: set `ATLAS_GATE_KRATOS_URL` (or pass `--kratos-url`) to the Kratos
  public URL reachable from the host, for example `http://127.0.0.1:4433`. The gate accepts an
  `ory_kratos_session` cookie only after Kratos reports an active session with a verified
  address, and passes a stable identifier derived from the identity ID in
  `X-Atlas-Gate-User` (never the address). It also passes the identity's name trait, or its
  verified address when no name trait exists, in `X-Atlas-Gate-Name`; the generated vhost maps
  that value to the interface's trusted name header. Positive checks are cached for 5 seconds;
  failures for at most 1 second. Credential order is `atlas_gate`, Kratos session, then Basic, so a
  Kratos outage cannot lock out cookie or Basic members. When the setting is unset, behaviour
  is unchanged.
- `gate_vhost.py SRC DST PORT PREFIX`: rewrites an Atlas vhost from `auth_basic` to the gate
  (server-level `auth_request`, `auth_request off` where `auth_basic off` was, the API-key
  location on `/_atlas_gate_api`, member and display-name headers and role map on
  `$atlas_gate_user`, never the unverified `$remote_user`). The welcome map includes the
  Kratos session cookie, so a signed-in member bypasses the cached welcome page, and the
  welcome response is sent with `Cache-Control: no-store`. When self-service signup is enabled,
  the welcome links use the Kratos login and registration flows; operator accounts keep the
  Basic-auth path. `ATLAS_GATE_EMAIL_DOMAIN`
  (default `atlas.indidea.org`) is the stable identity-header suffix and the domain used by
  account deletion to find the member's interface user.
- `atlas-edge-gate.service.example`: one unit per instance (port, htpasswd, secret file, realm),
  run as www-data.

Deploy: secret file (`openssl rand -hex 32`, owner www-data, mode 600), unit, `gate_vhost.py`,
`nginx -t`, reload (no restart, no interruption). Rollback: restore the vhost backup and reload.
