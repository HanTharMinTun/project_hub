#!/usr/bin/env bash
# =====================================================================
# Step 3 (alt) - OR reset every credential in an existing .env
#            to freshly generated random values, keeping all
#            other settings untouched (useful after a fresh clone
#            when only the DB password must be chosen locally).
# =====================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

header "Regenerating secrets in .env"
ENV_FILE="${PROJECT_ROOT}/.env"
[ -f "$ENV_FILE" ] || die ".env does not exist - run setup_env.sh first."

gen_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    else
        "$(find_python || echo python3)" -c 'import secrets; print(secrets.token_hex(32))'
    fi
}

set_key() {
    local key="$1" value="$2" file="$3"
    if grep -Eq "^[[:space:]]*${key}=" "$file"; then
        sed -i.bak "s|^${key}=.*|${key}=${value}|" "$file" && rm -f "${file}.bak"
    else
        printf '%s=%s\n' "$key" "$value" >> "$file"
    fi
}

set_key JWT_SECRET_KEY "$(gen_secret)" "$ENV_FILE"
set_key POSTGRES_PASSWORD "hub_$(gen_secret | cut -c1-20)" "$ENV_FILE"

# Optional: reset FIRST_ADMIN_PASSWORD as well (only if a password is set).
if [ -n "${RESET_ADMIN_PASSWORD:-}" ]; then
    set_key FIRST_ADMIN_PASSWORD "$(gen_secret | cut -c1-24)" "$ENV_FILE"
    info "FIRST_ADMIN_PASSWORD reset - update your notes."
fi

ok "Secrets regenerated in .env"
