"""Shared state in SQL: which version serves, the running rollout, and the evidence about it.

Every change to a release first takes the single `platform` row (see `_lock`), so two controllers or an
operator cannot interleave.
"""

import json
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from canary.policy import Decision, Evidence, Policy

metadata = sa.MetaData()
Sequence64 = sa.BigInteger().with_variant(sa.Integer, "sqlite")

platform = sa.Table(
    "platform",
    metadata,
    sa.Column("id", sa.Integer, sa.CheckConstraint("id = 1"), primary_key=True, autoincrement=False),
    sa.Column("stable_version", sa.String(64), nullable=False),
    sa.Column("heartbeat", sa.BigInteger, nullable=False, default=0),
)
rollouts = sa.Table(
    "rollouts",
    metadata,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("stable_version", sa.String(64), nullable=False),
    sa.Column("canary_version", sa.String(64), nullable=False),
    sa.Column("policy", sa.Text, nullable=False),
    sa.Column("stage", sa.Integer, nullable=False, default=0),
    sa.Column("status", sa.String(16), nullable=False, default="running"),
    sa.Column("reason", sa.String(32), nullable=False, default=""),
    sa.Column("started_at", sa.Double, nullable=False),
)
RUNNING = rollouts.c.status == "running"
sa.Index(
    "one_running_rollout", rollouts.c.status, unique=True, postgresql_where=RUNNING, sqlite_where=RUNNING
)
events = sa.Table(
    "events",
    metadata,
    sa.Column("seq", Sequence64, primary_key=True),
    sa.Column("rollout_id", sa.ForeignKey("rollouts.id"), nullable=False, index=True),
    sa.Column("at", sa.Double, nullable=False),
    sa.Column("action", sa.String(16), nullable=False),
    sa.Column("detail", sa.Text, nullable=False),
)
comparisons = sa.Table(
    "comparisons",
    metadata,
    sa.Column("seq", Sequence64, primary_key=True),
    sa.Column("prediction_id", sa.String(64), nullable=False, unique=True),
    sa.Column("rollout_id", sa.ForeignKey("rollouts.id"), nullable=False),
    sa.Column("stage", sa.Integer, nullable=False),
    sa.Column("served_canary", sa.Boolean, nullable=False),
    sa.Column("stable_decision", sa.Integer),  # NULL = the model failed to answer
    sa.Column("canary_decision", sa.Integer),
    sa.Column("stable_slow", sa.Boolean, nullable=False),
    sa.Column("canary_slow", sa.Boolean, nullable=False),
    sa.Index("comparisons_by_rollout", "rollout_id", "seq"),
)
labels = sa.Table(
    "labels",
    metadata,
    sa.Column("prediction_id", sa.String(64), primary_key=True),
    sa.Column("label", sa.Integer, sa.CheckConstraint("label IN (0, 1)"), nullable=False),
)
losses = sa.Table(
    "losses",
    metadata,
    sa.Column("seq", Sequence64, primary_key=True),
    sa.Column("rollout_id", sa.ForeignKey("rollouts.id"), nullable=False, index=True),
    sa.Column("lost", sa.Integer, nullable=False),
)


DATABASE_ERRORS = (SQLAlchemyError, OSError)  # asyncpg reports a refused connection as OSError


class RolloutConflict(Exception):
    pass


@dataclass(frozen=True)
class Comparison:
    prediction_id: str
    rollout_id: str
    stage: int
    served_canary: bool
    stable_decision: int | None
    canary_decision: int | None
    stable_slow: bool
    canary_slow: bool


@dataclass(frozen=True)
class Rollout:
    id: str
    stable_version: str
    canary_version: str
    policy: Policy
    stage: int
    status: str
    reason: str
    started_at: float

    @property
    def weight(self) -> int:
        return self.policy.stages[self.stage] if self.status == "running" else 0


@dataclass(frozen=True)
class Routing:
    stable: str
    heartbeat: int
    rollout: Rollout | None

    @property
    def canary(self) -> str | None:
        return self.rollout.canary_version if self.rollout else None

    @property
    def weight(self) -> int:
        return self.rollout.weight if self.rollout else 0


