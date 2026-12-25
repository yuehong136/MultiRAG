"""PostgreSQL ledger for the opt-in Run admission slice.

No relationships to deletable v1 conversations: erasing a conversation must
never erase the evidence that a request has already been used.
"""

from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.db.db_models import Base

_TIME = sa.DateTime(timezone=True)
_JSON = JSONB(none_as_null=True)
_SCHEMA = {"schema": "usr_ai"}
_TERMINALS = "('completed','failed','cancelled','interrupted')"


class RunIssuer(Base):
    """Externally provisioned authority. Missing or mismatched rows fail closed."""

    __tablename__ = "t_ai_run_issuer"
    __table_args__ = (
        sa.CheckConstraint("id = 1 AND mode IN ('open','drain','quarantine')", name="ck_run_issuer_singleton"),
        _SCHEMA,
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    generation: Mapped[str] = mapped_column(sa.String(64))
    open_day: Mapped[date] = mapped_column(sa.Date)
    mode: Mapped[str] = mapped_column(sa.String(16))
    retain_until: Mapped[datetime] = mapped_column(_TIME)


class CanvasScope(Base):
    """A private thread is also an alias for its canonical writable history."""

    __tablename__ = "t_ai_canvas_run_scopes"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "history_key", name="uq_canvas_run_history"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_canvas_run_scope"),
        sa.CheckConstraint("history_revision >= 0", name="ck_canvas_run_history_revision"),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    history_key: Mapped[str] = mapped_column(sa.String(128))
    agent_id: Mapped[str] = mapped_column(sa.String(32))
    actor_ref: Mapped[str] = mapped_column(sa.String(64))
    history_revision: Mapped[int] = mapped_column(sa.BigInteger)
    # Trusted original session or private thread, never a title or "latest".
    origin: Mapped[dict[str, Any]] = mapped_column(_JSON)
    frozen: Mapped[bool] = mapped_column(sa.Boolean, default=False)


class Run(Base):
    """The row lock serializes lifecycle CAS, event head and scope release."""

    __tablename__ = "t_ai_runs"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "scope_id"], ["usr_ai.t_ai_canvas_run_scopes.tenant_id", "usr_ai.t_ai_canvas_run_scopes.id"], name="fk_run_scope"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_run_tenant_id"),
        sa.ForeignKeyConstraint(["tenant_id", "previous_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_previous"),
        sa.CheckConstraint("version >= 1 AND last_seq >= version AND fence >= 0 AND history_revision >= 0", name="ck_run_counters"),
        sa.CheckConstraint(f"status IN ('accepted','queued','running','waiting_input','cancel_requested') OR status IN {_TERMINALS}", name="ck_run_state"),
        sa.CheckConstraint(f"(status IN {_TERMINALS}) = (terminal_at IS NOT NULL)", name="ck_run_terminal"),
        sa.CheckConstraint(
            "(cancel_at IS NULL AND cancel_cutoff IS NULL AND cancel_actor IS NULL AND cancel_reason IS NULL AND status NOT IN ('cancel_requested','cancelled')) OR "
            "(cancel_at IS NOT NULL AND cancel_cutoff IS NOT NULL AND cancel_cutoff >= cancel_at AND cancel_actor IS NOT NULL AND cancel_reason IS NOT NULL AND status IN ('cancel_requested','cancelled','completed','failed','interrupted'))",
            name="ck_run_intent",
        ),
        sa.Index("uq_run_active_scope", "tenant_id", "scope_id", unique=True, postgresql_where=sa.text("terminal_at IS NULL")),
        sa.Index("ix_run_phase", "status", "updated_at", "id"),
        # The Runs of one person with one Agent, the latest first. Its beginning also finds all Runs of an Agent.
        sa.Index("ix_run_agent", sa.text("(target ->> 'id')"), "actor_ref", "created_at", "id"),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    scope_id: Mapped[str] = mapped_column(sa.String(32))
    turn_id: Mapped[str] = mapped_column(sa.String(32))
    actor_ref: Mapped[str] = mapped_column(sa.String(64))
    history_revision: Mapped[int] = mapped_column(sa.BigInteger)
    previous_id: Mapped[str | None] = mapped_column(sa.String(32))
    target: Mapped[dict[str, Any]] = mapped_column(_JSON)
    graph_digest: Mapped[str] = mapped_column(sa.String(64))
    # Only the private bounded input and approved form projection. Never public.
    payload: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    status: Mapped[str] = mapped_column(sa.String(24))
    version: Mapped[int] = mapped_column(sa.BigInteger)
    last_seq: Mapped[int] = mapped_column(sa.BigInteger)
    fence: Mapped[int] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column(_TIME)
    updated_at: Mapped[datetime] = mapped_column(_TIME)
    started_at: Mapped[datetime | None] = mapped_column(_TIME)
    terminal_at: Mapped[datetime | None] = mapped_column(_TIME)
    cancel_at: Mapped[datetime | None] = mapped_column(_TIME)
    cancel_cutoff: Mapped[datetime | None] = mapped_column(_TIME)
    cancel_actor: Mapped[str | None] = mapped_column(sa.String(64))
    cancel_reason: Mapped[str | None] = mapped_column(sa.String(32))


class RunLease(Base):
    """Who may execute a Run and until when. Every use holds the lock of its Run."""

    __tablename__ = "t_ai_run_leases"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_lease"),
        sa.CheckConstraint("(owner IS NULL) = (until IS NULL) AND (until IS NULL OR engine IS NOT NULL) AND takeovers >= 0", name="ck_run_lease"),
        _SCHEMA,
    )

    run_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    # The source and user behind the Run, never a credential. Erased with its history.
    principal: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    # Set by the first claim. Another engine may cut the same graph into other steps.
    engine: Mapped[int | None] = mapped_column(sa.Integer)
    # For diagnosis only. The fence of the Run is what a writer has to show.
    owner: Mapped[str | None] = mapped_column(sa.String(64))
    # Not indexed. Renewals must stay cheap, and ``ix_run_phase`` already finds running Runs.
    until: Mapped[datetime | None] = mapped_column(_TIME)
    # Takeovers in a row that did not save a new step.
    takeovers: Mapped[int] = mapped_column(sa.Integer)


