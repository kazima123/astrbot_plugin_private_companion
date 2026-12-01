"""Identity of one running desktop share, preserved across a scheduled peek."""

from dataclasses import dataclass
from datetime import datetime
import re


MANAGED_PEEK_PREFIX = "screen-peek-share:"
SESSION_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class ShareSession:
    session_id: str
    started_at: datetime


def session_id_from_task_id(task_id: str) -> str | None:
    if not task_id.startswith(MANAGED_PEEK_PREFIX):
        return None
    session_id, separator, attempt = task_id[len(MANAGED_PEEK_PREFIX):].partition(":")
    return session_id if separator and attempt and SESSION_ID.fullmatch(session_id) else None
