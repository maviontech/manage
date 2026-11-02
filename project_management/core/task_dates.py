"""Stable task dates maintained by task writes, without MySQL SUPER privileges."""


def task_date_assignments(new_status):
    """SQL assignments evaluated BEFORE status changes (MySQL evaluates left to right).

    Only fixed SQL is returned; user-supplied status text is never interpolated.
    Repeated saves preserve dates; reopening clears them for the next lifecycle.
    """
    state = (new_status or '').strip().lower()
    old_state = "LOWER(TRIM(COALESCE(status, '')))"
    if state in ('finished', 'completed'):
        completed = (f"CASE WHEN {old_state} IN ('finished', 'completed') "
                     "THEN completed_at ELSE NOW() END")
    elif state == 'closed':
        completed = 'completed_at'
    else:
        completed = 'NULL'
    if state in ('closed', 'completed'):
        closed = (f"CASE WHEN {old_state} IN ('closed', 'completed') "
                  "THEN closed_at ELSE NOW() END")
    else:
        closed = 'NULL'
    return f"completed_at = {completed}, closed_at = {closed}"


def task_date_insert_values(status):
    """Timestamp values for terminal tasks created directly or by bulk import."""
    state = (status or '').strip().lower()
    completed = 'NOW()' if state in ('finished', 'completed') else 'NULL'
    closed = 'NOW()' if state in ('closed', 'completed') else 'NULL'
    return f"{completed}, {closed}"


def ensure_task_date_schema(cur):
    """Idempotent tenant upgrade without CREATE TRIGGER or global settings changes.

    Unknown historical dates stay NULL; updated_at may reflect a later edit.
    Called before refreshing active_tasks to include the new date columns.
    """
    for name in ('completed_at', 'closed_at'):
        cur.execute(f"SHOW COLUMNS FROM tasks LIKE '{name}'")
        if not cur.fetchone():
            try:
                cur.execute(f"ALTER TABLE tasks ADD COLUMN {name} DATETIME DEFAULT NULL")
            except Exception as exc:
                if not exc.args or exc.args[0] != 1060:
                    raise
    # Remove only the triggers from our earlier implementation, if installed.
    # DROP TRIGGER does not require the binary-log SUPER privilege for creation.
    for name in ('tasks_lifecycle_insert_v1', 'tasks_lifecycle_update_v1'):
        cur.execute(
            "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s", (name,)
        )
        if cur.fetchone():
            cur.execute(f"DROP TRIGGER `{name}`")
