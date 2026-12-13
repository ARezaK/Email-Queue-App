from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from email_queue.models import EmailClick, QueuedEmail
from email_queue.planning import email_history, emails_per_version, plan_rows
from email_queue.types import EmailTypeConfig, EmailVersion

EMAIL_TYPES = {
    "promo": EmailTypeConfig(
        subject="Promo",
        versions={"b": EmailVersion(subject="B"), "c": EmailVersion(subject="C")},
    ),
    "plain": EmailTypeConfig(subject="Plain"),
}


class EmailsPerVersionTest(TestCase):
    def test_matches_the_usual_two_proportion_numbers(self):
        # 10% against 15% and 10% against 20%, 95% confidence, 80% power
        self.assertAlmostEqual(emails_per_version(0.10, 0.5), 683, delta=5)
        self.assertAlmostEqual(emails_per_version(0.10, 1.0), 197, delta=5)
        # 5% against 5.5%
        self.assertAlmostEqual(emails_per_version(0.05, 0.1), 31_200, delta=300)

    def test_a_smaller_difference_needs_more_emails(self):
        needed = [emails_per_version(0.05, difference) for difference in (1.0, 0.5, 0.2, 0.1)]
        self.assertEqual(needed, sorted(needed))

    def test_more_versions_need_more_emails_each(self):
        self.assertGreater(emails_per_version(0.05, 0.2, versions=3), emails_per_version(0.05, 0.2, versions=2))

    def test_nothing_to_compare(self):
        self.assertIsNone(emails_per_version(0.6, 1.0))  # 120% is not a click rate
        self.assertIsNone(emails_per_version(0, 0.2))
        self.assertIsNone(emails_per_version(0.05, 0))
        self.assertIsNone(emails_per_version(0.05, 0.2, versions=1))


class PlanRowsTest(TestCase):
    def test_weeks_and_what_is_left_of_a_one_off_send(self):
        rows = {row["percent"]: row for row in plan_rows(0.05, versions=2, per_week=1000, total=24_850)}

        row = rows[50]
        self.assertEqual(row["in_all"], 2 * row["per_version"])
        self.assertAlmostEqual(row["weeks"], row["in_all"] / 1000)
        self.assertTrue(row["fits_in_total"])
        self.assertEqual(row["left_for_winner"], 24_850 - row["in_all"])
        # finding 5% against 5.5% takes more emails than the whole send
        self.assertFalse(rows[10]["fits_in_total"])
        self.assertIsNone(rows[10]["left_for_winner"])

    def test_without_volume_or_total(self):
        row = plan_rows(0.05)[0]
        self.assertIsNone(row["weeks"])
        self.assertIsNone(row["fits_in_total"])


