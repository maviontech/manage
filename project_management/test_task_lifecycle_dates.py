"""MySQL regression test in an isolated disposable database; no tenant data used.

Run: .venv/Scripts/python.exe -B test_task_lifecycle_dates.py
"""
import ast
import os
from pathlib import Path
import re
import secrets
import unittest
import uuid

import pymysql
from project_management.env import load_env
from core.task_dates import ensure_task_date_schema, task_date_assignments, task_date_insert_values


class TaskLifecycleDatesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_env(Path(__file__).with_name('.env'))
        cls.conn = pymysql.connect(
            host=os.getenv('MYSQL_ADMIN_HOST', '127.0.0.1'),
            port=int(os.getenv('MYSQL_ADMIN_PORT', '3306')),
            user=os.getenv('MYSQL_ADMIN_USER', 'root'),
            password=os.getenv('MYSQL_ADMIN_PWD', ''),
            autocommit=True, connect_timeout=5,
        )
        cls.admin_conn = cls.conn
        cls.test_user = None
        cls.db = 'test_task_dates_' + uuid.uuid4().hex
        cls.cur = cls.conn.cursor()
        cls.cur.execute(f'CREATE DATABASE `{cls.db}`')
        cls.addClassCleanup(cls.cleanup_db)
        cls.conn.select_db(cls.db)
        cls.cur.execute("""CREATE TABLE tasks (
            id INT PRIMARY KEY AUTO_INCREMENT, status VARCHAR(50),
            description TEXT, assigned_type VARCHAR(10) DEFAULT 'member',
            assigned_to INT DEFAULT 1,
            created_at DATETIME, updated_at DATETIME, due_date DATE,
            is_archived INT DEFAULT 0
        )""")
        # Existing finished rows have unknown historical completion dates.
        cls.cur.execute("INSERT INTO tasks(status,created_at,updated_at) VALUES ('Finished','2026-08-10','2026-10-30')")
        # Reproduce production tenant permissions: database privileges, no SUPER.
        cls.test_user = 'td_' + uuid.uuid4().hex[:20]
        password = 'Aa1!' + secrets.token_hex(20)
        cls.cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (cls.test_user,password))
        cls.cur.execute(f"GRANT ALL PRIVILEGES ON `{cls.db}`.* TO %s@'%%'", (cls.test_user,))
        cls.conn = pymysql.connect(
            host=os.getenv('MYSQL_ADMIN_HOST', '127.0.0.1'),
            port=int(os.getenv('MYSQL_ADMIN_PORT', '3306')),
            user=cls.test_user, password=password, database=cls.db,
            autocommit=True, connect_timeout=5,
        )
        cls.cur.close()
        cls.cur = cls.conn.cursor()
        ensure_task_date_schema(cls.cur)
        cls.cur.execute('SELECT completed_at FROM tasks')
        assert cls.cur.fetchone()[0] is None
        ensure_task_date_schema(cls.cur)  # repeated installation is harmless
        cls.cur.execute('CREATE VIEW active_tasks AS SELECT * FROM tasks WHERE is_archived=0')

    @classmethod
    def cleanup_db(cls):
        assert re.fullmatch(r'test_task_dates_[0-9a-f]{32}', cls.db)
        try:
            with cls.admin_conn.cursor() as admin_cur:
                admin_cur.execute(f'DROP DATABASE `{cls.db}`')
                if cls.test_user:
                    assert re.fullmatch(r'td_[0-9a-f]{20}', cls.test_user)
                    admin_cur.execute("DROP USER IF EXISTS %s@'%%'", (cls.test_user,))
        finally:
            cls.cur.close()
            cls.conn.close()
            cls.admin_conn.close()

    def setUp(self):
        self.cur.execute('DELETE FROM tasks')
        self.cur.execute('SET timestamp=1792886400')  # 25 Oct 2026 UTC

    def tearDown(self):
        self.cur.execute('SET timestamp=0')

    def row(self):
        self.cur.execute('SELECT completed_at,closed_at FROM active_tasks')
        return self.cur.fetchone()

    def insert(self, status='Open'):
        self.cur.execute(f"INSERT INTO tasks(status,created_at,updated_at,due_date,completed_at,closed_at) VALUES (%s,'2026-08-10','2026-08-10','2026-10-20',{task_date_insert_values(status)})", (status,))

    def update_status(self, state):
        self.cur.execute(
            f"UPDATE active_tasks SET {task_date_assignments(state)}, status=%s, updated_at=NOW()",
            (state,),
        )

    def test_connection_has_no_super_privilege(self):
        self.cur.execute('SHOW GRANTS')
        grants = ' '.join(row[0] for row in self.cur.fetchall()).upper()
        self.assertNotIn('SUPER', grants)
        self.assertNotIn('ON *.*', grants.replace('GRANT USAGE ON *.*', ''))

    def test_schema_never_creates_triggers(self):
        from unittest.mock import Mock
        cur = Mock()
        cur.fetchone.side_effect = [(1,), (1,), None, None]
        def reject_create(sql, *args):
            if 'CREATE TRIGGER' in sql.upper():
                raise pymysql.err.OperationalError(1419, 'SUPER privilege required')
        cur.execute.side_effect = reject_create
        ensure_task_date_schema(cur)
        self.assertEqual(cur.execute.call_count, 4)
        self.cur.execute("SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE()")
        self.assertEqual(self.cur.fetchone()[0], 0)

    def test_finish_edit_and_retry_preserve_completion(self):
        self.insert()
        self.update_status('Finished')
        completed, closed = self.row()
        self.assertIsNotNone(completed)
        self.assertIsNone(closed)
        self.cur.execute('SET timestamp=1793318400')  # 30 Oct 2026 UTC
        self.cur.execute("UPDATE active_tasks SET description='edited',updated_at=NOW()")
        self.assertEqual(self.row()[0], completed)
        self.update_status('Finished')
        self.assertEqual(self.row()[0], completed)

    def test_reopen_then_finish_records_new_completion(self):
        self.insert('Finished')
        first = self.row()[0]
        self.update_status('Reopen')
        self.assertEqual(self.row(), (None,None))
        self.cur.execute('SET timestamp=1793318400')
        self.update_status('Finished')
        self.assertGreater(self.row()[0], first)

    def test_closing_preserves_finish_and_stable_close_date(self):
        self.insert('Finished')
        first = self.row()[0]
        self.cur.execute('SET timestamp=1793318400')
        self.update_status('Closed')
        completed, closed = self.row()
        self.assertEqual(completed, first)
        self.assertGreater(closed, completed)
        self.cur.execute('SET timestamp=1793404800')
        self.cur.execute("UPDATE active_tasks SET description='later edit'")
        self.assertEqual(self.row(), (completed,closed))

    def test_terminal_creation_and_normalized_status(self):
        for state in ('Finished',' finished ','Completed','Closed'):
            self.cur.execute('DELETE FROM tasks')
            self.insert(state)
            completed, closed = self.row()
            self.assertEqual(completed is not None, state.strip() != 'Closed')
            self.assertEqual(closed is not None, state in ('Completed','Closed'))

    def dashboard_query(self, marker):
        # Execute the actual dashboard SQL expression, without Django startup.
        source = Path('core/views.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        offset = source[:source.index(marker)].count('\n') + 1
        calls = [n for n in ast.walk(tree) if isinstance(n,ast.Call)
                 and isinstance(n.func,ast.Attribute) and n.func.attr=='execute'
                 and (n.lineno >= offset or n.lineno <= offset <= n.end_lineno)]
        node = min(calls,key=lambda n:n.lineno)
        expr = ast.Expression(node.args[0])
        return eval(compile(expr,'dashboard-query','eval'), {
            'placeholders':'%s', 'status_expr':"LOWER(TRIM(COALESCE(status, '')))",
            'TASK_STATUS_SQL':"LOWER(TRIM(COALESCE(status, '')))",
            'timeline_scope_sql':"assigned_to = %s", 'ph':'%s',
        })

    def test_dashboard_count_uses_completion_not_creation(self):
        self.insert('Finished')
        query = self.dashboard_query('    tasks_finished = 0')
        self.cur.execute(query, (1,'2026-10-01','2026-10-30'))
        self.assertEqual(self.cur.fetchone()[0],1)
        self.cur.execute(query, (1,'2026-08-01','2026-08-31'))
        self.assertEqual(self.cur.fetchone()[0],0)

    def test_chart_keeps_completion_on_original_day_after_edit(self):
        self.insert('Finished')
        finished_at = self.row()[0]
        self.cur.execute('SET timestamp=1793318400')
        self.cur.execute("UPDATE active_tasks SET description='30 October edit',updated_at=NOW()")
        query = self.dashboard_query("AND {TASK_STATUS_SQL} = 'finished'")
        self.cur.execute(query, (1,finished_at.date()))
        self.assertEqual(self.cur.fetchone()[0],1)
        self.cur.execute('SELECT DATE(NOW())')
        today = self.cur.fetchone()[0]
        self.cur.execute(query, (1,today))
        self.assertEqual(self.cur.fetchone()[0],0)

    def test_closed_card_uses_stable_close_date(self):
        self.insert('Closed')
        query = self.dashboard_query('    tasks_completed = 0')
        self.cur.execute(query, (1,'2026-10-01','2026-10-30'))
        self.assertEqual(self.cur.fetchone()[0],1)
        self.cur.execute('SET timestamp=1793491200')
        self.cur.execute("UPDATE active_tasks SET description='November edit',updated_at=NOW()")
        self.cur.execute(query, (1,'2026-10-01','2026-10-30'))
        self.assertEqual(self.cur.fetchone()[0],1)

    def test_overdue_uses_due_date_not_creation(self):
        self.insert()
        query = self.dashboard_query('    overdue_count = 0')
        self.cur.execute(query, (1,'2026-10-01','2026-10-30'))
        self.assertEqual(self.cur.fetchone()[0],1)
        self.update_status('Finished')
        self.cur.execute(query, (1,'2026-10-01','2026-10-30'))
        self.assertEqual(self.cur.fetchone()[0],0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
