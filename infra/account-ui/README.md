# Atlas account pages

These are dependency-free static pages served by nginx at `/account/`. They use
the Kratos browser flow API and contain no external requests, CDN, framework or
build step.

## Files

- `pages/sign-up.html`, `pages/sign-in.html`, `pages/verification.html`,
  `pages/recovery.html`, `pages/settings.html`, `pages/error.html`
- `js/account.js`: generic Kratos `flow.ui.nodes` renderer and JSON submissions
- `js/altcha-worker.js`: SHA-256 ALTCHA proof-of-work solver
- `js/translations.js`: French, English, German, Spanish and Italian strings
- `assets/account.css` and `assets/atlas-symbol.svg`
- `config.example.json`: deployment configuration template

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

location /account/ {
    alias /opt/atlas/infra/account-ui/;
    try_files $uri $uri.html $uri/ =404;
}
```

The future deletion endpoint will be added as
`location = /account/hook/delete` when the server-side handler exists.

## Configuration

Copy `config.example.json` to `config.json` at deployment and keep it outside
version control. The pages read it from `/account/config.json`. If that file is
absent or unreadable, they use the documented defaults:
`signup_mode: "off"` and `account_deletion_enabled: false`:

- `signup_mode`: `off`, `invite`, or `open`. In `invite` mode the page adds an
  invitation field and sends it in `transient_payload.invitation_code`.
- `account_deletion_enabled`: `false` keeps the deletion button disabled with a
  note; `true` will enable the future `/account/hook/delete` call.

The ALTCHA solution is always sent for sign-up as
`transient_payload.altcha`. Kratos field lists are not hard-coded: all visible
and hidden inputs, including `csrf_token`, are rendered from `flow.ui.nodes`.
