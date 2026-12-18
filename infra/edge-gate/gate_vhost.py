#!/usr/bin/env python3
"""gate_vhost.py SRC DST PORT PREFIX: rewrite an Atlas nginx vhost so its HTTP Basic door goes
through edge_gate.py (auth_request) instead of auth_basic. PREFIX is the map name prefix
("atlas_staging" or "atlas"). Prints the number of each substitution; refuses partial matches."""

import os
import re
import sys

src, dst, port, prefix = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
email_domain = os.environ.get("ATLAS_GATE_EMAIL_DOMAIN", "atlas.indidea.org")
text = open(src).read()
counts = {}


def sub(name, pattern, repl, text, expected=None, flags=0):
    new, n = re.subn(pattern, repl, text, flags=flags)
    counts[name] = n
    if expected is not None and n != expected:
        raise SystemExit(f"{name}: {n} matches, expected {expected}")
    return new


gate = f"""    # Front door: edge_gate.py checks the HTTP Basic credentials against the htpasswd file or a
    # signed cookie it issues, so a browser that omits Basic credentials on fetch() (Chrome)
    # still reaches the interface (2026-12-05). The verified member is $atlas_gate_user.
    auth_request /_atlas_gate;
    auth_request_set $atlas_gate_user $upstream_http_x_atlas_gate_user;
    auth_request_set $atlas_gate_name $upstream_http_x_atlas_gate_name;
    auth_request_set $atlas_gate_cookie $upstream_http_x_atlas_gate_cookie;
    add_header Set-Cookie $atlas_gate_cookie always;

    location = /_atlas_gate {{
        internal;
        auth_request off;
         proxy_pass http://127.0.0.1:{port}/check;
         proxy_pass_request_body off;
         proxy_set_header Content-Length "";
         proxy_set_header Authorization $http_authorization;
         proxy_set_header Cookie $http_cookie;
         proxy_set_header X-Original-Uri $request_uri;
     }}

    # A visitor who is not signed in and opens a page gets the sign-in page of Atlas, not the
    # browser's password box; other requests (scripts, API calls) still get the Basic challenge.
    error_page 401 = @atlas_sign_in;
    location @atlas_sign_in {{
        if ($http_accept ~* "text/html") {{
            return 302 /account/pages/sign-in?return_to=$request_uri;
        }}
        add_header WWW-Authenticate 'Basic realm="Atlas"' always;
        return 401;
    }}

    # The sign-in page checks a member's name and password here (edge_gate.py /login).
    location = /account/gate/sign-in {{
        auth_request off;
        limit_req zone={prefix}_sign_in burst=5 nodelay;
        limit_req_status 429;
        proxy_pass http://127.0.0.1:{port}/login;
        proxy_set_header Content-Type $http_content_type;
    }}

    location = /_atlas_gate_api {{
        internal;
        auth_request off;
        proxy_pass http://127.0.0.1:{port}/api-key;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Cookie $http_cookie;
    }}
"""
# One zone per instance for the sign-in page: a few tries a minute per address.
text = (
    f"limit_req_zone $binary_remote_addr zone={prefix}_sign_in:1m rate=10r/m;\n" + text
)
text = sub(
    "server auth_basic",
    r'    auth_basic "[^"]+";\n    auth_basic_user_file [^;]+;\n',
    gate,
    text,
    1,
)
text = sub(
    "member name header",
    r'proxy_set_header X-Atlas-User "[^"]+";',
    'proxy_set_header X-Atlas-User "$atlas_gate_user@'
    f'{email_domain}";\n        proxy_set_header X-Atlas-User-Name "$atlas_gate_name";',
    text,
)
text = sub(
    "auth_basic off", r"(\n(\s+)auth_basic off;)", r"\1\n\2auth_request off;", text
)
text = sub(
    "key realm",
    rf"auth_basic \${prefix}_key_realm;",
    "auth_request /_atlas_gate_api;",
    text,
    1,
)
text = sub(
    "member header",
    r'"\$remote_user@atlas\.indidea\.org"',
    f'"$atlas_gate_user@{email_domain}"',
    text,
)
text = sub(
    "role map",
    rf"map \$remote_user \${prefix}(_staging)?_role",
    lambda m: m.group(0).replace("$remote_user", "$atlas_gate_user"),
    text,
)
text = sub(
    "welcome map",
    rf'map "\$request_uri:\$http_authorization" \${prefix}_welcome \{{\n    "/:" 1;',
    f'map "$request_uri:$http_authorization:$cookie_atlas_gate:$cookie_ory_kratos_session" ${prefix}_welcome {{\n    "/:::" 1;',
    text,
)
text = sub(
    "welcome cache",
    r"(location = /welcome\.html \{[^}]*try_files[^\n]*\n)",
    r'\1        add_header Cache-Control "no-store" always;\n',
    text,
)
text = sub(
    "welcome signup links",
    r'<a class="btn" id="b" href="/\?connexion">Sign in</a>',
    '<a class="btn" id="b" href="/account/api/self-service/login/browser">Sign in</a>\n'
    '<a class="btn" id="signup" href="/account/api/self-service/registration/browser">Create an account</a>',
    text,
)
if "$remote_user" in re.sub(r"log_format[^;]+;", "", text):
    left = [line.strip() for line in text.splitlines() if "$remote_user" in line]
    raise SystemExit(f"$remote_user still used: {left}")
open(dst, "w").write(text)
print(counts)
