import time
from io import BytesIO
from unittest.mock import Mock, patch

from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from openpyxl import load_workbook
from openpyxl.cell.rich_text import TextBlock

from core.middleware import SessionTimeoutMiddleware
from core.views_tasks import (
    combine_bug_description,
    create_bug_view,
    create_story_view,
    split_bug_description,
)


class TaskExcelExportTests(SimpleTestCase):
    def test_exports_readable_descriptions_with_bold_headings(self):
        descriptions = [
            '**User Story:**\n<span style="color: navy">Check availability &amp; eligibility.</span>'
            '<br style="color: navy"><span>Show the result.</span>\n\n'
            '**Acceptance Criteria:**\n<ul><li>Reject unavailable managers.</li>'
            '<li>Keep the existing assignment.</li></ul>\n\n**Story Points:** 2',
            "Legacy notes: 2 < 3 and 2**3 = 8.\n\n**Expected Behavior:**\nSave the result.",
            "<div>= Example</div><div><br></div><div>Show &lt; 5&nbsp;days.</div>",
            None,
        ]
        task = {
            "title": "Manager availability",
            "project_name": "HRMS",
            "status": "Open",
            "priority": "Normal",
            "work_type": "Story",
            "due_date": None,
            "created_at": None,
            "assigned_type": "member",
            "member_first_name": "Test",
            "member_last_name": "User",
        }
        connection = Mock()
        connection.cursor.return_value.fetchall.return_value = [
            dict(task, id=task_id, description=description)
            for task_id, description in enumerate(descriptions, start=1)
        ]
        request = RequestFactory().get(reverse("export_tasks_excel"), {"personal": "true"})
        request.session = {"user": {"email": "user@example.com"}, "member_id": 12}

        with patch("core.views_tasks.get_tenant_conn", return_value=connection):
            response = resolve(request.path).func(request)

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), rich_text=True)
        worksheet = workbook["Tasks Overview"]
        self.assertEqual(
            [str(cell.value) if cell.value is not None else None for cell in worksheet["C"]],
            [
                "Description",
                "User Story:\nCheck availability & eligibility.\nShow the result.\n\n"
                "Acceptance Criteria:\nReject unavailable managers.\nKeep the existing assignment.\n\n"
                "Story Points: 2",
                "Legacy notes: 2 < 3 and 2**3 = 8.\n\nExpected Behavior:\nSave the result.",
                "= Example\n\nShow < 5 days.",
                None,
            ],
        )
        self.assertTrue(all(cell.font.bold for cell in worksheet["B"][1:]))
        for row, headings in (
            (2, ["User Story:", "Acceptance Criteria:", "Story Points:"]),
            (3, ["Expected Behavior:"]),
        ):
            cell = worksheet.cell(row=row, column=3)
            self.assertFalse(cell.font.bold)
            self.assertEqual(
                [run.text for run in cell.value if isinstance(run, TextBlock) and run.font.bold],
                headings,
            )
        self.assertEqual(worksheet["C4"].data_type, "s")
        self.assertTrue(worksheet["C2"].alignment.wrap_text)


class BugDescriptionSectionsTests(TestCase):
    def test_split_combined_bug_description_for_editing(self):
        combined = (
            "A concise description.\n\n"
            "**Steps to Reproduce:**\n1. Open the page\n2. Click Save\n\n"
            "**Expected Behavior:**\nA validation message appears.\n\n"
            "**Actual Behavior:**\nA system error appears."
        )

        sections = split_bug_description(combined)

        self.assertEqual(sections["description"], "A concise description.")
        self.assertEqual(sections["steps_to_reproduce"], "1. Open the page\n2. Click Save")
        self.assertEqual(sections["expected_behavior"], "A validation message appears.")
        self.assertEqual(sections["actual_behavior"], "A system error appears.")

    def test_combining_edited_sections_preserves_storage_format(self):
        combined = combine_bug_description(
            "<p>A concise description.</p>",
            "<ol><li>Open the page</li></ol>",
            "<p>A validation message appears.</p>",
            "<p>A system error appears.</p>",
        )

        self.assertEqual(
            split_bug_description(combined),
            {
                "description": "<p>A concise description.</p>",
                "steps_to_reproduce": "<ol><li>Open the page</li></ol>",
                "expected_behavior": "<p>A validation message appears.</p>",
                "actual_behavior": "<p>A system error appears.</p>",
            },
        )


