#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

publish_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source_dir="$publish_dir/../source/sky_sms"

if [[ "${1:-}" == "--help" ]]; then
    printf '%s\n' 'Run bash publish_sms.sh in the ECS publish directory.' \
        'Configure SKY_SMS_IMAGE_PREFIX in .env.prod and log in to the image registry before publishing.'
    exit 0
fi
[[ $# == 0 ]] || { printf '%s\n' 'Run bash publish_sms.sh --help.' >&2; exit 2; }
for tool in git docker python3 flock openssl curl; do
    command -v "$tool" >/dev/null || { printf 'Install %s on the ECS host.\n' "$tool" >&2; exit 1; }
done
[[ -d "$source_dir" && -f "$publish_dir/.env.prod" && -f "$publish_dir/compose.production.yaml" ]] ||
    { printf '%s\n' 'Expected source/sky_sms, publish/.env.prod and publish/compose.production.yaml.' >&2; exit 1; }

exec 9>"$publish_dir/.publish_sms.lock"
flock -n 9 || { printf '%s\n' 'Another Skyai SMS publish is running.' >&2; exit 1; }
docker info >/dev/null
docker compose version >/dev/null
source_prefix=$(git -C "$source_dir" rev-parse --show-prefix)
[[ -z "$source_prefix" ]] ||
    { printf '%s\n' 'source/sky_sms must be the root of the Git checkout.' >&2; exit 1; }
source_status=$(git -C "$source_dir" status --porcelain)
[[ -z "$source_status" ]] ||
    { printf '%s\n' 'Resolve changes in source/sky_sms before publishing.' >&2; exit 1; }

git -C "$source_dir" pull --ff-only
revision=$(git -C "$source_dir" rev-parse --short=12 HEAD)

exec python3 - "$publish_dir" "$source_dir" "$revision" <<'PY'
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit


PUBLISH, SOURCE = (Path(argument).resolve() for argument in sys.argv[1:3])
TAG = sys.argv[3] + "-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
PROJECT = os.environ.get("SKY_SMS_PROJECT_NAME", "skyai-sms-prod")
OWNER_LABEL = "io.skyai.sms.project"
SERVICE_LABEL = "io.skyai.sms.service"
APP_ROLES = ("api", "worker", "web")
DATABASE_ROLES = ("api", "migrate", "worker")
RDS_CLIENT_IMAGE = "mysql:8.4"
MYSQL_DUMP_OPTIONS = ("--single-transaction", "--quick", "--no-tablespaces", "--set-gtid-purged=OFF")


class PublishError(Exception):
    pass


def run(*args, capture=False, check=True, **options):
    if capture:
        options["stdout"] = subprocess.PIPE
    return subprocess.run(args, check=check, text=True, **options)


def inspect(kind, name):
    result = run("docker", kind, "inspect", name, capture=True, check=False, stderr=subprocess.DEVNULL)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def compose_command():
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", PROJECT):
        raise PublishError("SKY_SMS_PROJECT_NAME must be a valid Docker Compose project name.")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("SMS_", "MYSQL_")) and key not in {"HTTPS_PORT", "SKY_SMS_IMAGE_PREFIX"}}
    env["SKY_SMS_IMAGE_TAG"] = TAG
    command = (
        "docker", "compose", "--project-directory", str(PUBLISH), "--project-name", PROJECT,
        "--env-file", str(PUBLISH / ".env.prod"), "-f", str(PUBLISH / "compose.production.yaml"),
    )
    return command, env


def compose_model(command, env):
    rendered = run(*command, "config", "--format", "json", capture=True, env=env).stdout
    if "$$" in rendered:
        # Some Compose versions escape literal dollars for reuse as a Compose file.
        probe = '{"services":{"probe":{"image":"scratch","environment":{"DOLLAR":"$$skyai"}}}}'
        sample = run(
            "docker", "compose", "--project-name", PROJECT, "-f", "-", "config", "--format", "json",
            capture=True, env=env, input=probe,
        )
        dollar = json.loads(sample.stdout)["services"]["probe"]["environment"]["DOLLAR"]
        if dollar == "$$skyai":
            rendered = rendered.replace("$$", "$")
        elif dollar != "$skyai":
            raise PublishError("The installed Compose CLI returned an unexpected interpolation result.")
    return json.loads(rendered)


