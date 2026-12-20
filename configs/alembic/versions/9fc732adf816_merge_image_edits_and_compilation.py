"""Join the image editor and knowledge compilation migration histories.

Both features branched from fa7298cbe416. Existing installations can already
be on either lineage, so neither applied parent may be renumbered or rebased.
"""

revision: str = "9fc732adf816"
down_revision: tuple[str, str] = ("f38edc4b716a", "b2e8c43d610a")
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Record a single head after both independent migrations have run."""


def downgrade() -> None:
    """Restore the independent revision heads without touching either schema."""
