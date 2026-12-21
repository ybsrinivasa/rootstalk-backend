"""crop_story — Phase 1 tables for Claude-generated PoP .docx + CCA-critical problems curation.

Revision ID: b4h9p1k05r2m
Revises: n3k8g6i19o5e
Create Date: 2026-12-21

Two new tables, both SA/CM-scoped (SA Portal → Package Library →
Practices → Crop page). No FK to clients — this is global crop
authoring, not per-client content.

1. `sa_crop_cca_critical_problems` — curated list of
   certain + significant problems per crop, authored by SA/CM.
   Fed into the Claude prompt so the AI knows which problems warrant
   preventive practices in the generated CCA PoP. Independent of the
   per-client CHA library.

2. `crop_story_versions` — immutable history of every .docx
   generation. 1-based per-crop version. Concurrency gate:
   a new generation cannot start while any prior row for the same crop
   has status IN (PENDING, GENERATING).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b4h9p1k05r2m"
down_revision: Union[str, Sequence[str], None] = "n3k8g6i19o5e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    exists_problems = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'sa_crop_cca_critical_problems'
    """)).first()
    if not exists_problems:
        op.create_table(
            "sa_crop_cca_critical_problems",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("crop_cosh_id", sa.String(36), nullable=False),
            sa.Column("problem_name", sa.String(255), nullable=False),
            sa.Column("stage_hint", sa.String(100), nullable=True),
            sa.Column("severity_note", sa.Text(), nullable=True),
            sa.Column(
                "display_order",
                sa.Integer(), nullable=False, server_default="0",
            ),
            sa.Column(
                "created_by",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index(
            "ix_sa_crop_ccacp_crop",
            "sa_crop_cca_critical_problems", ["crop_cosh_id", "display_order"],
        )

    exists_versions = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'crop_story_versions'
    """)).first()
    if not exists_versions:
        op.create_table(
            "crop_story_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("crop_cosh_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            # Lifecycle: PENDING (task queued) → GENERATING (task started)
            # → READY (s3_url populated) | FAILED (error_message set).
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column(
                "generated_by_user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            # e.g. 'claude-sonnet-4-6' or 'claude-opus-4-7'. Picked
            # per-generation from the model dropdown; persisted so a
            # version-history row can show which model produced it.
            sa.Column("model_version", sa.String(50), nullable=False),
            # Internal marker for the prompt template — lets us see
            # which prompt iteration produced which .docx when we
            # iterate on prompt quality.
            sa.Column(
                "prompt_version", sa.String(20),
                nullable=False, server_default="v1",
            ),
            # sha256 of (library + label-claim + critical-problems)
            # input payload. UI chip: "library unchanged since v3"
            # → highlight vs flag-for-regenerate.
            sa.Column(
                "library_snapshot_hash", sa.String(64), nullable=True,
            ),
            sa.Column("s3_url", sa.Text(), nullable=True),
            sa.Column("s3_key", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("input_token_count", sa.Integer(), nullable=True),
            sa.Column("output_token_count", sa.Integer(), nullable=True),
            sa.Column("celery_task_id", sa.String(100), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint(
                "crop_cosh_id", "version",
                name="uq_crop_story_crop_version",
            ),
        )
        op.create_index(
            "ix_crop_story_crop_version",
            "crop_story_versions", ["crop_cosh_id", "version"],
        )
        # Partial index on in-flight rows for fast concurrency-gate
        # lookups ("is a generation in progress for this crop?").
        op.create_index(
            "ix_crop_story_in_flight",
            "crop_story_versions", ["crop_cosh_id"],
            postgresql_where=sa.text("status IN ('PENDING', 'GENERATING')"),
        )


def downgrade() -> None:
    op.drop_index(
        "ix_crop_story_in_flight", table_name="crop_story_versions",
    )
    op.drop_index(
        "ix_crop_story_crop_version", table_name="crop_story_versions",
    )
    op.drop_table("crop_story_versions")
    op.drop_index(
        "ix_sa_crop_ccacp_crop", table_name="sa_crop_cca_critical_problems",
    )
    op.drop_table("sa_crop_cca_critical_problems")
