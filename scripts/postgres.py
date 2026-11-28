"""Repeatable user-local PostgreSQL installation, lifecycle and backup.

Binaries/caches/installer HOME live in .runtime/. Data and random SCRAM
passwords live in .data/. Nothing is installed into the user's shell profile.
The database is a separate process, so restarting FastAPI does not stop it.
"""

import argparse
import io
import json
import os
import platform
import secrets
import ssl
import subprocess
import sys
import tarfile
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import certifi
import psycopg
from psycopg import sql

from app.settings import LOCAL_APP_USER, LOCAL_DATABASE, PROJECT_ROOT, Settings

RUNTIME = PROJECT_ROOT / ".runtime"
PREFIX = RUNTIME / "postgres"
MICROMAMBA = RUNTIME / "bin" / "micromamba"


def binary(name: str) -> str:
    return str(PREFIX / "bin" / name)


def run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, text=True, **kwargs)


def platform_subdir() -> str:
    system, machine = platform.system(), platform.machine().lower()
    platforms = {
        ("Darwin", "arm64"): "osx-arm64",
        ("Darwin", "x86_64"): "osx-64",
        ("Linux", "x86_64"): "linux-64",
        ("Linux", "aarch64"): "linux-aarch64",
    }
    if (system, machine) not in platforms:
        raise RuntimeError(f"Unsupported local install platform: {system}/{machine}. Use DATABASE_URL.")
    return platforms[system, machine]


def install(settings: Settings) -> None:
    if settings.database_url.get_secret_value().strip():
        print("DATABASE_URL is set; skipping the local PostgreSQL install.")
        return
    if not MICROMAMBA.is_file():
        url = f"https://micro.mamba.pm/api/micromamba/{platform_subdir()}/latest"
        print("Downloading micromamba into .runtime/ (no admin privileges needed)...", flush=True)
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(url, timeout=90, context=context) as response:
            archive = response.read(50_000_001)
        if len(archive) > 50_000_000:
            raise RuntimeError("Unexpectedly large micromamba download.")
        # Extract one named file, never the archive's arbitrary paths.
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:bz2") as tar:
            member = tar.getmember("bin/micromamba")
            source = tar.extractfile(member)
            if source is None or member.size > 50_000_000:
                raise RuntimeError("Invalid micromamba archive.")
            MICROMAMBA.parent.mkdir(parents=True, exist_ok=True)
            MICROMAMBA.write_bytes(source.read())
        MICROMAMBA.chmod(0o755)

    env = os.environ.copy()
    # Even micromamba's environment registry and empty ~/.mamba files remain local.
    installer_home = RUNTIME / "installer-home"
    installer_home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(installer_home),
        XDG_CACHE_HOME=str(RUNTIME / "cache"),
        MAMBA_ROOT_PREFIX=str(RUNTIME / "mamba"),
    )
    if not (PREFIX / "bin" / "postgres").is_file():
        print("Installing pinned conda-forge PostgreSQL 18.7 + pgvector 0.8.6...", flush=True)
        run(
            [
                str(MICROMAMBA), "--no-rc", "create", "--yes",
                "--root-prefix", str(RUNTIME / "mamba"),
                "--prefix", str(PREFIX),
                "--file", str(PROJECT_ROOT / "environment.yml"),
                "--strict-channel-priority",
            ],
            env=env,
        )
    sharedir = run([binary("pg_config"), "--sharedir"], capture_output=True).stdout.strip()
    control = Path(sharedir) / "extension" / "vector.control"
    if not control.is_file() or "0.8." not in control.read_text(encoding="utf-8"):
        raise RuntimeError("The installed server must include pgvector 0.8.x.")
    version = run([binary("postgres"), "--version"], capture_output=True).stdout.strip()
    if "18." not in version:
        raise RuntimeError("Expected PostgreSQL 18 binaries; refusing an incompatible setup.")
    explicit = run(
        [str(MICROMAMBA), "--no-rc", "list", "--prefix", str(PREFIX), "--explicit"],
        env=env, capture_output=True,
    ).stdout
    (RUNTIME / "postgres-explicit.txt").write_text(explicit, encoding="utf-8")
    print(f"Installed: {version}; pgvector 0.8.x. Exact platform package URLs: .runtime/postgres-explicit.txt")


def private_password(path: Path) -> str:
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    path.chmod(0o600)
    return path.read_text(encoding="utf-8").strip()


def cluster_dir(settings: Settings) -> Path:
    return settings.data_dir / "postgres"


def running(settings: Settings) -> bool:
    if not (PREFIX / "bin" / "pg_ctl").is_file() or not cluster_dir(settings).is_dir():
        return False
    result = subprocess.run(
        [binary("pg_ctl"), "-D", str(cluster_dir(settings)), "status"],
        capture_output=True, text=True,
    )
    return result.returncode == 0


