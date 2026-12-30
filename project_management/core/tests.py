import time
from io import BytesIO
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.messages.storage.cookie import CookieStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from openpyxl import load_workbook
from openpyxl.cell.rich_text import TextBlock
from PIL import Image

from core.auth import check_password, hash_password
from core.db_helpers import resolve_tenant_credentials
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


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
)
class PasswordResetTests(SimpleTestCase):
    email = "user@example.com"
    password = "Example-password-42"
    tenant = {
        "id": 5,
        "domain_postfix": "@example.com",
        "db_name": "tenant_example",
        "db_user": "example_user",
    }

    def setUp(self):
        self.master = MagicMock()
        self.master.__enter__.return_value = self.master
        self.master_cursor = self.master.cursor.return_value.__enter__.return_value
        self.master_cursor.fetchone.return_value = self.tenant
        self.tenant_db = MagicMock()
        self.tenant_db.__enter__.return_value = self.tenant_db
        self.tenant_cursor = self.tenant_db.cursor.return_value.__enter__.return_value

        connect = patch("core.db_connector.pymysql.connect", side_effect=self.connect_mysql)
        connect.start()
        self.addCleanup(connect.stop)

    def connect_mysql(self, **options):
        connections = {settings.MASTER_DB_NAME: self.master, self.tenant["db_name"]: self.tenant_db}
        return connections[options["database"]]

    def test_reset_page_shows_only_one_notice_and_clears_it_after_display(self):
        url = reverse("password_reset_request")
        reset_notice = "If that email exists, we sent a reset link."
        change_notice = "Your password has been changed."
        storage = CookieStorage(RequestFactory().get(url))
        storage.add(messages.SUCCESS, change_notice)
        storage.add(messages.SUCCESS, reset_notice)
        storage.add(messages.SUCCESS, reset_notice)
        cookie_response = HttpResponse()
        storage.update(cookie_response)
        self.client.cookies.update(cookie_response.cookies)
        self.tenant_cursor.fetchone.return_value = None

        self.client.post(url, {"email": self.email})
        self.client.post(url, {"email": self.email})
        response = self.client.get(url)

        self.assertContains(response, reset_notice, count=1)
        self.assertNotContains(response, change_notice)
        self.assertNotContains(self.client.get(url), reset_notice)

    def test_emailed_link_updates_password_in_a_fresh_browser(self):
        self.tenant_cursor.fetchone.return_value = {"id": 12}
        response = self.client.post(reverse("password_reset_request"), {"email": self.email}, follow=True)

        self.assertContains(response, "If that email exists, we sent a reset link.")
        self.assertEqual(mail.outbox[0].to, [self.email])
        self.assertEqual(self.master_cursor.execute.call_args.args[1], ("@example.com",))
        insert_sql, insert_params = self.tenant_cursor.execute.call_args.args
        self.assertIn("INSERT INTO password_reset_tokens", insert_sql)
        self.assertEqual(insert_params[0], 12)

        link = urlsplit(mail.outbox[0].body.splitlines()[-1])
        self.assertEqual(link.path, reverse("password_reset_confirm"))
        browser = Client()
        form = browser.get(f"{link.path}?{link.query}")
        self.assertContains(form, 'name="token"')
        self.assertNotContains(form, 'name="email"')

        self.tenant_cursor.fetchone.return_value = {"id": 21, "user_id": 12, "email": self.email}
        response = browser.post(
            link.path,
            {"token": form.context["token"], "password": self.password, "confirm": self.password},
        )

        self.assertContains(response, "Password reset successful.")
        self.assertEqual(self.master_cursor.execute.call_args.args[1], (self.tenant["id"],))
        lookup, update_password, consume_token = self.tenant_cursor.execute.call_args_list[-3:]
        self.assertIn("expires_at > UTC_TIMESTAMP()", lookup.args[0])
        self.assertIn("FOR UPDATE", lookup.args[0])
        self.assertEqual(lookup.args[1], (insert_params[1],))
        password_hash, user_id = update_password.args[1]
        self.assertEqual(user_id, 12)
        self.assertEqual(check_password(self.password, password_hash), (True, False))
        self.assertEqual(consume_token.args[1], (21,))
        self.tenant_db.begin.assert_called_once()
        self.tenant_db.commit.assert_called_once()

    def test_legacy_link_uses_work_email_when_the_browser_has_no_session(self):
        self.tenant_cursor.fetchone.return_value = {"id": 21, "user_id": 12, "email": self.email}
        link = f"{reverse('password_reset_confirm')}?token={'A' * 43}"

        self.assertContains(self.client.get(link), 'name="email"')
        with patch("core.views_passwordreset.hash_password", return_value="fixture-hash"):
            response = self.client.post(
                link,
                {"email": self.email, "new_password": self.password, "confirm_password": self.password},
            )

        self.assertContains(response, "Password reset successful.")
        self.assertEqual(self.master_cursor.execute.call_args.args[1], ("@example.com",))
        self.tenant_db.commit.assert_called_once()

    def test_unavailable_token_displays_an_error_without_updating_the_user(self):
        self.tenant_cursor.fetchone.return_value = None
        response = self.client.post(
            reverse("password_reset_confirm"),
            {"token": "A" * 43, "email": self.email, "password": self.password, "confirm": self.password},
            follow=True,
        )

        self.assertContains(response, "This reset link is invalid, expired, or has already been used.")
        self.tenant_cursor.execute.assert_called_once()
        self.tenant_db.commit.assert_not_called()

    def test_tenant_credentials_fall_back_to_the_mysql_registry(self):
        credentials = resolve_tenant_credentials(tenant_key=self.tenant["db_name"])

        self.assertEqual(credentials["database"], self.tenant["db_name"])
        self.assertEqual(credentials["user"], self.tenant["db_user"])
        self.master_cursor.execute.assert_called_once()