@override_settings(EMAIL_QUEUE_TYPES=EMAIL_TYPES)
class EmailHistoryTest(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def _sent(self, count, days_ago, clicked=0, email_type="promo"):
        for n in range(count):
            email = QueuedEmail.objects.create(
                email_type=email_type,
                to_email=f"{days_ago}-{n}@example.com",
                status="sent",
                sent_at=self.now - timedelta(days=days_ago),
            )
            if n < clicked:
                EmailClick.objects.create(queued_email=email, landing_url="/")
                EmailClick.objects.create(queued_email=email, landing_url="/again")

    def test_click_rate_leaves_out_emails_too_new_to_judge_and_too_old(self):
        self._sent(40, days_ago=10, clicked=4)
        self._sent(10, days_ago=1, clicked=0)  # still inside the 3 day click window
        self._sent(10, days_ago=200, clicked=10)
        self._sent(10, days_ago=10, clicked=10, email_type="plain")

        history = email_history("promo", now=self.now)

        self.assertEqual((history["sent"], history["clicked"]), (40, 4))
        self.assertAlmostEqual(history["click_rate"], 0.10)

    @override_settings(EMAIL_QUEUE_CLICK_WINDOW_DAYS=0)
    def test_click_window_can_be_changed(self):
        self._sent(40, days_ago=1, clicked=4)
        self.assertEqual(email_history("promo", now=self.now)["sent"], 40)

    def test_too_little_history_gives_no_click_rate(self):
        self._sent(5, days_ago=10, clicked=5)
        self.assertIsNone(email_history("promo", now=self.now)["click_rate"])

    def test_weekly_volume_over_the_last_eight_weeks(self):
        self._sent(80, days_ago=56 - 1)
        self._sent(80, days_ago=5)
        self._sent(500, days_ago=100)
        self.assertAlmostEqual(email_history("promo", now=self.now)["per_week"], 160 / (55 / 7), places=1)

    def test_weekly_volume_of_an_email_that_started_this_week(self):
        self._sent(30, days_ago=2)
        self.assertAlmostEqual(email_history("promo", now=self.now)["per_week"], 30)

    def test_nothing_sent(self):
        history = email_history("promo", now=self.now)
        self.assertEqual((history["sent"], history["click_rate"], history["per_week"]), (0, None, None))


@override_settings(EMAIL_QUEUE_TYPES=EMAIL_TYPES)
class PlanPageTest(TestCase):
    def setUp(self):
        self.url = reverse("admin:email_queue_emailclick_plan")
        self.staff = get_user_model().objects.create_user(username="staff", password="x", is_staff=True)
        self.staff.user_permissions.set(Permission.objects.filter(codename="view_emailclick"))
        self.client.force_login(self.staff)

    def test_fills_the_form_from_the_email_types_history(self):
        now = timezone.now()
        for n in range(50):
            email = QueuedEmail.objects.create(
                email_type="promo", to_email=f"{n}@example.com", status="sent", sent_at=now - timedelta(days=10)
            )
            if n < 5:
                EmailClick.objects.create(queued_email=email, landing_url="/")

        response = self.client.get(self.url, {"email_type": "promo"})

        self.assertContains(response, "50 of these were sent and 5 were clicked")
        self.assertContains(response, 'name="rate" id="plan-rate" step="any" min="0.01" max="99" value="10.0"')
        # promo has three versions in its settings
        self.assertContains(response, 'name="versions" id="plan-versions" min="2" max="10" value="3"')
        self.assertContains(response, "10.0% against 15.0%")

    def test_typed_numbers_win_and_a_one_off_send_shows_what_is_left(self):
        response = self.client.get(self.url, {"rate": "5", "versions": "2", "total": "24850", "per_week": "1000"})

        each = emails_per_version(0.05, 0.5)
        self.assertContains(response, "5.0% against 7.5%")
        self.assertContains(response, f"<td style=\"text-align: right;\">{each:,}</td>", html=True)
        self.assertContains(response, f"{24_850 - 2 * each:,}")
        self.assertContains(response, "the send is too small")
        self.assertContains(response, "Weeks at 1,000 a week")

    def test_too_little_history_asks_for_a_click_rate(self):
        QueuedEmail.objects.create(
            email_type="plain", to_email="a@example.com", status="sent", sent_at=timezone.now() - timedelta(days=10)
        )
        response = self.client.get(self.url, {"email_type": "plain"})
        self.assertContains(response, "too few to take a click rate from")
        self.assertNotContains(response, 'id="email-plan"')

    def test_nonsense_in_the_address_is_ignored(self):
        response = self.client.get(self.url, {"email_type": "nope", "rate": "abc", "versions": "99", "total": "-5"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pick an email type or type in a click rate")

    def test_needs_permission_to_view_email_clicks(self):
        self.staff.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_results_page_links_to_the_plan_for_each_type(self):
        QueuedEmail.objects.create(email_type="promo", to_email="a@example.com", status="sent", sent_at=timezone.now())
        response = self.client.get(reverse("admin:email_queue_emailclick_results"))
        self.assertContains(response, f'<a href="{self.url}?email_type=promo">plan a test</a>', html=True)