class RunRequest(Base):
    """Immutable ticket identity. Only one of acceptance and unused closure can win."""

    __tablename__ = "t_ai_run_requests"
    __table_args__ = (
        sa.UniqueConstraint("generation", "batch", "reservation_id", name="uq_run_reservation"),
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_receipt"),
        sa.CheckConstraint("operation IN ('message','interaction','cancel','retry')", name="ck_run_operation"),
        sa.CheckConstraint("issued_at < first_until AND first_until < replay_until AND replay_until <= retain_until", name="ck_run_windows"),
        sa.CheckConstraint(
            "(accepted_at IS NULL AND run_id IS NULL AND request_digest IS NULL) OR "
            "(accepted_at IS NOT NULL AND issued_at <= accepted_at AND accepted_at < first_until AND closed_at IS NULL AND run_id IS NOT NULL AND request_digest IS NOT NULL)",
            name="ck_run_receipt",
        ),
        sa.CheckConstraint("(sealed_key IS NULL) = (accepted_at IS NOT NULL OR closed_at IS NOT NULL)", name="ck_run_seal"),
        sa.Index("ix_run_reservation_quota", "actor_ref", "operation", "issued_at"),
        sa.Index("ix_run_reservation_expiry", "first_until", "id", postgresql_where=sa.text("closed_at IS NULL AND accepted_at IS NULL")),
        sa.Index("ix_run_request_retention", "retain_until", "id"),
        sa.Index("ix_run_request_result", "tenant_id", "run_id"),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    generation: Mapped[str] = mapped_column(sa.String(64))
    batch: Mapped[date] = mapped_column(sa.Date)
    reservation_id: Mapped[str] = mapped_column(sa.String(32))
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    actor_ref: Mapped[str] = mapped_column(sa.String(64))
    operation: Mapped[str] = mapped_column(sa.String(16))
    binding: Mapped[dict[str, Any]] = mapped_column(_JSON)
    origin_digest: Mapped[str] = mapped_column(sa.String(64))
    key_version: Mapped[str] = mapped_column(sa.String(32))
    key_fp: Mapped[str] = mapped_column(sa.String(64))
    sealed_key: Mapped[str | None] = mapped_column(sa.Text)
    canonical_version: Mapped[int] = mapped_column(sa.Integer)
    issued_at: Mapped[datetime] = mapped_column(_TIME)
    first_until: Mapped[datetime] = mapped_column(_TIME)
    replay_until: Mapped[datetime] = mapped_column(_TIME)
    retain_until: Mapped[datetime] = mapped_column(_TIME)
    hold: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    accepted_at: Mapped[datetime | None] = mapped_column(_TIME)
    closed_at: Mapped[datetime | None] = mapped_column(_TIME)
    request_digest: Mapped[str | None] = mapped_column(sa.String(64))
    run_id: Mapped[str | None] = mapped_column(sa.String(32))


class RunInteraction(Base):
    """One checkpoint per wait group. The next checkpoint records application."""

    __tablename__ = "t_ai_run_interactions"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_interaction"),
        sa.UniqueConstraint("run_id", "occurrence", "revision", name="uq_run_interaction_position"),
        sa.UniqueConstraint("submission_id", name="uq_run_interaction_submission"),
        sa.CheckConstraint("occurrence >= 1 AND revision >= 1 AND expires_at > created_at", name="ck_run_interaction_position"),
        sa.CheckConstraint("state IN ('open','submitted','cancelled','expired')", name="ck_run_interaction_state"),
        sa.CheckConstraint(
            "(state = 'submitted') = (submission_id IS NOT NULL) AND (state = 'submitted') = (submitted_at IS NOT NULL) AND (applied_at IS NULL OR submitted_at IS NOT NULL)",
            name="ck_run_interaction_result",
        ),
        sa.Index("uq_run_open_interaction", "run_id", unique=True, postgresql_where=sa.text("state = 'open'")),
        sa.Index("ix_run_interaction_expiry", "expires_at", "id", postgresql_where=sa.text("state = 'open'")),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    run_id: Mapped[str] = mapped_column(sa.String(32))
    occurrence: Mapped[int] = mapped_column(sa.Integer)
    revision: Mapped[int] = mapped_column(sa.Integer)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(_JSON)
    checkpoint_digest: Mapped[str] = mapped_column(sa.String(64))
    state: Mapped[str] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column(_TIME)
    expires_at: Mapped[datetime] = mapped_column(_TIME)
    submission_id: Mapped[str | None] = mapped_column(sa.String(32))
    response: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    submitted_at: Mapped[datetime | None] = mapped_column(_TIME)
    applied_at: Mapped[datetime | None] = mapped_column(_TIME)


class RunProgress(Base):
    """The last committed step. Its text is private and never part of an event."""

    __tablename__ = "t_ai_run_progress"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_progress"),
        sa.UniqueConstraint("run_id", "step", name="uq_run_progress_step"),
        sa.CheckConstraint("step >= 0 AND event_seq >= 1 AND (step = 0) = (document IS NULL) AND (document IS NULL) = (digest IS NULL)", name="ck_run_progress_step"),
        _SCHEMA,
    )

    run_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    step: Mapped[int] = mapped_column(sa.BigInteger)
    graph_digest: Mapped[str] = mapped_column(sa.String(64))
    # JSONB would reorder fields and turn 1e+22 into an integer.
    document: Mapped[str | None] = mapped_column(sa.Text)
    digest: Mapped[str | None] = mapped_column(sa.String(64))
    submission_id: Mapped[str | None] = mapped_column(sa.String(32))
    event_seq: Mapped[int] = mapped_column(sa.BigInteger)
    saved_at: Mapped[datetime] = mapped_column(_TIME)