@override_settings(
    SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
    TWILIO_ACCOUNT_SID="AC_fixture",
    TWILIO_API_KEY="SK_fixture",
    TWILIO_API_SECRET="fixture-secret",
    TWILIO_MESSAGING_SERVICE_SID="MG_fixture",
)
class ChangePasswordTests(SimpleTestCase):
    email = "user@example.com"
    current_password = "Current-password-42"
    new_password = "New-password-73"
    phone = "+1 (202) 555-0102"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.current_hash = hash_password(cls.current_password)

    def setUp(self):
        session = self.client.session
        session["user"] = {"id": 12, "email": self.email}
        session["member_id"] = 34
        session.save()
        self.client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.account = {"id": 12, "password_hash": self.current_hash, "phone": self.phone}
        self.cursor.fetchone.side_effect = [self.account, {}]
        self.cursor.rowcount = 1
        self.url = reverse("change_password")

        connector = patch("core.views_permissions.get_tenant_conn", return_value=self.connection)
        sms_client = patch("core.sms.urlopen")
        template_context = patch.multiple(
            "core.context_processors",
            get_tenant_work_types=Mock(return_value=[]),
            check_is_admin=Mock(return_value=False),
            get_user_permissions=Mock(return_value=set()),
        )
        self.sms_client = sms_client.start()
        for mock_patch in (connector, template_context):
            mock_patch.start()
            self.addCleanup(mock_patch.stop)
        self.addCleanup(sms_client.stop)

    def submit_change(self, **overrides):
        data = {
            "current_password": self.current_password,
            "new_password": self.new_password,
            "confirm_password": self.new_password,
        }
        return self.client.post(self.url, {**data, **overrides}, follow=True)

    def assert_sms_body(self, message):
        self.sms_client.assert_called_once()
        sms_request = self.sms_client.call_args.args[0]
        self.assertEqual(sms_request.get_method(), "POST")
        self.assertEqual(
            parse_qs(sms_request.data.decode("ascii")),
            {"To": ["+12025550102"], "MessagingServiceSid": ["MG_fixture"], "Body": [message]},
        )

    def test_committed_change_has_one_confirmation_and_sms_for_the_signed_in_account(self):
        response = self.submit_change()

        self.assertContains(response, "Your password was changed successfully.", count=1)
        self.assertNotContains(self.client.get(self.url), "Your password was changed successfully.")
        self.assertEqual(self.cursor.execute.call_args_list[0].args[1], (self.email,))
        new_hash, updated_user_id, old_hash = self.cursor.execute.call_args.args[1]
        self.assertEqual(updated_user_id, 12)
        self.assertEqual(old_hash, self.current_hash)
        self.assertEqual(check_password(self.new_password, new_hash), (True, False))
        self.connection.commit.assert_called_once()
        self.assert_sms_body("Your Trackline password was changed successfully.")

    def test_incorrect_current_password_has_a_failure_notice_and_sms(self):
        response = self.submit_change(current_password="Incorrect-password-42")

        banner = "<strong>Your password was not changed.</strong>"
        self.assertContains(response, banner, count=1, html=True)
        self.assertNotContains(self.client.get(self.url), banner, html=True)
        self.assertContains(response, "The current password is incorrect.")
        self.cursor.execute.assert_called_once()
        self.connection.commit.assert_not_called()
        self.assert_sms_body("Your Trackline password was not changed.")

    def test_reusing_the_current_password_reports_no_change(self):
        response = self.submit_change(new_password=self.current_password, confirm_password=self.current_password)

        self.assertContains(response, "Your password was not changed.")
        self.assertContains(response, "Choose a new password that differs from your current password.")
        self.connection.commit.assert_not_called()
        self.assert_sms_body("Your Trackline password was not changed.")

    def test_update_without_a_matching_row_has_a_failure_notice_and_sms(self):
        self.cursor.rowcount = 0
        response = self.submit_change()

        self.assertContains(response, "Your password was not changed.")
        self.connection.commit.assert_not_called()
        self.assert_sms_body("Your Trackline password was not changed.")

    def test_sms_timeout_does_not_change_a_successful_result(self):
        self.sms_client.side_effect = TimeoutError
        with self.assertLogs("project_management", "WARNING"):
            response = self.submit_change()

        self.assertContains(response, "Your password was changed successfully.")
        self.connection.commit.assert_called_once()


