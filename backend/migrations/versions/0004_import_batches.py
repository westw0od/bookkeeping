"""Persist import batches for scoped, recoverable undo. Older entries stay ungrouped."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    # Imported databases can retain a different identifier collation from the
    # database default. Both sides of a MySQL string foreign key must match.
    bind = op.get_bind()
    identifier_type = sa.String(36)
    table_options = {}
    if bind.dialect.name == "mysql":
        charset, collation = bind.execute(sa.text(
            "SELECT CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND COLUMN_NAME = 'id'"
        )).one()
        identifier_type = sa.String(36, collation=collation)
        table_options = {"mysql_charset": charset, "mysql_collate": collation}
    op.create_table("import_batches",
        sa.Column("id", identifier_type, primary_key=True),
        sa.Column("user_id", identifier_type, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source", sa.String(80), nullable=False),
        sa.Column("imported_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True), **table_options)
    op.create_index("ix_import_batches_user_id", "import_batches", ["user_id"])
    op.add_column("ledger_entries", sa.Column("import_batch_id", identifier_type, nullable=True))
    op.create_index("ix_ledger_entries_import_batch_id", "ledger_entries", ["import_batch_id"])
    op.create_foreign_key("fk_ledger_import_batch", "ledger_entries", "import_batches", ["import_batch_id"], ["id"], ondelete="SET NULL")


def downgrade():
    op.drop_constraint("fk_ledger_import_batch", "ledger_entries", type_="foreignkey")
    op.drop_index("ix_ledger_entries_import_batch_id", table_name="ledger_entries")
    op.drop_column("ledger_entries", "import_batch_id")
    op.drop_table("import_batches")