class RunNodeResult(Base):
    """A finished node of the current step only. The key to its step stops a late write."""

    __tablename__ = "t_ai_run_node_results"
    __table_args__ = (
        sa.ForeignKeyConstraint(["run_id", "step"], ["usr_ai.t_ai_run_progress.run_id", "usr_ai.t_ai_run_progress.step"], name="fk_run_node_result"),
        _SCHEMA,
    )

    run_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    step: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    node_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    document: Mapped[str] = mapped_column(sa.Text)
    digest: Mapped[str] = mapped_column(sa.String(64))
    saved_at: Mapped[datetime] = mapped_column(_TIME)


class RunTurn(Base):
    """One reply of a model, word for word, saved before any of its calls started."""

    __tablename__ = "t_ai_run_turns"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_turn"),
        sa.CheckConstraint("step >= 1 AND turn >= 0", name="ck_run_turn_position"),
        _SCHEMA,
    )

    run_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    step: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    node_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    turn: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    document: Mapped[str] = mapped_column(sa.Text)
    digest: Mapped[str] = mapped_column(sa.String(64))
    saved_at: Mapped[datetime] = mapped_column(_TIME)


class RunCommand(Base):
    """One external action. The issuer alone may ever send it. No arguments, only their digest."""

    __tablename__ = "t_ai_run_commands"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_command"),
        sa.CheckConstraint("state IN ('open','applied','not_applied','withdrawn','unknown','conflict')", name="ck_run_command_state"),
        sa.CheckConstraint("(state = 'open') = (settled_at IS NULL)", name="ck_run_command_settled"),
        # Across tenants, because the account behind a tool does not know them.
        sa.Index("uq_run_command_key", "account_ref", "operation", "business_key", unique=True, postgresql_where=sa.text("state NOT IN ('not_applied','withdrawn')")),
        sa.Index("ix_run_command_run", "run_id"),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    run_id: Mapped[str] = mapped_column(sa.String(32))
    account_ref: Mapped[str] = mapped_column(sa.String(128))
    operation: Mapped[str] = mapped_column(sa.String(128))
    business_key: Mapped[str] = mapped_column(sa.String(64))
    args_digest: Mapped[str] = mapped_column(sa.String(64))
    policy_revision: Mapped[str] = mapped_column(sa.String(64))
    approval_ref: Mapped[str | None] = mapped_column(sa.String(64))
    state: Mapped[str] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column(_TIME)
    settled_at: Mapped[datetime | None] = mapped_column(_TIME)


