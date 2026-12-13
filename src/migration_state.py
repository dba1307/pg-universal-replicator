import json
import os
import tempfile
import uuid
from datetime import datetime, timezone


def new_migration_run(mode: str, state_file: str = None):
    """Creates a non-secret migration run identifier."""
    if state_file:
        existing = read_migration_state(state_file)
        if existing and existing.get("run_id"):
            return existing["run_id"]
    return str(uuid.uuid4())


def read_migration_state(path: str):
    """Reads and minimally validates persisted migration state."""
    if not path:
        return None
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read migration state file '{path}': {exc}") from exc

    for field in ("mode", "stage", "updated_at"):
        if field not in state:
            raise RuntimeError(f"Migration state file '{path}' is missing required field '{field}'.")
    return state


def validate_cutover_resume(path: str, resume_requested: bool):
    """Blocks unsafe retries after cutover teardown or completion."""
    state = read_migration_state(path)
    if state is None:
        return
    if state["mode"] != "upgrade-cutover":
        raise RuntimeError("Migration state belongs to another mode; refusing cutover.")

    if state["stage"] == "complete":
        raise RuntimeError("Cutover is already complete; refusing to repeat destructive teardown.")
    if state["stage"] == "failed_after_teardown_started":
        raise RuntimeError(
            "Previous cutover failed after teardown started. Manual recovery is required; "
            "source lock must not be reset automatically."
        )
    if state["stage"] in {
        "locking_source",
        "waiting_for_replication",
        "running_prechecks",
        "verifying_exact_parity",
        "syncing_sequences",
        "tearing_down_replication",
    } and not resume_requested:
        raise RuntimeError(
            f"Cutover has prior stage '{state['stage']}'. Re-run with --resume-cutover "
            "only after confirming recovery state."
        )


def write_migration_state(path: str, mode: str, stage: str, details: dict = None, run_id: str = None):
    """Atomically writes non-secret migration state for retries and incident review."""
    if not path:
        return

    payload = {
        "mode": mode,
        "stage": stage,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if run_id:
        payload["run_id"] = run_id
    existing = read_migration_state(path)
    if existing and existing.get("run_id") and not run_id:
        payload["run_id"] = existing["run_id"]
    history = existing.get("history", []) if existing else []
    history = history + [{"stage": stage, "timestamp": payload["updated_at"]}]
    payload["history"] = history[-100:]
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
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def append_audit_event(path: str, mode: str, event: str, details: dict = None, run_id: str = None):
    """Appends a JSON Lines audit record without credentials or connection strings."""
    if not path:
        return

    payload = {
        "mode": mode,
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if run_id:
        payload["run_id"] = run_id
    if details:
        payload["details"] = details

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    if os.path.exists(path):
        os.chmod(path, 0o600)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        line = json.dumps(payload, sort_keys=True) + "\n"
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