@override_settings(
    SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class ProfilePhotoTests(SimpleTestCase):
    def setUp(self):
        self.url = reverse("profile_edit")
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value
        self.cursor.__enter__.return_value = self.cursor
        self.cursor.rowcount = 1

        session = self.client.session
        session["user"] = {"email": "user@example.com"}
        session["member_id"] = 12
        session["member_name"] = "Test User"
        session["profile_photo"] = "profile_photos/previous.png"
        session.save()
        self.client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

        connector = patch("core.views.get_tenant_conn", return_value=self.connection)
        template_context = patch.multiple(
            "core.context_processors",
            get_tenant_work_types=Mock(return_value=[]),
            check_is_admin=Mock(return_value=False),
            get_user_permissions=Mock(return_value=set()),
        )
        for mock_patch in (connector, template_context):
            mock_patch.start()
            self.addCleanup(mock_patch.stop)

    def upload_photo(self, upload):
        return self.client.post(
            self.url,
            {"action": "upload_photo", "profile_photo": upload},
            HTTP_ACCEPT="application/json",
        )

    def test_photo_upload_saves_a_new_url_and_refreshes_the_header(self):
        first = self.upload_photo(profile_photo_upload())
        self.assertEqual(first.status_code, 200)
        second = self.upload_photo(profile_photo_upload())
        self.assertEqual(second.status_code, 200)
        self.assertNotEqual(first.json()["photo_url"], second.json()["photo_url"])

        photo_path = self.client.session["profile_photo"]
        photo_url = default_storage.url(photo_path)
        self.assertEqual(second.json()["photo_url"], photo_url)
        self.assertTrue(default_storage.exists(photo_path))
        self.assertEqual(self.connection.commit.call_count, 2)
        self.assertEqual(self.cursor.execute.call_args.args[1], (photo_path, 12))

        self.cursor.fetchone.side_effect = [{"profile_photo": photo_path}, None]
        response = self.client.get(self.url)
        self.assertContains(response, f'src="{photo_url}"', count=3)

    def test_invalid_upload_keeps_the_current_photo(self):
        upload = SimpleUploadedFile("avatar.png", b"not an image", content_type="image/png")
        response = self.upload_photo(upload)

        self.assertEqual(response.status_code, 400)
        self.assertIn("valid image", response.json()["error"])
        self.assertEqual(self.client.session["profile_photo"], "profile_photos/previous.png")
        self.cursor.execute.assert_not_called()
        self.connection.commit.assert_not_called()

    def test_failed_photo_update_rolls_back_and_removes_the_unsaved_file(self):
        self.cursor.rowcount = 0
        response = self.upload_photo(profile_photo_upload())

        self.assertEqual(response.status_code, 400)
        photo_path = self.cursor.execute.call_args.args[1][0]
        self.assertFalse(default_storage.exists(photo_path))
        self.assertEqual(self.client.session["profile_photo"], "profile_photos/previous.png")
        self.connection.rollback.assert_called_once()

    def test_profile_save_passes_a_null_birth_date_when_the_field_is_blank(self):
        response = self.client.post(self.url, {"first_name": "Test", "last_name": "User", "dob": ""})

        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)
        update_sql, params = self.cursor.execute.call_args_list[0].args
        self.assertIn("UPDATE members", update_sql)
        self.assertIsNone(params[5])
        self.assertEqual(self.client.session["profile_photo"], "profile_photos/previous.png")
        self.connection.commit.assert_called_once()


def profile_photo_upload():
    content = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(content, format="PNG")
    return SimpleUploadedFile("avatar.png", content.getvalue(), content_type="image/png")