class RunToolCall(Base):
    """One call of a saved turn. ``tool`` is empty when the model named one that does not exist."""

    __tablename__ = "t_ai_run_tool_calls"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_tool_call"),
        sa.ForeignKeyConstraint(["command_id"], ["usr_ai.t_ai_run_commands.id"], name="fk_run_tool_call_command"),
        sa.CheckConstraint("slot >= 0 AND (command_id IS NULL) = (role IS NULL) AND (role IS NULL OR role IN ('issuer','observer'))", name="ck_run_tool_call_role"),
        sa.CheckConstraint("(document IS NULL) = (digest IS NULL) AND (document IS NULL OR saved_at IS NOT NULL)", name="ck_run_tool_call_result"),
        sa.Index("ix_run_tool_call_command", "command_id", postgresql_where=sa.text("command_id IS NOT NULL")),
        _SCHEMA,
    )

    run_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    step: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    node_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    turn: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    slot: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    tool: Mapped[str | None] = mapped_column(sa.Text)
    args_digest: Mapped[str] = mapped_column(sa.String(64))
    command_id: Mapped[str | None] = mapped_column(sa.String(32))
    role: Mapped[str | None] = mapped_column(sa.String(16))
    # The result as the model reads it. Erased with the history.
    document: Mapped[str | None] = mapped_column(sa.Text)
    digest: Mapped[str | None] = mapped_column(sa.String(64))
    saved_at: Mapped[datetime | None] = mapped_column(_TIME)


