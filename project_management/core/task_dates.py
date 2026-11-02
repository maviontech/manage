"""Stable task lifecycle timestamps, shared by every task write path."""

TASK_DATE_TRIGGERS = {
    "tasks_lifecycle_insert_v1": """
        CREATE TRIGGER tasks_lifecycle_insert_v1 BEFORE INSERT ON tasks
        FOR EACH ROW
        BEGIN
            SET NEW.completed_at = CASE
                WHEN LOWER(TRIM(COALESCE(NEW.status, ''))) IN ('finished', 'completed')
                THEN NOW() ELSE NULL END;
            SET NEW.closed_at = CASE
                WHEN LOWER(TRIM(COALESCE(NEW.status, ''))) IN ('closed', 'completed')
                THEN NOW() ELSE NULL END;
        END
    """,
    "tasks_lifecycle_update_v1": """
        CREATE TRIGGER tasks_lifecycle_update_v1 BEFORE UPDATE ON tasks
        FOR EACH ROW
        BEGIN
            IF LOWER(TRIM(COALESCE(NEW.status, ''))) IN ('finished', 'completed') THEN
                IF LOWER(TRIM(COALESCE(OLD.status, ''))) NOT IN ('finished', 'completed') THEN
                    SET NEW.completed_at = NOW();
                ELSE
                    SET NEW.completed_at = OLD.completed_at;
                END IF;
            ELSEIF LOWER(TRIM(COALESCE(NEW.status, ''))) = 'closed' THEN
                SET NEW.completed_at = OLD.completed_at;
            ELSE
                SET NEW.completed_at = NULL;
            END IF;
            IF LOWER(TRIM(COALESCE(NEW.status, ''))) IN ('closed', 'completed') THEN
                IF LOWER(TRIM(COALESCE(OLD.status, ''))) NOT IN ('closed', 'completed') THEN
                    SET NEW.closed_at = NOW();
                ELSE
                    SET NEW.closed_at = OLD.closed_at;
                END IF;
            ELSE
                SET NEW.closed_at = NULL;
            END IF;
        END
    """,
}


def ensure_task_date_schema(cur):
    """Idempotent tenant upgrade. Unknown historical completion dates stay NULL.

    Do not backfill from updated_at: a description edit may have changed it.
    Called before refreshing active_tasks so the view includes the new columns.
    """
    for name in ('completed_at', 'closed_at'):
        cur.execute(f"SHOW COLUMNS FROM tasks LIKE '{name}'")
        if not cur.fetchone():
            try:
                cur.execute(f"ALTER TABLE tasks ADD COLUMN {name} DATETIME DEFAULT NULL")
            except Exception as exc:
                # Another worker may have added the same column concurrently.
                if not exc.args or exc.args[0] != 1060:
                    raise
    for name, ddl in TASK_DATE_TRIGGERS.items():
        cur.execute(
            "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s", (name,)
        )
        if not cur.fetchone():
            try:
                cur.execute(ddl)
            except Exception as exc:
                if not exc.args or exc.args[0] != 1359:
                    raise
