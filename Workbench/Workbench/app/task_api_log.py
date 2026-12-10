"""One append-only JSON Lines file per root task, including its employees and retries."""
import json
import logging
import sqlite3

from activity import now
from diagnostics import metadata, snapshot
from projects import directory_lock
from storage_layout import project_dir, safe, turn_dir


def location(pid, tid):
    project = project_dir(pid)
    folder = turn_dir(project, safe(project / "日志"), tid, "任务")
    return safe(folder / "模型调用.jsonl")


def append(event, fields, secrets=()):
    meta = metadata()
    if not meta.get("task_id") or not meta.get("project_id"):
        return
    try:
        data = snapshot({**meta, **fields, "event": event, "time": now()}, secrets, full=True)
        line = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")
        with directory_lock():
            path = location(meta["project_id"], meta["task_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("ab") as stream:
                stream.write(line)
    except (OSError, sqlite3.Error, ValueError):
        # A full disk must never cause a paid model request to be replayed.
        logging.getLogger(__name__).exception("写入任务模型流水失败，任务 %s", meta["task_id"])