class RunPermit(Base):
    """The only leave to send a command. There is never a second one, whatever became of the first."""

    __tablename__ = "t_ai_run_permits"
    __table_args__ = (
        sa.ForeignKeyConstraint(["command_id"], ["usr_ai.t_ai_run_commands.id"], name="fk_run_permit_command"),
        sa.UniqueConstraint("command_id", name="uq_run_permit_command"),
        sa.CheckConstraint("fence > 0 AND send_before > issued_at", name="ck_run_permit"),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    command_id: Mapped[str] = mapped_column(sa.String(32))
    fence: Mapped[int] = mapped_column(sa.BigInteger)
    args_digest: Mapped[str] = mapped_column(sa.String(64))
    policy_revision: Mapped[str] = mapped_column(sa.String(64))
    approval_ref: Mapped[str | None] = mapped_column(sa.String(64))
    issued_at: Mapped[datetime] = mapped_column(_TIME)
    send_before: Mapped[datetime] = mapped_column(_TIME)


class RunSend(Base):
    """Written before each request leaves. More than one only where the receiver applies a key once."""

    __tablename__ = "t_ai_run_sends"
    __table_args__ = (
        sa.ForeignKeyConstraint(["permit_id"], ["usr_ai.t_ai_run_permits.id"], name="fk_run_send_permit"),
        sa.CheckConstraint("attempt BETWEEN 1 AND 3 AND fence > 0", name="ck_run_send_attempt"),
        sa.CheckConstraint("(outcome IS NULL) = (ended_at IS NULL) AND (outcome IS NULL OR outcome IN ('applied','refused','not_sent','unknown'))", name="ck_run_send_outcome"),
        _SCHEMA,
    )

    permit_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    attempt: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    fence: Mapped[int] = mapped_column(sa.BigInteger)
    started_at: Mapped[datetime] = mapped_column(_TIME)
    ended_at: Mapped[datetime | None] = mapped_column(_TIME)
    outcome: Mapped[str | None] = mapped_column(sa.String(16))


class RunReceipt(Base):
    """What the receiver said about a command. Only ever added, also after the Run has ended."""

    __tablename__ = "t_ai_run_receipts"
    __table_args__ = (
        sa.ForeignKeyConstraint(["command_id"], ["usr_ai.t_ai_run_commands.id"], name="fk_run_receipt_command"),
        sa.CheckConstraint("source IN ('response','lookup') AND verdict IN ('applied','not_applied')", name="ck_run_receipt_verdict"),
        _SCHEMA,
    )

    command_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    source: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    proof_digest: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    verdict: Mapped[str] = mapped_column(sa.String(16))
    reference: Mapped[str | None] = mapped_column(sa.String(256))
    observed_at: Mapped[datetime] = mapped_column(_TIME)


class RunEvent(Base):
    __tablename__ = "t_ai_run_events"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["usr_ai.t_ai_runs.tenant_id", "usr_ai.t_ai_runs.id"], name="fk_run_event"),
        sa.UniqueConstraint("run_id", "seq", name="uq_run_event_sequence"),
        sa.CheckConstraint("seq > 0", name="ck_run_event_sequence"),
        sa.Index("uq_run_terminal_event", "run_id", unique=True, postgresql_where=sa.text("kind IN ('run.completed','run.failed','run.cancelled','run.interrupted')")),
        sa.Index("uq_run_cancel_event", "run_id", unique=True, postgresql_where=sa.text("kind = 'run.cancel_requested'")),
        _SCHEMA,
    )

    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(32))
    run_id: Mapped[str] = mapped_column(sa.String(32))
    seq: Mapped[int] = mapped_column(sa.BigInteger)
    kind: Mapped[str] = mapped_column(sa.String(48))
    created_at: Mapped[datetime] = mapped_column(_TIME)
    data: Mapped[dict[str, Any]] = mapped_column(_JSON)


class RunOutbox(Base):
    __tablename__ = "t_ai_run_outbox"
    __table_args__ = (
        sa.CheckConstraint("topic IN ('event','ready')", name="ck_run_outbox_topic"),
        sa.Index("ix_run_outbox_pending", "next_at", "event_id", postgresql_where=sa.text("published_at IS NULL")),
        _SCHEMA,
    )

    event_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_run_events.id", name="fk_run_notification"), primary_key=True)
    topic: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    next_at: Mapped[datetime] = mapped_column(_TIME)
    published_at: Mapped[datetime | None] = mapped_column(_TIME)
