"""Invalidate plaintext password reset tokens.

/auth/forgot-password used to store the raw reset token in
doctors.reset_token, so anyone with database read access, a backup or a SQL
read primitive could take over any account with a pending reset. The endpoint
now stores sha256(token) and /auth/reset-password hashes the presented token
before the lookup.

Any reset_token already in the table is a raw token: it can no longer match the
hashed lookup, and it is a usable secret sitting in plaintext (and in every
backup taken since). Clear those rows — affected users simply request a new
link. Nothing to do on the way down beyond the same clearing, since the stored
form changes meaning rather than shape (a sha256 hex digest is 64 chars and
fits the existing VARCHAR(100), so the column itself is unchanged).

Revision ID: 015
Revises: 014
"""

from alembic import op

revision = "015_hash_password_reset_tokens"
down_revision = "014_add_password_reset_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE doctors SET reset_token = NULL, reset_token_expires = NULL "
        "WHERE reset_token IS NOT NULL"
    )


def downgrade() -> None:
    # Hashed tokens are meaningless to the old plaintext comparison; clear them
    # so no stale value can be matched or lingers after a rollback.
    op.execute(
        "UPDATE doctors SET reset_token = NULL, reset_token_expires = NULL "
        "WHERE reset_token IS NOT NULL"
    )
