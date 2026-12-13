import os
from collections import Counter
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from email_queue.admin import email_results
from email_queue.models import EmailClick, QueuedEmail
from email_queue.rendering import render_email
from email_queue.sending import send_queued_email
from email_queue.types import EmailTypeConfig, EmailVersion
from email_queue.versions import pick_version, version_names

TEST_TEMPLATES = [
    {**settings.TEMPLATES[0], "DIRS": [os.path.join(os.path.dirname(__file__), "templates")]},
]
EMAIL_TYPES = {
    "versioned_promo": EmailTypeConfig(
        subject="Long subject for {{ user_name }}",
        category="marketing",
        require_verified_email=False,
        versions={
            "new_subject": EmailVersion(subject="New subject for {{ user_name }}"),
            "short": EmailVersion(subject="Short subject", template="versioned_promo_short"),
        },
    ),
    "plain": EmailTypeConfig(subject="Plain", category="marketing", require_verified_email=False),
}


def with_email_types(types=EMAIL_TYPES):
    return override_settings(
        TEMPLATES=TEST_TEMPLATES,
        EMAIL_QUEUE_TYPES=types,
        EMAIL_QUEUE_BASE_URL="https://example.com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )


class EmailVersionConfigTest(TestCase):
    def test_a_version_must_change_something(self):
        with self.assertRaises(ValueError):
            EmailVersion()

    def test_version_names_are_checked(self):
        for name in ["original", "Has Spaces", "", "x" * 51]:
            with self.assertRaises(ValueError, msg=name):
                EmailTypeConfig(subject="s", versions={name: EmailVersion(subject="t")})

    def test_a_version_must_be_an_email_version(self):
        with self.assertRaises(ValueError):
            EmailTypeConfig(subject="s", versions={"b": "Another subject"})


@with_email_types()
class PickVersionTest(TestCase):
    def test_original_comes_first(self):
        self.assertEqual(version_names("versioned_promo"), ["original", "new_subject", "short"])
        self.assertEqual(version_names("plain"), ["original"])
        self.assertEqual(version_names("not_a_type"), ["original"])

    def test_a_type_with_no_other_versions_is_not_marked(self):
        self.assertEqual(pick_version("plain"), "")

    def test_every_version_is_picked_about_equally(self):
        picks = Counter(pick_version("versioned_promo") for _ in range(3000))
        self.assertEqual(set(picks), {"original", "new_subject", "short"})
        for count in picks.values():
            self.assertTrue(850 < count < 1150, picks)


@with_email_types()
class RenderVersionTest(TestCase):
    context = {"user_name": "Ann"}

    def test_original(self):
        for version in ["", "original"]:
            rendered = render_email("versioned_promo", self.context, version=version)
            self.assertEqual(rendered["subject"], "Long subject for Ann")
            self.assertEqual(rendered["text_body"].strip(), "Long text for Ann.")
            self.assertIn("Long html for Ann.", rendered["html_body"])

    def test_a_version_that_only_changes_the_subject_keeps_the_templates(self):
        rendered = render_email("versioned_promo", self.context, version="new_subject")
        self.assertEqual(rendered["subject"], "New subject for Ann")
        self.assertEqual(rendered["text_body"].strip(), "Long text for Ann.")

    def test_a_version_with_its_own_templates(self):
        rendered = render_email("versioned_promo", self.context, email_id=7, version="short")
        self.assertEqual(rendered["subject"], "Short subject")
        self.assertEqual(rendered["text_body"].strip(), "Short text for Ann.")
        self.assertIsNone(rendered["html_body"])  # this version has no body.html

    def test_subject_override_in_the_context_still_wins(self):
        rendered = render_email("versioned_promo", {**self.context, "subject_override": "Forced"}, version="short")
        self.assertEqual(rendered["subject"], "Forced")

    def test_unknown_version(self):
        with self.assertRaises(ValueError):
            render_email("versioned_promo", self.context, version="gone")


@with_email_types()
class SendVersionTest(TestCase):
    def _queue(self, email_type="versioned_promo", **fields):
        return QueuedEmail.objects.create(
            to_email="ann@example.com", email_type=email_type, context={"user_name": "Ann"}, **fields
        )

    def test_the_version_is_picked_when_sent_and_recorded(self):
        email = self._queue()
        self.assertEqual(email.version, "")

        with patch("email_queue.email_tests.random.choice", return_value="short"):
            self.assertTrue(send_queued_email(email))

        email.refresh_from_db()
        self.assertEqual((email.status, email.version), ("sent", "short"))
        self.assertEqual(mail.outbox[0].subject, "Short subject")
        self.assertIn("Short text for Ann.", mail.outbox[0].body)

    def test_the_original_is_recorded_as_original(self):
        email = self._queue()
        with patch("email_queue.email_tests.random.choice", return_value="original"):
            send_queued_email(email)
        email.refresh_from_db()
        self.assertEqual(email.version, "original")
        self.assertEqual(mail.outbox[0].subject, "Long subject for Ann")

    def test_a_retry_keeps_the_version_of_the_first_attempt(self):
        email = self._queue(version="new_subject", status="failed")
        with patch("email_queue.email_tests.random.choice", return_value="short"):
            send_queued_email(email)
        email.refresh_from_db()
        self.assertEqual(email.version, "new_subject")
        self.assertEqual(mail.outbox[0].subject, "New subject for Ann")

    def test_a_version_removed_from_settings_is_picked_again(self):
        email = self._queue(version="gone", status="failed")
        with patch("email_queue.email_tests.random.choice", return_value="short"):
            send_queued_email(email)
        email.refresh_from_db()
        self.assertEqual((email.status, email.version), ("sent", "short"))

    def test_a_type_with_no_other_versions_stays_blank(self):
        email = self._queue(email_type="versioned_promo")
        types = {"versioned_promo": EmailTypeConfig(subject="Only one", require_verified_email=False)}
        with with_email_types(types):
            send_queued_email(email)
        email.refresh_from_db()
        self.assertEqual((email.status, email.version), ("sent", ""))
        self.assertEqual(mail.outbox[0].subject, "Only one")


@with_email_types()
class VersionResultsTest(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_superuser(username="admin", password="x")
        self.client.force_login(self.staff)

    def _sent(self, version, to, clicks=0, email_type="versioned_promo"):
        from django.utils import timezone

        email = QueuedEmail.objects.create(
            email_type=email_type, to_email=to, status="sent", sent_at=timezone.now(), version=version
        )
        for _ in range(clicks):
            EmailClick.objects.create(queued_email=email, landing_url="/")
        return email

    def test_one_row_per_version_original_first(self):
        self._sent("short", "a@example.com", clicks=2)
        self._sent("short", "b@example.com")
        self._sent("original", "c@example.com", clicks=1)
        self._sent("", "d@example.com")  # sent before the type had versions
        for n in range(5):
            self._sent("", f"p{n}@example.com", email_type="plain")

        rows = [(r["email_type"], r["version"], r["sent"], r["clicked"]) for r in email_results()]

        self.assertEqual(
            rows,
            [
                ("plain", "", 5, 0),
                ("versioned_promo", "original", 1, 1),
                ("versioned_promo", "short", 2, 1),
                ("versioned_promo", "", 1, 0),
            ],
        )

    def test_page_shows_versions(self):
        self._sent("short", "a@example.com", clicks=1)
        self._sent("", "d@example.com")
        self._sent("gone", "e@example.com")
        self._sent("", "p@example.com", email_type="plain")

        response = self.client.get(reverse("admin:email_queue_emailclick_results"))

        self.assertContains(response, "<td>short</td>", html=True)
        self.assertContains(response, "(before it had versions)")
        self.assertContains(response, "gone (no longer in settings)")
        self.assertContains(response, "status__exact=sent&amp;email_type=versioned_promo&amp;version=short")

    def test_preview_shows_the_sent_version_and_can_show_another(self):
        email = self._sent("short", "a@example.com")
        QueuedEmail.objects.filter(pk=email.pk).update(context={"user_name": "Ann"})
        url = reverse("admin:email_queue_queuedemail_preview", args=[email.pk])

        response = self.client.get(url)
        self.assertContains(response, "Short subject")
        self.assertContains(response, "(sent as short)")

        response = self.client.get(url, {"version": "new_subject"})
        self.assertContains(response, "New subject for Ann")
        self.assertContains(self.client.get(url, {"version": "nonsense"}), "Long subject for Ann")