@override_settings(SESSION_COOKIE_AGE=1800)
class SessionTimeoutMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = SessionTimeoutMiddleware(lambda request: HttpResponse('ok'))

    def _build_request(self, path='/', headers=None):
        request = self.factory.get(path, **(headers or {}))
        session_middleware = SessionMiddleware(lambda req: HttpResponse('ok'))
        session_middleware.process_request(request)
        request.session.save()
        return request

    def test_expired_page_session_redirects_to_login_and_preserves_ident_context(self):
        request = self._build_request('/dashboard/')
        request.session['user'] = {'email': 'user@example.com'}
        request.session['member_id'] = 12
        request.session['tenant_config'] = {'tenant_id': 5, 'domain_postfix': '@example.com'}
        request.session['ident_email'] = 'user@example.com'
        request.session['last_activity'] = time.time() - 1900
        request.session.save()

        response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/login_password/')
        self.assertEqual(
            request.session.get('session_expired_message'),
            'Your session has expired. Please log in again.',
        )
        self.assertEqual(request.session.get('ident_email'), 'user@example.com')
        self.assertEqual(request.session.get('tenant_config'), {'tenant_id': 5, 'domain_postfix': '@example.com'})
        self.assertIsNone(request.session.get('user'))
        self.assertIsNone(request.session.get('member_id'))

    def test_expired_api_session_returns_401(self):
        request = self._build_request(
            '/api/people/list',
            headers={'HTTP_ACCEPT': 'application/json'},
        )
        request.session['user'] = {'email': 'user@example.com'}
        request.session['member_id'] = 12
        request.session['last_activity'] = time.time() - 1900
        request.session.save()

        response = self.middleware(request)

        self.assertEqual(response.status_code, 401)
        self.assertJSONEqual(response.content, {'error': 'Session expired'})

    def test_expired_media_request_redirects_to_login(self):
        request = self._build_request('/media/task_attachments/example.png')
        request.session['user'] = {'email': 'user@example.com'}
        request.session['member_id'] = 12
        request.session['last_activity'] = time.time() - 1900
        request.session.save()

        response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/login_password/')

    def test_active_session_updates_last_activity_and_allows_request(self):
        request = self._build_request('/dashboard/')
        request.session['user'] = {'email': 'user@example.com'}
        request.session['member_id'] = 12
        request.session['last_activity'] = time.time() - 60
        previous = request.session['last_activity']
        request.session.save()

        response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertGreater(request.session['last_activity'], previous)


class TaskCreateAuthRedirectTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _build_request(self, path):
        request = self.factory.get(path)
        session_middleware = SessionMiddleware(lambda req: HttpResponse('ok'))
        session_middleware.process_request(request)
        request.session.save()
        return request

    def test_create_story_redirects_to_password_login_when_tenant_context_exists(self):
        request = self._build_request('/tasks/create/story/')
        request.session['tenant_config'] = {'tenant_id': 5, 'domain_postfix': '@example.com'}
        request.session['ident_email'] = 'user@example.com'
        request.session.save()

        response = create_story_view(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/login_password/')
        self.assertEqual(
            request.session.get('session_expired_message'),
            'Your session has expired. Please log in again.',
        )

    def test_create_bug_redirects_to_identify_without_tenant_context(self):
        request = self._build_request('/tasks/create/bug/')

        response = create_bug_view(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/')