def release_images(services):
    for role, directory in (("api", "backend"), ("web", "frontend")):
        context = (PUBLISH / services[role]["build"]["context"]).resolve()
        if context != (SOURCE / directory).resolve():
            raise PublishError(f"Set {role}'s build context to ../source/sky_sms/{directory} in the publish manifest.")
    backend = services["api"]["image"]
    prefix, separator, tag = backend.rpartition("-server:")
    if not separator or tag != TAG:
        raise PublishError("Set the API image using SKY_SMS_IMAGE_PREFIX and SKY_SMS_IMAGE_TAG in the publish manifest.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:-]*(/[a-z0-9][a-z0-9._-]*)+", prefix):
        raise PublishError("Set SKY_SMS_IMAGE_PREFIX to registry/namespace/skyai-sms or namespace/skyai-sms in .env.prod.")
    web = services["web"]["image"]
    if web != f"{prefix}-web:{TAG}" or any(services[role]["image"] != backend for role in ("migrate", "worker")):
        raise PublishError("Use matching release tags for the web, API, migration, and worker images.")
    return backend, web


def endpoint(api, web):
    origin = api["environment"]["SMS_APP_ORIGIN"]
    url = urlsplit(origin)
    port = next((port for port in web.get("ports", [])
                 if port["target"] == 443 and port.get("protocol", "tcp") == "tcp"), None)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.path or url.query
            or url.fragment or not port or not port.get("published")):
        raise PublishError("Set an HTTPS SMS_APP_ORIGIN and publish web's container port 443.")
    bind = port.get("host_ip") or "127.0.0.1"
    connect = {"0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(bind, bind)
    if ":" in connect and not connect.startswith("["):
        connect = f"[{connect}]"
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    expected = f"https://{host}" if url.port in (None, 443) else f"https://{host}:{url.port}"
    if origin != expected:
        raise PublishError(f"Use the browser origin {expected} for SMS_APP_ORIGIN.")
    return origin, url.hostname, f"{host}:{url.port or 443}:{connect}:{port['published']}"


def check_certificate(web, host):
    binds = {volume["target"]: Path(volume["source"]) for volume in web.get("volumes", [])
             if volume["type"] == "bind"}
    tls = binds.get("/etc/nginx/tls")
    cert = binds.get("/etc/nginx/tls/fullchain.pem")
    key = binds.get("/etc/nginx/tls/privkey.pem")
    if tls is not None:
        cert = cert or tls / "fullchain.pem"
        key = key or tls / "privkey.pem"
    if cert is None or key is None:
        raise PublishError("Mount the TLS certificate at /etc/nginx/tls/fullchain.pem and the key at /etc/nginx/tls/privkey.pem.")
    for path in (cert, key):
        if not path.is_file() or not os.access(path, os.R_OK):
            raise PublishError(f"TLS file {path} is missing or unreadable.")
    option = "-verify_ip" if ":" in host or re.fullmatch(r"\d+(\.\d+){3}", host) else "-verify_hostname"
    run("openssl", "verify", "-purpose", "sslserver", option, host, "-untrusted", str(cert), str(cert), capture=True)
    use_key = run("openssl", "pkey", "-in", str(key), "-passin", "pass:", "-pubout", capture=True)
    use_cert = run("openssl", "x509", "-in", str(cert), "-pubkey", "-noout", capture=True)
    if use_key.stdout != use_cert.stdout:
        raise PublishError(f"The TLS private key {key} does not match the certificate {cert}.")


def command_flags(model, service, env_file):
    flags = ["--env-file", str(env_file)]
    for mount in service.get("volumes", []):
        source = mount["source"]
        if mount["type"] == "volume":
            source = model["volumes"][source]["name"]
        elif mount["type"] != "bind" or not Path(source).exists():
            raise PublishError(f"Unsupported or missing Docker mount at {mount['target']}.")
        mode = ":ro" if mount.get("read_only", False) else ""
        flags += ["--volume", f"{source}:{mount['target']}{mode}"]
    for port in service.get("ports", []):
        if not port.get("published"):
            raise PublishError("Set an explicit published port in compose.production.yaml.")
        bind = port.get("host_ip", "")
        if ":" in bind and not bind.startswith("["):
            bind = f"[{bind}]"
        prefix = f"{bind}:" if bind else ""
        flags += ["--publish", f"{prefix}{port['published']}:{port['target']}/{port.get('protocol', 'tcp')}"]
    health = service.get("healthcheck", {})
    test = health.get("test", [])
    if health.get("disable") or test[:1] == ["NONE"]:
        flags += ["--no-healthcheck"]
    elif test:
        command = " ".join(shlex.quote(item) for item in test[1:]) if test[0] == "CMD" else test[1]
        flags += ["--health-cmd", command]
        for name in ("interval", "timeout", "start_period", "retries"):
            if name in health:
                flags += ["--health-" + name.replace("_", "-"), str(health[name])]
    logging = service.get("logging", {})
    if logging.get("driver"):
        flags += ["--log-driver", logging["driver"]]
    for key, value in logging.get("options", {}).items():
        flags += ["--log-opt", f"{key}={value}"]
    if service.get("stop_signal"):
        flags += ["--stop-signal", service["stop_signal"]]
    return flags


def managed_containers(names):
    found = {}
    for role, name in names.items():
        container = inspect("container", name)
        if container is None:
            continue
        labels = container["Config"].get("Labels") or {}
        if labels.get(OWNER_LABEL) != PROJECT or labels.get(SERVICE_LABEL) != role:
            raise PublishError(f"Container {name} is not managed by this publisher. Resolve the name conflict before publishing.")
        found[role] = container
    return found


def check_database_volume(volume, existing, desired_environment):
    attachments = run("docker", "ps", "-aq", "--no-trunc", "--filter", f"volume={volume}", capture=True).stdout.split()
    allowed = {existing["Id"]} if existing else set()
    if set(attachments) - allowed:
        raise PublishError(f"The MySQL volume {volume} is attached to a different container.")
    if existing is None:
        return
    if not any(item.get("Name") == volume and item["Destination"] == "/var/lib/mysql"
               for item in existing["Mounts"]):
        raise PublishError("The existing MySQL container uses a different data volume.")
    current = dict(item.split("=", 1) for item in existing["Config"]["Env"] if "=" in item)
    keys = ("MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD")
    if any(current.get(key) != desired_environment.get(key) for key in keys):
        raise PublishError("Use the existing MySQL credentials and database name in .env.prod for updates.")


def wait_container(container, name, timeout, health_required=False):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = run("docker", "inspect", "--format", "{{json .State}}", container, capture=True)
        state = json.loads(state.stdout)
        if state.get("Status") in {"exited", "dead"}:
            raise PublishError(f"Container {name} stopped. Check docker logs {name}.")
        health = (state.get("Health") or {}).get("Status")
        if state.get("Running") and not state.get("Restarting") and (
            health == "healthy" or (health is None and not health_required)
        ):
            return
        time.sleep(2)
    raise PublishError(f"Container {name} did not become ready. Check docker logs {name}.")


def database_connection(services):
    urls = {services[role]["environment"]["SMS_DATABASE_URL"] for role in DATABASE_ROLES}
    if len(urls) != 1:
        raise PublishError("Use the same MySQL connection for the API, worker, and migration.")
    url = urlsplit(urls.pop())
    if (url.scheme != "mysql+pymysql" or not url.hostname or not url.username or not url.password
            or not url.path.strip("/") or url.fragment):
        raise PublishError("Use a mysql+pymysql URL with the database host, credentials, and schema.")
    return url


def bundled_dump_command(mysql):
    dump = r'''
set -eu
umask 077
options=$(mktemp)
trap 'rm -f -- "$options"' EXIT
escaped_user=$(printf '%s' "$MYSQL_USER" | sed 's/[\\"]/\\&/g')
escaped_password=$(printf '%s' "$MYSQL_PASSWORD" | sed 's/[\\"]/\\&/g')
printf '[client]\nuser="%s"\npassword="%s"\n' "$escaped_user" "$escaped_password" > "$options"
mysqldump --defaults-file="$options" --protocol=TCP --host=127.0.0.1 "$@" --databases "$MYSQL_DATABASE"
'''
    return ("docker", "exec", mysql, "sh", "-c", dump, "sh", *MYSQL_DUMP_OPTIONS)


def rds_dump_command(url, directory, network_name):
    query = dict(parse_qsl(url.query, keep_blank_values=True))
    connection_overrides = {"host", "port", "user", "username", "password", "passwd", "db", "database",
                            "unix_socket", "read_default_file", "read_default_group"}
    if connection_overrides.intersection(query):
        raise PublishError("Set the RDS destination and credentials directly in SMS_DATABASE_URL.")
    database = unquote(url.path[1:])
    if database.startswith("-"):
        raise PublishError("SMS_DATABASE_URL has an invalid database name for mysqldump.")
    options = {
        "host": url.hostname,
        "port": str(url.port or 3306),
        "user": unquote(url.username),
        "password": unquote(url.password),
        "default-character-set": query.get("charset", "utf8mb4"),
    }
    client_options = Path(directory) / "rds-client.cnf"
    with client_options.open("x", encoding="utf-8") as output:
        output.write("[client]\n")
        for key, value in options.items():
            if any(character in value for character in "\0\r\n"):
                raise PublishError("RDS backup credentials must be single-line values.")
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            output.write(f'{key}="{escaped}"\n')
    return (
        "docker", "run", "--rm", "--pull", "never", "--network", network_name, "--entrypoint", "mysqldump",
        "--volume", f"{client_options}:/run/skyai-rds.cnf:ro", RDS_CLIENT_IMAGE,
        "--defaults-file=/run/skyai-rds.cnf", "--protocol=TCP", *MYSQL_DUMP_OPTIONS,
        "--databases", database,
    )


def backup_database(dump_command):
    directory = PUBLISH / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    sql = directory / f"{PROJECT}-{TAG}.sql"
    pending = sql.with_suffix(".tmp")
    try:
        with pending.open("xb") as output:
            run(*dump_command, stdout=output)
        if pending.stat().st_size == 0:
            raise PublishError("MySQL returned an empty backup.")
        pending.replace(sql)
    finally:
        pending.unlink(missing_ok=True)
    print(f"MySQL backup saved to {sql}", flush=True)


def publish():
    compose, compose_env = compose_command()
    model = compose_model(compose, compose_env)
    bundled = "mysql" in model["services"]
    roles = ("mysql", "migrate", *APP_ROLES) if bundled else ("migrate", *APP_ROLES)
    services = {role: model["services"][role] for role in roles}
    backend, web = release_images(services)
    names = {role: service.get("container_name", f"{PROJECT}-{role}") for role, service in services.items()}
    if len(set(names.values())) != len(names):
        raise PublishError("The Skyai SMS service container names must be distinct.")
    network = model["networks"]["default"]
    if network.get("driver", "bridge") != "bridge" or any(
        set(service.get("networks", {"default": {}})) != {"default"} for service in services.values()
    ):
        raise PublishError("Use the project's default bridge network for the Skyai SMS services.")
    if any(services[role].get("ports") for role in roles if role != "web"):
        raise PublishError("Only the web service should publish host ports.")
    net_name = network["name"]
    db_url = database_connection(services)
    origin, host, connect_to = endpoint(services["api"], services["web"])
    check_certificate(services["web"], host)
    existing = managed_containers({role: names[role] for role in roles if role != "migrate"})
    if bundled:
        data_mount = next((item for item in services["mysql"].get("volumes", [])
                           if item["type"] == "volume" and item["target"] == "/var/lib/mysql"), None)
        if data_mount is None:
            raise PublishError("Mount a named MySQL volume at /var/lib/mysql for persistent storage.")
        data_volume = model["volumes"][data_mount["source"]]
        volume_name = data_volume["name"]
        db_environment = services["mysql"]["environment"]
        if (db_url.hostname != "mysql" or (db_url.port or 3306) != 3306
                or unquote(db_url.path.lstrip("/")) != db_environment["MYSQL_DATABASE"]
                or unquote(db_url.username) != db_environment["MYSQL_USER"]
                or unquote(db_url.password) != db_environment["MYSQL_PASSWORD"]):
            raise PublishError("The app database URL must target this stack's MySQL service and credentials.")
        check_database_volume(volume_name, existing.get("mysql"), db_environment)
    existing_network = inspect("network", net_name)
    if existing_network and existing_network["Driver"] != "bridge":
        raise PublishError(f"Docker network {net_name} must use the bridge driver.")

    with tempfile.TemporaryDirectory(prefix=".publish-sms-", dir=PUBLISH) as directory:
        flags, env_files = {}, {}
        for role, service in services.items():
            env_files[role] = Path(directory) / f"{role}.env"
            environment = service.get("environment", {})
            if any(not isinstance(value, str) or "\n" in value or "\r" in value for value in environment.values()):
                raise PublishError(f"Set explicit, single-line environment values for {role}.")
            env_files[role].write_text("".join(f"{key}={value}\n" for key, value in environment.items()),
                                        encoding="utf-8")
            flags[role] = command_flags(model, service, env_files[role])
        run(*compose, "build", "--pull", "api", "web", env=compose_env)
        for image in (backend, web):
            run("docker", "push", image)
        run("docker", "run", "--rm", "--pull", "never", "--env-file", str(env_files["api"]),
            backend, "python", "-c", "from app.config import Settings; Settings()")

        if existing_network is None:
            if network.get("external"):
                raise PublishError(f"Create the external network {net_name} before publishing.")
            run("docker", "network", "create", "--driver", "bridge", net_name)
        if bundled and inspect("volume", volume_name) is None:
            if data_volume.get("external"):
                raise PublishError(f"Create the external data volume {volume_name} before publishing.")
            run("docker", "volume", "create", volume_name)

        def start(role, image, detached=True):
            service = services[role]
            lifecycle = ["--detach", "--name", names[role], "--network-alias", role,
                         "--restart", service.get("restart", "unless-stopped")] if detached else ["--rm"]
            pull = ["--pull", "never"] if role != "mysql" else []
            command = service.get("command") or []
            result = run("docker", "run", *lifecycle, *pull, "--network", net_name,
                         "--label", f"{OWNER_LABEL}={PROJECT}", "--label", f"{SERVICE_LABEL}={role}",
                         *flags[role], image, *command, capture=detached)
            return result.stdout.strip() if detached else None

        if bundled:
            if "mysql" in existing:
                database = existing["mysql"]
                mysql = database["Id"]
                if net_name not in database["NetworkSettings"]["Networks"]:
                    raise PublishError("The existing MySQL container is not connected to the configured Docker network.")
                if not database["State"]["Running"]:
                    run("docker", "start", mysql)
            else:
                mysql = start("mysql", services["mysql"]["image"])
            wait_container(mysql, names["mysql"], 180, health_required=True)
            dump_command = bundled_dump_command(mysql)
        else:
            dump_command = rds_dump_command(db_url, directory, net_name)
            if inspect("image", RDS_CLIENT_IMAGE) is None:
                run("docker", "pull", RDS_CLIENT_IMAGE)
            print("Checking the RDS connection.", flush=True)
            check_rds = '''
from sqlalchemy import text
from app.config import Settings
from app.db import create_database_engine
try:
    engine = create_database_engine(Settings().database_url)
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    engine.dispose()
except Exception as error:
    raise SystemExit(f"RDS preflight failed ({type(error).__name__}). Check network access and credentials.") from None
'''
            run("docker", "run", "--rm", "--pull", "never", "--network", net_name,
                "--env-file", str(env_files["api"]), backend, "python", "-c", check_rds)

        old_apps = [existing[role] for role in ("web", "api", "worker") if role in existing]
        running = [item["Id"] for item in old_apps if item["State"]["Running"]]
        try:
            if running:
                print("Pausing the previous release for MySQL backup and migration.", flush=True)
                run("docker", "stop", "--time", "30", *running)
            backup_database(dump_command)
        except (PublishError, subprocess.CalledProcessError, OSError, KeyboardInterrupt):
            if running:
                run("docker", "start", *running, check=False)
            raise

        print("Applying database migrations.", flush=True)
        start("migrate", backend, detached=False)
        if old_apps:
            run("docker", "rm", *(item["Id"] for item in old_apps))
        new_apps = []
        try:
            for role, image in (("api", backend), ("web", web), ("worker", backend)):
                container = start(role, image)
                new_apps.append(container)
                wait_container(container, names[role], 120, health_required=(role == "api"))
                if role == "web":
                    response = run("curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
                                   "--retry", "5", "--retry-connrefused", "--retry-delay", "1",
                                   "--connect-timeout", "5", "--max-time", "10", "--connect-to", connect_to,
                                   f"{origin}/api/health", capture=True)
                    if json.loads(response.stdout) != {"status": "ok"}:
                        raise PublishError("The HTTPS endpoint did not return the expected API health result.")
        except (PublishError, subprocess.CalledProcessError, ValueError, OSError, KeyboardInterrupt):
            if new_apps:
                run("docker", "stop", "--time", "30", *new_apps, check=False)
            raise
    print(f"Published {backend} and {web} at {origin}", flush=True)
    print(f"First TOTP enrollment: docker exec -it {names['api']} python -m app.cli enroll-totp", flush=True)


try:
    publish()
except PublishError as error:
    sys.exit(str(error))
except subprocess.CalledProcessError as error:
    sys.exit(f"Publish stopped after a failed command ({error.cmd[0]}, exit {error.returncode}).")
except KeyError as error:
    sys.exit(f"The production Compose model is missing {error.args[0]}.")
except (ValueError, OSError) as error:
    sys.exit(f"Publish stopped because the production configuration could not be used ({type(error).__name__}).")
except KeyboardInterrupt:
    sys.exit("Publish interrupted. Check the containers and the latest database backup before retrying.")
PY
