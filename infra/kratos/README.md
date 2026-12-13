# Kratos identity service

This directory contains the files needed to run [Ory Kratos](https://www.ory.sh/kratos/) v1.3.1 beside Atlas. Kratos's public API is intended to be proxied at `/account/api`, and the account pages at `/account/` are a separate future component.

## Settings

Create an environment file or export these settings:

- `ATLAS_PUBLIC_BASE_URL`: public instance origin, for example `https://atlas.example`.
- `ATLAS_SIGNUP`: `off`, `invite`, or `open` for the signup hook.
- `ATLAS_SIGNUP_REGISTRATION_ENABLED`: Kratos registration flag derived from
  `ATLAS_SIGNUP`: `false` for `off`, `true` for `invite` and `open`.
- `ATLAS_ALTCHA_CHALLENGE_STORE`: writable path used to make each challenge single-use.
- `KRATOS_POSTGRES_PASSWORD`, `KRATOS_SECRET`, and `ATLAS_ALTCHA_HMAC_KEY`: secrets generated for the installation.
- `KRATOS_SMTP_URL`: any SMTP connection URI supported by Kratos.
- `KRATOS_SMTP_FROM_ADDRESS`: sender address for verification and recovery messages.

The compose example uses PostgreSQL 16 and runs migrations before Kratos. Every published port is bound to `127.0.0.1`; nginx must be the only public entry point.

`kratos.yml` is static. Compose passes deployment values to Kratos with its
native environment-variable overrides, such as `DSN`,
`SERVE_PUBLIC_BASE_URL`, `SELFSERVICE_FLOWS_REGISTRATION_ENABLED`,
`COURIER_SMTP_CONNECTION_URI`, and `SECRETS_DEFAULT`. The Kratos image does not
contain Python, so no configuration is generated inside its container.

## Signup modes

- `off` sets Kratos registration to disabled.
- `invite` requires an invitation code in the registration `transient_payload`.
- `open` requires only the ALTCHA proof-of-work solution.

The signup hook serves `GET /challenge` and `POST /registration`. Kratos calls the latter from the password registration flow's `after.password` hook with `response.parse: true`. In Kratos v1.3.1 this runs before the identity is stored and can interrupt registration. The Jsonnet body sends only the flow's `transient_payload`, which contains the ALTCHA solution and, in invite mode, the invitation code.

Invitation codes are stored as one SHA-256 hash per line in `invitation-hashes.txt`. A valid hash is removed from that file and appended to `used-invitation-hashes.txt` under a file lock, so each code can be consumed once even when concurrent registrations race. ALTCHA challenges are also consumed once under a file lock.

## Nginx locations

Add these locations to the existing Atlas server:

```nginx
location /account/api/ {
    proxy_pass http://127.0.0.1:4433/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location /account/ {
    # Account pages are delivered by the next task.
    return 503;
}
```

## Running and stopping

```sh
cd infra/kratos
export ATLAS_SIGNUP_REGISTRATION_ENABLED=true
docker compose -f compose.example.yml up -d --build
docker compose -f compose.example.yml down
```

Kratos validates the configuration while starting. To validate the static file
and the environment overrides without keeping a server running, start the
pinned image with a short timeout and check that it reaches the HTTP startup
messages:

```sh
docker run --rm --network host \
  -e DSN=memory \
  -e SERVE_PUBLIC_BASE_URL=http://127.0.0.1:4433/account/api \
  -e SELFSERVICE_FLOWS_REGISTRATION_ENABLED=false \
  -e COURIER_SMTP_CONNECTION_URI=smtp://127.0.0.1:1025/?disable_starttls=true \
  -e COURIER_SMTP_FROM_ADDRESS=accounts@atlas.example \
  -e SECRETS_DEFAULT=example-secret-123 \
  -v "$PWD/kratos.yml:/app/kratos.yml:ro" \
  -v "$PWD/registration-body.jsonnet:/etc/config/registration-body.jsonnet:ro" \
  -v "$PWD/identity.schema.json:/etc/config/identity.schema.json:ro" \
  --entrypoint sh oryd/kratos:v1.3.1 \
  -c "timeout 8 kratos serve -c /app/kratos.yml --watch-courier"
```

Kratos v1.3.1 has no `--config-validate-only` flag. The timeout is intentional:
configuration errors are reported before startup, while a valid configuration
prints the public and admin HTTP startup messages before the process exits.

For a test-only mail catcher, keep the commented `mailpit` service enabled and set `KRATOS_SMTP_URL=smtp://mailpit:1025/?disable_starttls=true`. Remove Mailpit and use a real SMTP server for production.

## Backups

Back up the PostgreSQL database before changing Kratos or the identity schema:

```sh
docker compose -f compose.example.yml exec postgres pg_dump -U kratos kratos > kratos-$(date -u +%Y%m%dT%H%M%SZ).sql
```

Restore into a fresh database with `psql` using the same `kratos` database and user. Also back up `invitation-hashes.txt` and `used-invitation-hashes.txt`; the compose example stores them in the `signup-hook-data` volume.
