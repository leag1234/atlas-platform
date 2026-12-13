# Atlas account pages

These are dependency-free static pages served by nginx at `/account/`. They use
the Kratos browser flow API and contain no external requests, CDN, framework or
build step.

## Files

- `pages/sign-up.html`, `pages/sign-in.html`, `pages/verification.html`,
  `pages/recovery.html`, `pages/settings.html`, `pages/goodbye.html`,
  `pages/error.html`
- `js/account.js`: generic Kratos `flow.ui.nodes` renderer and JSON submissions
- `js/altcha-worker.js`: SHA-256 ALTCHA proof-of-work solver
- `js/translations.js`: French, English, German, Spanish and Italian strings
- `assets/account.css` and `assets/atlas-symbol.svg`
- `config.example.json`: deployment configuration template
- `courier/templates/`: Kratos verification and recovery email templates. Kratos v1.3.1 does not
  select courier templates from the identity or flow language, so the valid and invalid variants
  are neutral bilingual FR/EN templates.

## Nginx locations

Serve this directory as `/account/`, proxy the Kratos public API, and expose only
the signup hook's challenge endpoint:

```nginx
location /account/api/ {
    proxy_pass http://127.0.0.1:4433/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location = /account/hook/challenge {
    proxy_pass http://127.0.0.1:8080/challenge;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}

location = /account/hook/delete {
    proxy_pass http://127.0.0.1:8080/delete;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location /account/ {
    alias /opt/atlas/infra/account-ui/;
    try_files $uri $uri.html $uri/ =404;
    add_header Cache-Control "no-cache" always;
}
```


## Configuration

Copy `config.example.json` to `config.json` at deployment and keep it outside
version control. The pages read it from `/account/config.json`. If that file is
absent or unreadable, they use the documented defaults:
`signup_mode: "off"` and `account_deletion_enabled: false`:

- `signup_mode`: `off`, `invite`, or `open`. In `invite` mode the page adds an
  invitation field and sends it in `transient_payload.invitation_code`.
- `account_deletion_enabled`: `false` keeps the deletion button disabled with a
  note; `true` enables the `/account/hook/delete` call.

The signup hook also accepts `ATLAS_ACCOUNT_DELETION_ENABLED`,
`ATLAS_ACCOUNT_DELETE_FRESHNESS_SECONDS`, `ATLAS_PURGE_URL`, and
`ATLAS_PURGE_TOKEN`. The purge service needs `ATLAS_GATE_EMAIL_DOMAIN`, the same
domain `gate_vhost.py` uses for the interface identity. Deletion requires an
active, verified session whose `authenticated_at` timestamp is within the
freshness window.
`authenticated_at` timestamp is within the freshness window.

The ALTCHA solution is always sent for sign-up as
`transient_payload.altcha`. Kratos field lists are not hard-coded: all visible
and hidden inputs, including `csrf_token`, are rendered from `flow.ui.nodes`.
