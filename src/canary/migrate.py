"""Creates the tables and gives each service its own database user with only the rights it needs.

Runs once per install or upgrade, as the owner of the tables: python -m canary.migrate
The services never get the owner's password.
"""

import asyncio
import logging

import sqlalchemy as sa
from pydantic_settings import BaseSettings
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from canary.store import DATABASE_ERRORS, Store
from canary.web import setup_logging

log = logging.getLogger("migrate")

ATTEMPTS = 30
RIGHTS = {
    "gateway": (
        "SELECT ON platform, rollouts",
        "INSERT ON comparisons, losses, labels",
        "USAGE ON SEQUENCE comparisons_seq_seq, losses_seq_seq",
    ),
    "controller": (
        "SELECT ON platform, rollouts, events, comparisons, losses, labels",
        "UPDATE ON platform, rollouts",
        "INSERT ON rollouts, events",
        "USAGE ON SEQUENCE events_seq_seq",
    ),
}


class MigrateSettings(BaseSettings):
    owner_database_url: str
    initial_stable: str
    gateway_database_url: str = ""  # required for PostgreSQL; a SQLite file has no users
    controller_database_url: str = ""


def service_users(settings: MigrateSettings) -> dict[str, tuple[str, str]]:
    owner = sa.engine.make_url(settings.owner_database_url).username
    urls = {"gateway": settings.gateway_database_url, "controller": settings.controller_database_url}
    users: dict[str, tuple[str, str]] = {}
    taken = {owner}
    for service, text in urls.items():
        url = sa.engine.make_url(text) if text else None
        if url is None or not url.username or not url.password or url.username in taken:
            raise ValueError(f"the {service} needs its own user and password in its database URL")
        taken.add(url.username)
        users[service] = (url.username, url.password)
    return users


async def _run(conn: AsyncConnection, template: str, *values: str) -> None:
    """Statements about users take no parameters, so PostgreSQL itself quotes the values first."""
    names = [f"v{number}" for number in range(len(values))]
    slots = "".join(f", CAST(:{name} AS text)" for name in names)
    query = sa.text(f"SELECT format(CAST(:template AS text){slots})")
    parameters = {"template": template, **dict(zip(names, values, strict=True))}
    await conn.exec_driver_sql((await conn.execute(query, parameters)).scalar_one())


async def grant(conn: AsyncConnection, service: str, user: str, password: str) -> None:
    query = sa.text("SELECT rolsuper FROM pg_roles WHERE rolname = :user")
    is_superuser = (await conn.execute(query, {"user": user})).scalar_one_or_none()
    if is_superuser:
        raise ValueError(f"the {service} may not use a superuser")
    verb = "CREATE" if is_superuser is None else "ALTER"
    await _run(conn, f"{verb} ROLE %I LOGIN PASSWORD %L", user, password)
    for kind in ("TABLES", "SEQUENCES"):
        await _run(conn, f"REVOKE ALL ON ALL {kind} IN SCHEMA public FROM %I", user)
    for right in RIGHTS[service]:
        await _run(conn, f"GRANT {right} TO %I", user)


async def migrate(settings: MigrateSettings) -> None:
    is_postgres = settings.owner_database_url.startswith("postgresql")
    users = service_users(settings) if is_postgres else {}
    store = Store(settings.owner_database_url)
    await store.create_schema(settings.initial_stable)
    await store.close()
    if not users:
        return
    engine = create_async_engine(settings.owner_database_url)
    async with engine.begin() as conn:
        for service, (user, password) in users.items():
            await grant(conn, service, user, password)
    await engine.dispose()


async def main() -> None:
    setup_logging()
    settings = MigrateSettings()
    for attempt in range(1, ATTEMPTS + 1):
        try:
            await migrate(settings)
            log.info("database is ready")
            return
        except DATABASE_ERRORS as error:
            if attempt == ATTEMPTS:
                raise
            log.warning("waiting for the database", extra={"fields": {"error": type(error).__name__}})
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
