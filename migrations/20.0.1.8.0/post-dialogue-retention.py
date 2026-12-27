"""Recalculate the retention deadline for dialogues written before this upgrade."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from odoo.addons.taskmaster.adapters.odoo_background import database_state_path
from odoo.addons.taskmaster.adapters.sqlite_dialogue_store import SQLiteDialogueStore, dialogue_retention
from odoo.addons.taskmaster.application.operation_store import StateStoreError

if TYPE_CHECKING:
    from pathlib import Path

    from odoo.sql_db import Cursor


def migrate(cr: Cursor, version: str) -> None:
    """Upgrade the database's existing dialogue file; Odoo calls migrate(cr, previous_version)."""
    path: Path = database_state_path(cr.dbname).with_suffix(".dialogue.sqlite3")
    try:
        path.stat()
    except FileNotFoundError:
        return
    except OSError:
        raise StateStoreError() from None
    ttl: timedelta = dialogue_retention()
    store: SQLiteDialogueStore = SQLiteDialogueStore(path)
    store.backfill_expiry(ttl=ttl)
    store.purge_expired(now=datetime.now(UTC))
