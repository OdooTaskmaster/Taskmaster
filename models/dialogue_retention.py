"""Delete expired Taskmaster dialogue rows through an Odoo scheduled action."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from odoo import api, models

from ..adapters.odoo_background import database_state_path  # noqa: TID252
from ..adapters.sqlite_dialogue_store import SQLiteDialogueStore  # noqa: TID252
from ..application.operation_store import StateStoreError  # noqa: TID252

if TYPE_CHECKING:
    from pathlib import Path


class DialogueRetention(models.AbstractModel):
    """Expose the scheduled cleanup without creating an Odoo table or user-facing model."""

    _name = "taskmaster.dialogue.retention"
    _description = "Taskmaster Dialogue Retention"

    @api.model
    def _cron_purge_expired(self) -> None:
        """Purge expired dialogues in this Odoo database if their SQLite file exists.

        Example: the daily scheduled action calls `model._cron_purge_expired()`.
        """
        path: Path = database_state_path(self.env.cr.dbname).with_suffix(".dialogue.sqlite3")
        try:
            path.stat()
        except FileNotFoundError:
            return
        except OSError:
            raise StateStoreError() from None
        try:
            SQLiteDialogueStore(path).purge_expired(now=datetime.now(UTC))
        except StateStoreError:
            SQLiteDialogueStore(path).purge_expired(now=datetime.now(UTC))
