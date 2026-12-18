#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
env_file="$project_dir/.env.production"
project_name=${SKYAI_PROJECT_NAME:-skyai-sms-prod}
backup_dir="$project_dir/.production-backups"
certificate="$project_dir/certs/fullchain.pem"
private_key="$project_dir/certs/privkey.pem"
temporary_file=""

cleanup() {
    if [[ -n "$temporary_file" ]]; then
        rm -f -- "$temporary_file"
    fi
}
trap cleanup EXIT

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage
  bash scripts/deploy.sh init https://sms.example.com
  bash scripts/deploy.sh check
  bash scripts/deploy.sh deploy
  bash scripts/deploy.sh enroll-totp
  bash scripts/deploy.sh backup
  bash scripts/deploy.sh status

Run on the Linux deployment host. SKYAI_PROJECT_NAME defaults to skyai-sms-prod.
EOF
}

require() {
    command -v "$1" >/dev/null || fail "Install $1 on the deployment host."
}

compose() (
    # Use the production file even if the calling shell has local development settings.
    while IFS= read -r setting; do
        case "$setting" in
            SMS_*|MYSQL_PASSWORD|MYSQL_ROOT_PASSWORD|HTTPS_PORT) unset "$setting" ;;
        esac
    done < <(compgen -e)
    docker compose --project-directory "$project_dir" --project-name "$project_name" \
        --env-file "$env_file" -f "$project_dir/compose.yaml" \
        -f "$project_dir/compose.production.yaml" "$@"
)

parse_origin() {
    local pattern='^https://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?)(:([1-9][0-9]{0,4}))?$'
    [[ "$1" =~ $pattern ]] || fail "Use an HTTPS origin such as https://sms.example.com."
    site_host=${BASH_REMATCH[1],,}
    site_port=${BASH_REMATCH[4]:-443}
    (( site_port <= 65535 )) || fail "The HTTPS port is out of range."
    site_origin="https://$site_host"
    if [[ "$site_port" != 443 ]]; then
        site_origin+=":$site_port"
    fi
}

fernet_key() {
    openssl rand -base64 32 | tr '/+' '_-'
}

init_config() {
    parse_origin "$1"
    if [[ -e "$env_file" || -L "$env_file" ]]; then
        fail ".env.production already exists. Use the existing configuration."
    fi
    require openssl
    local mysql_password mysql_root_password admin_password jwt_secret code_key totp_key
    mysql_password=$(openssl rand -hex 24)
    mysql_root_password=$(openssl rand -hex 24)
    admin_password=$(openssl rand -hex 20)
    jwt_secret=$(openssl rand -hex 32)
    code_key=$(fernet_key)
    totp_key=$(fernet_key)
    mkdir -p -- "$project_dir/certs"
    temporary_file=$(mktemp "$project_dir/.env.production.XXXXXXXX")
    cat >"$temporary_file" <<EOF
SMS_APP_ORIGIN=$site_origin
HTTPS_PORT=$site_port
MYSQL_PASSWORD=$mysql_password
MYSQL_ROOT_PASSWORD=$mysql_root_password
SMS_ADMIN_USERNAME=admin
SMS_ADMIN_PASSWORD=$admin_password
SMS_JWT_SECRET=$jwt_secret
SMS_CODE_KEY=$code_key
SMS_TOTP_KEY=$totp_key
SMS_PROVIDER=luban
SMS_LUBAN_API_KEY=
SMS_LUBAN_COUNTRY_PARAMETER=country
SMS_ENABLE_REUSE=false
EOF
    ln -- "$temporary_file" "$env_file" || fail "Could not create .env.production."
    printf 'Created .env.production for %s\n' "$site_origin"
    printf '%s\n' 'Set SMS_LUBAN_API_KEY and copy the TLS files into certs/ before deployment.'
}