def admin_connection(settings: Settings, dbname: str = "postgres") -> psycopg.Connection:
    return psycopg.connect(
        host="127.0.0.1", port=settings.local_pg_port, user="postgres", dbname=dbname,
        password=(settings.data_dir / "admin-password").read_text(encoding="utf-8").strip(),
        autocommit=True, connect_timeout=5,
    )


def start(settings: Settings) -> None:
    if settings.database_url.get_secret_value().strip():
        print("Using DATABASE_URL; local PostgreSQL is not started.")
        return
    if not (PREFIX / "bin" / "pg_ctl").is_file():
        raise RuntimeError("Database binaries are not installed. Run ./run.sh setup.")
    data = cluster_dir(settings)
    version_file = data / "PG_VERSION"
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.data_dir.chmod(0o700)
    if version_file.exists():
        if version_file.read_text(encoding="utf-8").strip() != "18":
            raise RuntimeError("Existing data is not PostgreSQL 18; use pg_upgrade, never overwrite it.")
        if not all((settings.data_dir / name).is_file() for name in ("admin-password", "app-password")):
            raise RuntimeError("Existing cluster credentials are missing. Restore .data/ credentials.")
    admin_password = private_password(settings.data_dir / "admin-password")
    app_password = private_password(settings.data_dir / "app-password")
    if not version_file.exists():
        run([
            binary("initdb"), "-D", str(data), "-U", "postgres", "-E", "UTF8",
            "--auth-local=scram-sha-256", "--auth-host=scram-sha-256",
            "--pwfile", str(settings.data_dir / "admin-password"), "--no-instructions",
        ])
    if not running(settings):
        # Disable Unix sockets. No unquoted path-with-spaces can leak into pg_ctl -o.
        # TCP is loopback-only and uses SCRAM, not passwordless trust authentication.
        run([
            binary("pg_ctl"), "-D", str(data), "-l", str(settings.data_dir / "postgres.log"),
            "-o", f"-h 127.0.0.1 -p {settings.local_pg_port} -k ''", "-w", "start",
        ])
    with psycopg.connect(
        host="127.0.0.1", port=settings.local_pg_port, user="postgres", dbname="postgres",
        password=admin_password, autocommit=True, connect_timeout=5,
    ) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (LOCAL_APP_USER,)).fetchone()
        if not exists:
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
                    sql.Identifier(LOCAL_APP_USER), sql.Literal(app_password)
                )
            )
        owner = conn.execute(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (LOCAL_DATABASE,)
        ).fetchone()
        if owner and owner[0] != LOCAL_APP_USER:
            raise RuntimeError("An existing database has an unexpected owner; refusing to modify it.")
        if not owner:
            conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
                sql.Identifier(LOCAL_DATABASE), sql.Identifier(LOCAL_APP_USER)
            ))
    # vector is installed by the admin; the app itself is NOT a superuser.
    with admin_connection(settings, LOCAL_DATABASE) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    print(f"PostgreSQL ready on 127.0.0.1:{settings.local_pg_port}; database={LOCAL_DATABASE}, user={LOCAL_APP_USER}.")


def stop(settings: Settings) -> None:
    if running(settings):
        run([binary("pg_ctl"), "-D", str(cluster_dir(settings)), "-m", "fast", "-w", "stop"])
    else:
        print("The project-local PostgreSQL server is already stopped.")


def backup(settings: Settings) -> None:
    if settings.database_url.get_secret_value().strip():
        raise RuntimeError("This helper backs up the local server only; use your hosted provider's backup tools.")
    directory = settings.data_dir / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / (datetime.now(UTC).strftime("codebase-%Y%m%dT%H%M%S%fZ") + ".dump")
    env = os.environ.copy()
    env["PGPASSWORD"] = (settings.data_dir / "app-password").read_text(encoding="utf-8").strip()
    run([
        binary("pg_dump"), "-h", "127.0.0.1", "-p", str(settings.local_pg_port),
        "-U", LOCAL_APP_USER, "-d", LOCAL_DATABASE, "-Fc", "-f", str(output),
    ], env=env)
    output.chmod(0o600)
    print(f"Backup written: {output}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "start", "stop", "status", "backup"))
    args = parser.parse_args()
    settings = Settings()
    try:
        if args.action == "status":
            print(json.dumps({
                "local_server_running": running(settings), "port": settings.local_pg_port,
                "database": LOCAL_DATABASE, "data_directory": str(cluster_dir(settings)),
                "external_database_configured": bool(settings.database_url.get_secret_value().strip()),
            }, indent=2))
        else:
            {"install": install, "start": start, "stop": stop, "backup": backup}[args.action](settings)
        return 0
    except (RuntimeError, OSError, subprocess.CalledProcessError, psycopg.Error) as exc:
        # Connection exceptions can contain a DSN; do not print them or secrets.
        message = "Database connection failed; check the local server and credentials." if isinstance(exc, psycopg.Error) else str(exc)
        print(f"Setup error: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
