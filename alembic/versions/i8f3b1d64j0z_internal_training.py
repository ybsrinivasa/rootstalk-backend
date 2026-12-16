"""Internal Training — sessions, students, workspace client flavour.

Revision ID: i8f3b1d64j0z
Revises: f3x9t1u04d6w
Create Date: 2026-12-16

Powers the Internal Training feature (spec v0.3 2026-12-16). Lets a
Client's active CA create short-lived (≤3 days) in-person training
sessions for their own field team on the PWA — all in production
infra with full data isolation from live traffic.

## Architecture (mirrors the Coaching Sandbox pattern)

Each TrainingSession, when started, spawns a workspace Client:
  - is_internal_training = true
  - parent_client_id      = real Client (the CA's own Client)
  - parent_training_session_id = owning TrainingSession
All trainee activity (subscriptions, payment requests, orders,
advisories, feedback) foreign-keys to this workspace Client. The
existing v_real_clients VIEW is extended to filter out
is_internal_training=true rows — so every read path that already
goes through the view auto-ignores training data with no code
changes.

Auto-close sweep (nightly Celery beat, lands in a follow-up commit)
sets session status=ENDED and DELETEs the workspace Client; FK
CASCADE on tagged tables wipes every subscription/order/etc.
Training_sessions + training_students rows survive for audit.

## Design decisions locked with YB 2026-12-16

- Sessions last ≤ 3 days (ends_at <= starts_at + 3d), hard cap
  enforced by CHECK constraint.
- ENDED is terminal: no reopening a closed session.
- Trainee roles are stored on training_students.assigned_roles
  (text[]), NOT user_roles. Reason: user_roles has
  UNIQUE(user_id, role_type) + no client scope, so can't express
  "DEALER in session X, FACILITATOR in real Client Y."
- FARMER role is implicit on every trainee — not stored.
- Trainees can be new +913xxx spare-range users OR existing real
  users (facilitator-as-trainee case). is_existing_user flag
  distinguishes for the sweep's deactivation step.
- Same phone can be a TrainingStudent in multiple sessions over
  time (unique on session_id + user_id, not just user_id).

## Shape invariant

Fourth client flavour added to chk_client_shape. Shapes now:
  Real client:         is_training=false, is_coaching=false, is_internal_training=false, parents NULL
  Training child:      is_training=true, others false, parent_client_id set
  Coaching workspace:  is_coaching=true, others false, parent_client_id + parent_session_id set
  Internal-training ws: is_internal_training=true, others false, parent_client_id + parent_training_session_id set

## Not in this migration

- Dashboard sweep for per-row training_session_id filters (none
  needed — v_real_clients view handles isolation)
- Celery beat schedule entry for auto-close (lands separately once
  Muniraj OKs the task code)
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "i8f3b1d64j0z"
down_revision: Union[str, Sequence[str], None] = "f3x9t1u04d6w"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── New columns on `clients` ──────────────────────────────────────────
    # internal_training_enabled is a SA-toggled feature flag on the REAL
    # client. is_internal_training identifies a workspace client created
    # per training session.
    op.add_column(
        "clients",
        sa.Column(
            "internal_training_enabled", sa.Boolean(),
            server_default=sa.text("false"), nullable=False,
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "is_internal_training", sa.Boolean(),
            server_default=sa.text("false"), nullable=False,
        ),
    )
    # Workspace clients point back to their owning training session.
    # FK added AFTER training_sessions table exists.
    op.add_column(
        "clients",
        sa.Column(
            "parent_training_session_id", sa.String(length=36), nullable=True,
        ),
    )

    # ── training_sessions table ──────────────────────────────────────────
    op.create_table(
        "training_sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "real_client_id", sa.String(length=36),
            sa.ForeignKey("clients.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        # workspace_client_id is nullable: null in DRAFT, set at START,
        # set back to null when the auto-close sweep deletes the client
        # (preserves the audit row without a dangling FK).
        sa.Column(
            "workspace_client_id", sa.String(length=36),
            sa.ForeignKey("clients.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("crop_cosh_id", sa.String(length=36), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        # DRAFT / ACTIVE / ENDED. ENDED is terminal.
        sa.Column("status", sa.String(length=20), nullable=False, server_default="DRAFT"),
        sa.Column(
            "created_by_user_id", sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.text("now()"), nullable=False,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'ACTIVE', 'ENDED')",
            name="chk_training_session_status",
        ),
        # Hard cap: session can't exceed 3 days. Enforced at DB level
        # so a CA fiddling with the UI can't bypass it.
        sa.CheckConstraint(
            "ends_at <= starts_at + interval '3 days'",
            name="chk_training_session_max_3_days",
        ),
        # Status-shape invariant: DRAFT has no workspace; ACTIVE has
        # workspace + starts_at set; ENDED can have workspace NULL
        # (after sweep deletes it) or still set (if sweep hasn't run
        # yet — brief window).
        sa.CheckConstraint(
            "(status = 'DRAFT'  AND workspace_client_id IS NULL) "
            "OR status IN ('ACTIVE', 'ENDED')",
            name="chk_training_session_status_shape",
        ),
        sa.CheckConstraint(
            "starts_at < ends_at",
            name="chk_training_session_starts_before_ends",
        ),
    )
    op.create_index(
        "ix_training_sessions_real_client_id",
        "training_sessions", ["real_client_id"],
    )
    op.create_index(
        "ix_training_sessions_status",
        "training_sessions", ["status"],
    )
    op.create_index(
        "uq_training_sessions_workspace_client_id",
        "training_sessions", ["workspace_client_id"],
        unique=True,
        postgresql_where=sa.text("workspace_client_id IS NOT NULL"),
    )

    # ── training_students table ──────────────────────────────────────────
    op.create_table(
        "training_students",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "training_session_id", sa.String(length=36),
            sa.ForeignKey("training_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id", sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        # Postgres text array for session-scoped roles. FARMER is
        # implicit and NEVER appears here. Subset of {FACILITATOR,
        # DEALER, FARM_PUNDIT}. Validated at the app layer.
        sa.Column(
            "assigned_roles", sa.ARRAY(sa.Text()),
            nullable=False, server_default="{}",
        ),
        sa.Column(
            "is_existing_user", sa.Boolean(),
            nullable=False, server_default=sa.text("false"),
        ),
        sa.Column(
            "joined_at", sa.DateTime(timezone=True),
            server_default=sa.text("now()"), nullable=False,
        ),
        # Same user can be in multiple sessions over time (confirmed
        # with YB 2026-12-16) but not twice in the same session.
        sa.UniqueConstraint(
            "training_session_id", "user_id",
            name="uq_training_students_session_user",
        ),
    )
    op.create_index(
        "ix_training_students_session_id",
        "training_students", ["training_session_id"],
    )
    op.create_index(
        "ix_training_students_user_id",
        "training_students", ["user_id"],
    )

    # ── FK clients.parent_training_session_id → training_sessions.id ─────
    # Added now that training_sessions exists. RESTRICT: can't delete
    # a training_session while a client still references it (training
    # sessions are never deleted anyway — preserved for audit).
    op.create_foreign_key(
        "fk_clients_parent_training_session_id",
        "clients", "training_sessions",
        ["parent_training_session_id"], ["id"],
        ondelete="RESTRICT",
    )

    # ── Reshape chk_client_shape to include the 4th flavour ──────────────
    # The current shape (per migration t2q7l5n18s4j) has three forms:
    # real, training-child, coaching-workspace. We add a fourth: the
    # internal-training workspace. All existing shapes gain the new
    # fields in their NULL predicate so this flavour is exclusive.
    op.drop_constraint("chk_client_shape", "clients", type_="check")
    op.create_check_constraint(
        "chk_client_shape",
        "clients",
        # Real client — no flavour fields set.
        "(is_training = false AND is_coaching = false "
        "  AND is_internal_training = false "
        "  AND parent_client_id IS NULL "
        "  AND parent_session_id IS NULL "
        "  AND parent_training_session_id IS NULL) "
        "OR "
        # Training child (the old Training Sandbox feature, now renamed
        # to "Farmer Training Sandbox" in UI copy).
        "(is_training = true AND is_coaching = false "
        "  AND is_internal_training = false "
        "  AND parent_client_id IS NOT NULL "
        "  AND parent_session_id IS NULL "
        "  AND parent_training_session_id IS NULL) "
        "OR "
        # Coaching workspace.
        "(is_training = false AND is_coaching = true "
        "  AND is_internal_training = false "
        "  AND parent_client_id IS NOT NULL "
        "  AND parent_session_id IS NOT NULL "
        "  AND parent_training_session_id IS NULL) "
        "OR "
        # Internal Training workspace — NEW this migration.
        "(is_training = false AND is_coaching = false "
        "  AND is_internal_training = true "
        "  AND parent_client_id IS NOT NULL "
        "  AND parent_session_id IS NULL "
        "  AND parent_training_session_id IS NOT NULL)",
    )

    # ── Extend v_real_clients view to hide internal-training workspaces ──
    # This is THE data isolation mechanism. Every existing read path
    # that goes through v_real_clients now auto-excludes training data
    # without any code change.
    op.execute("DROP VIEW IF EXISTS v_real_clients")
    op.execute(
        "CREATE VIEW v_real_clients AS "
        "SELECT * FROM clients "
        "WHERE is_training = false "
        "  AND is_coaching = false "
        "  AND is_internal_training = false"
    )

    op.create_index(
        "ix_clients_is_internal_training",
        "clients", ["is_internal_training"],
        postgresql_where=sa.text("is_internal_training = true"),
    )

    # Helpful index for the SA oversight page (list all workspace
    # clients across all real clients, filtered by training activity).
    op.create_index(
        "ix_clients_parent_training_session_id",
        "clients", ["parent_training_session_id"],
        postgresql_where=sa.text("parent_training_session_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_clients_parent_training_session_id", table_name="clients",
    )
    op.drop_index(
        "ix_clients_is_internal_training", table_name="clients",
    )

    # Restore v_real_clients to the two-field version from e7b1c4a09d52.
    op.execute("DROP VIEW IF EXISTS v_real_clients")
    op.execute(
        "CREATE VIEW v_real_clients AS "
        "SELECT * FROM clients "
        "WHERE is_training = false AND is_coaching = false"
    )

    # Restore the three-shape chk_client_shape from migration
    # t2q7l5n18s4j. This is the current shape pre-migration.
    op.drop_constraint("chk_client_shape", "clients", type_="check")
    op.create_check_constraint(
        "chk_client_shape",
        "clients",
        "(is_training = false AND is_coaching = false "
        "  AND parent_client_id IS NULL "
        "  AND parent_session_id IS NULL) "
        "OR "
        "(is_training = true AND is_coaching = false "
        "  AND parent_client_id IS NOT NULL "
        "  AND parent_session_id IS NULL) "
        "OR "
        "(is_training = false AND is_coaching = true "
        "  AND parent_client_id IS NOT NULL "
        "  AND parent_session_id IS NOT NULL)",
    )

    op.drop_constraint(
        "fk_clients_parent_training_session_id",
        "clients", type_="foreignkey",
    )

    op.drop_index(
        "ix_training_students_user_id", table_name="training_students",
    )
    op.drop_index(
        "ix_training_students_session_id", table_name="training_students",
    )
    op.drop_table("training_students")

    op.drop_index(
        "uq_training_sessions_workspace_client_id",
        table_name="training_sessions",
    )
    op.drop_index(
        "ix_training_sessions_status", table_name="training_sessions",
    )
    op.drop_index(
        "ix_training_sessions_real_client_id",
        table_name="training_sessions",
    )
    op.drop_table("training_sessions")

    op.drop_column("clients", "parent_training_session_id")
    op.drop_column("clients", "is_internal_training")
    op.drop_column("clients", "internal_training_enabled")
