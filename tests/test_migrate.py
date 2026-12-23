import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from canary.migrate import MigrateSettings, migrate
from canary.policy import Decision, Policy
from canary.store import Comparison, Store

PROMOTE = Decision("promote", "quality_acceptable", 0, 0.0, 0.0, 0.0)


async def test_a_file_database_only_needs_the_tables(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'state.db').as_posix()}"
    await migrate(MigrateSettings(owner_database_url=url, initial_stable="v1"))
    store = Store(url)
    assert (await store.routing()).stable == "v1"
    await store.close()


@pytest.mark.parametrize(
    "service_url", ["", "postgresql+asyncpg://owner:other@db/x", "postgresql+asyncpg://gateway@db/x"]
)
async def test_services_may_not_share_the_owner_or_lack_a_password(service_url: str) -> None:
    settings = MigrateSettings(
        owner_database_url="postgresql+asyncpg://owner:pw@db/x",
        gateway_database_url=service_url,
        controller_database_url="postgresql+asyncpg://controller:pw@db/x",
        initial_stable="v1",
    )
    with pytest.raises(ValueError, match="own user and password"):
        await migrate(settings)


async def denied(store: Store, statement: str) -> None:
    with pytest.raises(ProgrammingError, match=r"permission denied|must be owner"):
        async with store._engine.begin() as conn:
            await conn.execute(sa.text(statement))


@pytest.mark.integration
async def test_each_service_can_only_do_its_own_job() -> None:
    owner = sa.engine.make_url(os.environ["TEST_DATABASE_URL"])
    urls = {
        name: owner.set(username=f"canary_{name}", password=f"it's-{name}").render_as_string(
            hide_password=False
        )
        for name in ("gateway", "controller")
    }
    settings = MigrateSettings(
        owner_database_url=owner.render_as_string(hide_password=False),
        gateway_database_url=urls["gateway"],
        controller_database_url=urls["controller"],
        initial_stable="v1",
    )
    await migrate(settings)
    await migrate(settings)  # every upgrade runs it again
    gateway, controller = Store(urls["gateway"]), Store(urls["controller"])
    await controller.force_stable("v1")
    rollout = await controller.start_rollout("v2", Policy())

    # The gateway can read the routing and add evidence, and nothing else.
    assert (await gateway.routing()).canary == "v2"
    await gateway.add_comparisons([Comparison(f"{rollout.id}-1", rollout.id, 0, False, 0, 1, False, False)])
    await gateway.add_losses({rollout.id: 1})
    assert await gateway.add_label(f"{rollout.id}-1", 1)
    assert not await gateway.add_label(f"{rollout.id}-1", 0)
    for forbidden in (
        gateway.beat(),
        gateway.force_stable("v2"),
        gateway.apply(rollout, PROMOTE),
        gateway.start_rollout("v3", Policy()),
    ):
        with pytest.raises(ProgrammingError, match="permission denied"):
            await forbidden
    for statement in (
        "UPDATE rollouts SET status = 'promoted'",
        "UPDATE comparisons SET canary_decision = 0",
        "UPDATE labels SET label = 1",
        "DELETE FROM labels",
        "INSERT INTO events (rollout_id, at, action, detail) VALUES ('x', 0, 'promote', '')",
    ):
        await denied(gateway, statement)

    # The controller can decide, but it cannot invent evidence.
    await denied(controller, "INSERT INTO labels VALUES ('x', 1)")
    await denied(controller, "DELETE FROM comparisons")
    evidence = await controller.evidence(rollout)
    assert (evidence.requests, evidence.lost, evidence.cells) == (1, 1, {(1, 0, 1): 1})
    await controller.beat()
    assert await controller.apply(rollout, PROMOTE)
    assert [event["action"] for event in await controller.events(rollout.id)] == ["start", "promote"]

    for service in (gateway, controller):
        await denied(service, "CREATE TABLE mine (id int)")
        await denied(service, "DROP TABLE labels")
        await service.close()
    await check_no_special_rights(settings.owner_database_url)


async def check_no_special_rights(owner_url: str) -> None:
    engine = create_async_engine(owner_url)
    query = """
        SELECT count(*) FROM pg_roles r WHERE r.rolname IN ('canary_gateway', 'canary_controller')
        AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls)
        AND NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.relowner = r.oid)
        AND NOT EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspowner = r.oid)
    """
    async with engine.connect() as conn:
        assert (await conn.execute(sa.text(query))).scalar_one() == 2
    await engine.dispose()
