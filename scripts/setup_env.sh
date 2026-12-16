#!/usr/bin/env bash
# =====================================================================
# Step 3 - create .env from .env.example with generated secrets
#
# An existing .env is NEVER overwritten. Missing keys are appended with
# sane defaults; only the JWT secret placeholder / missing value is
# replaced (so a fresh clone works out of the box).
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Environment file"
cd "$PROJECT_ROOT"

ENV_FILE="${PROJECT_ROOT}/.env"
ENV_EXAMPLE="${PROJECT_ROOT}/.env.example"
[ -f "$ENV_EXAMPLE" ] || die ".env.example not found - are you in the project root?"

gen_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    else
        "$(find_python || echo python3)" -c 'import secrets; print(secrets.token_hex(32))'
    fi
}

# --- 1. Ensure the file exists --------------------------------------
if [ -f "$ENV_FILE" ]; then
    ok ".env already exists - keeping it (no secrets overwritten)."
else
    cp "$ENV_EXAMPLE" "$ENV_FILE"
    # Local dev tweaks: non-production defaults from .env.example.
    sed -i.bak -e 's/^ENVIRONMENT=.*/ENVIRONMENT=local/' \
               -e 's/^DEBUG=.*/DEBUG=true/' "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
    ok "Created .env from .env.example"
fi

# --- 2. Append any keys present in the example but missing in .env ---
appended=0
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|\#*) continue ;; esac
    key="${line%%=*}"
    key="$(printf '%s' "$key" | tr -d '[:space:]')"
    [ -n "$key" ] || continue
    if ! grep -Eq "^[[:space:]]*${key}=" "$ENV_FILE"; then
        printf '%s\n' "$line" >> "$ENV_FILE"
        appended=$((appended + 1))
    fi
done < "$ENV_EXAMPLE"
[ "$appended" -gt 0 ] && info "Added ${appended} missing key(s) from .env.example" || true

# --- 3. Generate a real JWT secret if placeholder/empty --------------
current_secret="$(grep -E '^JWT_SECRET_KEY=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
case "$current_secret" in
    ""|replace-with-a-64-hex-char-secret|dev-only-insecure-key-rotate-before-deploy)
        new_secret="$(gen_secret)"
        if command -v sed >/dev/null 2>&1; then
            # Portable in-place sed (GNU + BSD).
            sed -i.bak "s|^JWT_SECRET_KEY=.*|JWT_SECRET_KEY=${new_secret}|" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
        fi
        ok "Generated a random JWT_SECRET_KEY"
        ;;
    *)
        ok "JWT_SECRET_KEY already set (kept)."
        ;;
esac

# --- 4. Generate a database password if it is the placeholder --------
# A fresh clone carries the template value; replace it with a random
# local-development password so postgres/db steps work unattended.
current_pw="$(grep -E '^POSTGRES_PASSWORD=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
case "$current_pw" in
    ""|replace-with-real-password)
        new_pw="hub_$(gen_secret | cut -c1-20)"
        sed -i.bak "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${new_pw}|" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
        ok "Generated a random POSTGRES_PASSWORD (local development)."
        ;;
    *)
        ok "POSTGRES_PASSWORD already set (kept)."
        ;;
esac

if ! grep -Eq '^\.env$' "${PROJECT_ROOT}/.gitignore" 2>/dev/null; then
    warn ".env is not listed in .gitignore - make sure secrets are never committed."
fi

ok ".env ready at ${ENV_FILE}"
