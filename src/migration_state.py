import json
import os
import tempfile
from datetime import datetime, timezone


def write_migration_state(path: str, mode: str, stage: str, details: dict = None):
    """Atomically writes non-secret migration state for retries and incident review."""
    if not path:
        return

    payload = {
        "mode": mode,
        "stage": stage,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if details:
        payload["details"] = details

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".migration-state-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def append_audit_event(path: str, mode: str, event: str, details: dict = None):
    """Appends a JSON Lines audit record without credentials or connection strings."""
    if not path:
        return

    payload = {
        "mode": mode,
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if details:
        payload["details"] = details

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        line = json.dumps(payload, sort_keys=True) + "\n"
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