def _rollout(row: sa.Row[Any]) -> Rollout:
    fields: dict[str, Any] = dict(row._mapping)
    fields["policy"] = Policy.model_validate_json(fields["policy"])
    return Rollout(**fields)


async def _lock(conn: AsyncConnection) -> None:
    await conn.execute(platform.update().values(id=1))


async def _log(conn: AsyncConnection, rollout_id: str, action: str, detail: dict[str, Any]) -> None:
    await conn.execute(
        events.insert().values(
            rollout_id=rollout_id, at=time.time(), action=action, detail=json.dumps(detail)
        )
    )


class Store:
    def __init__(self, database_url: str) -> None:
        is_postgres = database_url.startswith("postgresql")
        timeouts = {"timeout": 5, "command_timeout": 5} if is_postgres else {}
        self._engine = create_async_engine(database_url, pool_pre_ping=True, connect_args=timeouts)
        dialect: Any = postgresql if is_postgres else sqlite
        self._insert = dialect.insert

    async def close(self) -> None:
        await self._engine.dispose()

    async def create_schema(self, initial_stable: str) -> None:
        # ponytail: create_all is enough for one schema version; add Alembic with the first column change.
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            first = self._insert(platform).values(id=1, stable_version=initial_stable)
            await conn.execute(first.on_conflict_do_nothing())

    async def beat(self) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(platform.update().values(heartbeat=platform.c.heartbeat + 1))

    async def routing(self) -> Routing:
        async with self._engine.connect() as conn:
            current = (await conn.execute(platform.select())).one()
            row = (await conn.execute(rollouts.select().where(RUNNING))).one_or_none()
        # A promotion between the two reads can only pair the old stable with "no rollout" for one poll.
        return Routing(current.stable_version, current.heartbeat, _rollout(row) if row else None)

    async def start_rollout(self, canary: str, policy: Policy) -> Rollout:
        rollout_id = uuid.uuid4().hex
        try:
            async with self._engine.begin() as conn:
                await _lock(conn)
                stable = (await conn.execute(sa.select(platform.c.stable_version))).scalar_one()
                if stable == canary:
                    raise RolloutConflict(f"{canary} is already stable")
                await conn.execute(
                    rollouts.insert().values(
                        id=rollout_id,
                        stable_version=stable,
                        canary_version=canary,
                        policy=policy.model_dump_json(),
                        started_at=time.time(),
                    )
                )
                await _log(conn, rollout_id, "start", {"weight": policy.stages[0]})
        except IntegrityError as error:
            raise RolloutConflict("another rollout is running") from error
        return await self.get(rollout_id)

    async def get(self, rollout_id: str) -> Rollout:
        async with self._engine.connect() as conn:
            row = (await conn.execute(rollouts.select().where(rollouts.c.id == rollout_id))).one_or_none()
        if row is None:
            raise KeyError(rollout_id)
        return _rollout(row)

    async def events(self, rollout_id: str) -> list[dict[str, Any]]:
        query = events.select().where(events.c.rollout_id == rollout_id).order_by(events.c.seq)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [{"at": row.at, "action": row.action, **json.loads(row.detail)} for row in rows]

    async def apply(self, rollout: Rollout, decision: Decision) -> bool:
        """Carry out a decision, unless the rollout changed since it was read. Returns whether it happened."""
        outcomes: dict[str, dict[str, Any]] = {
            "advance": {"stage": rollout.stage + 1},
            "promote": {"status": "promoted", "reason": decision.reason},
            "rollback": {"status": "rolled_back", "reason": decision.reason},
        }
        same_view = (rollouts.c.id == rollout.id) & RUNNING & (rollouts.c.stage == rollout.stage)
        async with self._engine.begin() as conn:
            await _lock(conn)
            result = await conn.execute(rollouts.update().where(same_view).values(outcomes[decision.action]))
            if result.rowcount != 1:
                return False
            if decision.action == "promote":
                await conn.execute(platform.update().values(stable_version=rollout.canary_version))
            await _log(conn, rollout.id, decision.action, asdict(decision) | {"stage": rollout.stage})
        return True

    async def force_stable(self, version: str) -> None:
        """Operator override: end any rollout and send everyone to `version`."""
        async with self._engine.begin() as conn:
            await _lock(conn)
            running = (await conn.execute(sa.select(rollouts.c.id).where(RUNNING))).scalar_one_or_none()
            if running:
                ended = {"status": "rolled_back", "reason": "operator"}
                await conn.execute(rollouts.update().where(rollouts.c.id == running).values(ended))
                await _log(conn, running, "rollback", {"reason": "operator"})
            await conn.execute(platform.update().values(stable_version=version))

    async def add_comparisons(self, rows: Sequence[Comparison]) -> None:
        # inline(): do not ask for the new row number back, because the gateway may not read this table.
        query = self._insert(comparisons).on_conflict_do_nothing().inline()
        async with self._engine.begin() as conn:
            await conn.execute(query, [asdict(row) for row in rows])

    async def add_losses(self, lost: Mapping[str, int]) -> None:
        """How many comparisons were dropped, per rollout. A repeat after an error can only count too many."""
        async with self._engine.begin() as conn:
            rows = [{"rollout_id": rollout_id, "lost": count} for rollout_id, count in lost.items()]
            await conn.execute(losses.insert().inline(), rows)

    async def add_label(self, prediction_id: str, label: int) -> bool:
        """The first label wins. Returns False for a repeat."""
        query = self._insert(labels).values(prediction_id=prediction_id, label=label)
        async with self._engine.begin() as conn:
            result = await conn.execute(query.on_conflict_do_nothing())
        return bool(result.rowcount)

    async def evidence(self, rollout: Rollout) -> Evidence:
        table = comparisons.c
        mine = table.rollout_id == rollout.id
        in_this_stage = sa.func.count().filter(table.stage == rollout.stage)
        cells = (
            sa.select(
                labels.c.label, table.stable_decision, table.canary_decision, sa.func.count(), in_this_stage
            )
            .join(labels, labels.c.prediction_id == table.prediction_id)
            .where(mine, table.stable_decision.is_not(None), table.canary_decision.is_not(None))
            .group_by(labels.c.label, table.stable_decision, table.canary_decision)
        )
        in_stage = [table.stage == rollout.stage]
        if rollout.weight:
            in_stage.append(table.served_canary)
        stable_failed, canary_failed = table.stable_decision.is_(None), table.canary_decision.is_(None)
        totals = sa.select(
            sa.func.count(),
            sa.func.count().filter(canary_failed & ~stable_failed),
            sa.func.count().filter(stable_failed & ~canary_failed),
            sa.func.count().filter(*in_stage),
        ).where(mine)
        lost = sa.select(sa.func.coalesce(sa.func.sum(losses.c.lost), 0)).where(
            losses.c.rollout_id == rollout.id
        )
        window = comparisons.select().where(mine).order_by(table.seq.desc())
        policy = rollout.policy
        latest = window.limit(max(policy.error_window, policy.latency_window))
        async with self._engine.connect() as conn:
            cell_rows = (await conn.execute(cells)).all()
            requests, canary_only, stable_only, stage_samples = (await conn.execute(totals)).one()
            lost_count = (await conn.execute(lost)).scalar_one()
            recent = (await conn.execute(latest)).all()
        return Evidence(
            cells={(row[0], row[1], row[2]): row[3] for row in cell_rows},
            requests=requests,
            canary_only_failed=canary_only,
            stable_only_failed=stable_only,
            lost=lost_count,
            stage_samples=stage_samples,
            stage_labels=sum(row[4] for row in cell_rows),
            excess_errors=sum(
                (r.canary_decision is None) - (r.stable_decision is None)
                for r in recent[: policy.error_window]
            ),
            excess_slow=sum(r.canary_slow - r.stable_slow for r in recent[: policy.latency_window]),
            age_s=time.time() - rollout.started_at,
        )