check_compose() {
    [[ "$project_name" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "SKYAI_PROJECT_NAME is not a valid Compose project name."
    [[ -f "$env_file" && ! -L "$env_file" ]] || fail "Create .env.production with the init command."
    chmod 600 -- "$env_file"
    require docker
    docker compose version >/dev/null || fail "Install Docker Compose v2."
    compose config --quiet
}

check_deployment() {
    require openssl
    local environment configured_origin configured_port mysql_password
    environment=$(compose config --environment)
    configured_origin=$(printf '%s\n' "$environment" | sed -n 's/^SMS_APP_ORIGIN=//p')
    configured_port=$(printf '%s\n' "$environment" | sed -n 's/^HTTPS_PORT=//p')
    mysql_password=$(printf '%s\n' "$environment" | sed -n 's/^MYSQL_PASSWORD=//p')
    parse_origin "$configured_origin"
    [[ "$configured_origin" == "$site_origin" && "$configured_port" == "$site_port" ]] ||
        fail "Set SMS_APP_ORIGIN=$site_origin and HTTPS_PORT=$site_port."
    [[ "$mysql_password" =~ ^[A-Za-z0-9_.~-]+$ ]] ||
        fail "MYSQL_PASSWORD must use URL-safe characters for the Compose database URL."
    [[ -s "$certificate" && -s "$private_key" ]] ||
        fail "Copy fullchain.pem and privkey.pem into certs/."

    local match_option="-verify_hostname"
    if [[ "$site_host" =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then
        match_option="-verify_ip"
    fi
    openssl verify -purpose sslserver "$match_option" "$site_host" \
        -untrusted "$certificate" "$certificate" >/dev/null ||
        fail "The TLS certificate must be trusted, current, and valid for $site_host."

    local certificate_public_key private_public_key
    certificate_public_key=$(openssl x509 -in "$certificate" -pubkey -noout)
    private_public_key=$(openssl pkey -in "$private_key" -passin pass: -pubout) ||
        fail "Provide a readable TLS private key without a passphrase."
    [[ "$certificate_public_key" == "$private_public_key" ]] ||
        fail "The TLS private key does not match the certificate."
    printf 'Production configuration checked for %s\n' "$site_origin"
}

lock_deployment() {
    require flock
    exec 9>"$project_dir/.production-deploy.lock"
    flock -n 9 || fail "Another production deployment, backup, or enrollment is running."
}

backup_database() {
    mkdir -p -m 700 -- "$backup_dir"
    chmod 700 -- "$backup_dir"
    temporary_file=$(mktemp "$backup_dir/.dump.XXXXXXXX")
    compose exec -T mysql sh -eu -c '
        umask 077
        client_options=$(mktemp)
        trap "rm -f -- \"$client_options\"" EXIT
        printf "[client]\nuser=%s\npassword=%s\n" "$MYSQL_USER" "$MYSQL_PASSWORD" >"$client_options"
        mysqldump --defaults-file="$client_options" --protocol=TCP --host=127.0.0.1 \
            --single-transaction --quick --no-tablespaces --set-gtid-purged=OFF \
            --databases "$MYSQL_DATABASE"
    ' >"$temporary_file"
    [[ -s "$temporary_file" ]] || fail "MySQL returned an empty backup."
    local destination="$backup_dir/$project_name-$(date -u +%Y%m%dT%H%M%SZ)-${temporary_file##*.}.sql"
    mv -- "$temporary_file" "$destination"
    temporary_file=""
    printf 'Database backup saved to %s\n' "$destination"
}

deploy() {
    require curl
    check_deployment
    local up_help
    up_help=$(compose up --help)
    [[ "$up_help" == *"--wait-timeout"* ]] || fail "Update Docker Compose v2 to a release with --wait-timeout."
    lock_deployment
    printf '%s\n' 'Building production images.'
    compose build --pull api web
    compose run --rm -T --no-deps api python -c 'from app.config import Settings; Settings()'
    printf '%s\n' 'Pausing application services for backup and migration.'
    compose stop --timeout 30 web api worker
    compose up -d --wait --wait-timeout 180 mysql
    backup_database
    compose run --rm -T --no-deps migrate
    compose up -d --no-build --no-deps --wait --wait-timeout 120 api worker
    compose up -d --no-build --no-deps --wait --wait-timeout 60 web

    local health
    health=$(curl --fail --silent --show-error --noproxy '*' --connect-timeout 5 \
        --max-time 10 --retry 5 --retry-connrefused --retry-delay 1 \
        --connect-to "$site_host:$site_port:127.0.0.1:$site_port" "$site_origin/api/health") ||
        fail "The HTTPS health check failed. Inspect the api and web container logs."
    [[ "$health" == '{"status":"ok"}' ]] || fail "The API did not return the expected health status."
    compose ps
    printf 'Deployment available at %s\n' "$site_origin"
    printf '%s\n' 'For a new administrator, run bash scripts/deploy.sh enroll-totp in this terminal.'
}

case "${1:-help}" in
    init)
        [[ $# -eq 2 ]] || fail "Run bash scripts/deploy.sh init https://sms.example.com."
        init_config "$2"
        ;;
    check|deploy|enroll-totp|backup|status)
        [[ $# -eq 1 ]] || fail "Unexpected arguments. Run bash scripts/deploy.sh --help."
        check_compose
        case "$1" in
            check) check_deployment ;;
            deploy) deploy ;;
            enroll-totp)
                [[ -t 0 && -t 1 ]] || fail "Run enrollment in an interactive terminal."
                lock_deployment
                compose exec api python -m app.cli enroll-totp
                ;;
            backup)
                lock_deployment
                backup_database
                ;;
            status) compose ps -a ;;
        esac
        ;;
    help|-h|--help) usage ;;
    *) usage >&2; exit 2 ;;
esac
