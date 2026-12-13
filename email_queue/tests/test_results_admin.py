from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from email_queue.admin import email_results
from email_queue.models import EmailClick, QueuedEmail


class EmailResultsTest(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.url = reverse("admin:email_queue_emailclick_results")
        self.staff = get_user_model().objects.create_user(username="staff", password="x", is_staff=True)

    def _email(self, email_type, to, days_ago=1, status="sent", clicks=0):
        email = QueuedEmail.objects.create(
            email_type=email_type,
            to_email=to,
            status=status,
            sent_at=self.now - timedelta(days=days_ago) if status == "sent" else None,
        )
        for _ in range(clicks):
            EmailClick.objects.create(queued_email=email, landing_url="/")
        return email

    def _login(self, *codenames):
        self.staff.user_permissions.set(Permission.objects.filter(codename__in=codenames))
        self.client.force_login(self.staff)

    def test_counts_sent_clicked_and_total_clicks_per_type(self):
        self._email("promo", "a@example.com", clicks=3)
        self._email("promo", "b@example.com", clicks=1)
        self._email("promo", "c@example.com")
        self._email("promo", "d@example.com")
        self._email("promo", "e@example.com", status="queued")
        self._email("promo", "f@example.com", status="failed")
        self._email("welcome", "a@example.com")

        rows = {row["email_type"]: row for row in email_results()}

        self.assertEqual(list(rows), ["promo", "welcome"])  # most sent first
        self.assertEqual((rows["promo"]["sent"], rows["promo"]["clicked"], rows["promo"]["clicks"]), (4, 2, 4))
        self.assertEqual(rows["promo"]["click_rate"], 50)
        self.assertEqual((rows["welcome"]["sent"], rows["welcome"]["clicked"], rows["welcome"]["clicks"]), (1, 0, 0))

    def test_since_limits_to_emails_sent_in_the_period(self):
        self._email("promo", "a@example.com", days_ago=2, clicks=1)
        self._email("promo", "b@example.com", days_ago=40, clicks=1)

        (row,) = email_results(since=self.now - timedelta(days=30))

        self.assertEqual((row["sent"], row["clicked"]), (1, 1))
        self.assertEqual(email_results()[0]["sent"], 2)

    def test_page_shows_the_last_30_days_by_default(self):
        self._email("promo", "a@example.com", days_ago=2, clicks=1)
        self._email("promo", "b@example.com", days_ago=2)
        self._email("old_promo", "c@example.com", days_ago=40)
        self._login("view_emailclick")

        response = self.client.get(self.url)

        self.assertContains(response, "<td>promo</td>", html=True)
        self.assertContains(response, "50.0%")
        self.assertNotContains(response, "old_promo")
        self.assertContains(response, "<strong>Last 30 days</strong>", html=True)

    def test_page_can_show_all_time_and_ignores_an_unknown_period(self):
        self._email("old_promo", "c@example.com", days_ago=400)
        self._login("view_emailclick")

        self.assertContains(self.client.get(self.url, {"period": "all"}), "old_promo")
        response = self.client.get(self.url, {"period": "nonsense"})
        self.assertNotContains(response, "old_promo")
        self.assertContains(response, "No emails were sent in this period.")

    def test_page_needs_permission_to_view_email_clicks(self):
        self._login()
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_page_needs_a_staff_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_email_clicks_list_links_to_the_page(self):
        self._login("view_emailclick")
        response = self.client.get(reverse("admin:email_queue_emailclick_changelist"))
        self.assertContains(response, f'<a href="{self.url}">Email results</a>', html=True)
