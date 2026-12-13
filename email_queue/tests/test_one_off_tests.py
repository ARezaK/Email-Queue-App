import os
from datetime import timedelta
from io import StringIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from email_queue import email_tests
from email_queue.email_tests import judge_portion_counts
from email_queue.models import EmailClick, EmailTest, QueuedEmail
from email_queue.sending import send_queued_email
from email_queue.types import EmailTypeConfig, EmailVersion
from email_queue.versions import pick_version

TEST_TEMPLATES = [
    {**settings.TEMPLATES[0], "DIRS": [os.path.join(os.path.dirname(__file__), "templates")]},
]
EMAIL_TYPES = {
    "versioned_promo": EmailTypeConfig(
        subject="Long subject",
        require_verified_email=False,
        versions={"short": EmailVersion(subject="Short subject", template="versioned_promo_short")},
    ),
    "plain": EmailTypeConfig(subject="Plain", require_verified_email=False),
}
with_email_types = override_settings(
    TEMPLATES=TEST_TEMPLATES,
    EMAIL_QUEUE_TYPES=EMAIL_TYPES,
    EMAIL_QUEUE_BASE_URL="https://example.com",
    DEFAULT_FROM_EMAIL="noreply@example.com",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)


class JudgePortionCountsTest(TestCase):
    def test_a_better_version_wins(self):
        judged = judge_portion_counts({"original": (3800, 76), "b": (3800, 118)})
        self.assertEqual((judged["outcome"], judged["winner"]), ("won", "b"))
        self.assertGreater(judged["versions"]["b"]["confidence"], 0.95)

    def test_this_one_look_test_passes_where_the_daily_one_would_not_yet(self):
        # 2% against 3% on the planner's size for that difference: found here
        counts = {"original": (3823, 76), "b": (3823, 115)}
        self.assertEqual(judge_portion_counts(counts)["winner"], "b")
        self.assertEqual(email_tests.judge_counts(counts, 0.10)["outcome"], "running")

    def test_nothing_shown_keeps_the_original(self):
        judged = judge_portion_counts({"original": (3800, 76), "b": (3800, 84)})
        self.assertEqual((judged["outcome"], judged["winner"]), ("no_difference", ""))
        self.assertIn("original is kept", judged["note"])

    def test_original_wins_when_the_other_is_worse(self):
        judged = judge_portion_counts({"original": (3800, 118), "b": (3800, 76)})
        self.assertEqual((judged["outcome"], judged["winner"]), ("won", "original"))

    def test_no_clicks_at_all_keeps_the_original(self):
        self.assertEqual(judge_portion_counts({"original": (100, 0), "b": (100, 0)})["outcome"], "no_difference")

    def test_three_versions_share_the_allowed_error(self):
        two = judge_portion_counts({"original": (3800, 76), "b": (3800, 104)})
        three = judge_portion_counts({"original": (3800, 76), "b": (3800, 104), "c": (3800, 76)})
        self.assertEqual(two["winner"], "b")
        self.assertEqual(three["outcome"], "no_difference")


@with_email_types
class OneOffSendTest(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def _queue(self, count, email_type="versioned_promo", minutes_apart=10, start=None):
        start = start or self.now - timedelta(days=30)
        return QueuedEmail.objects.bulk_create(
            QueuedEmail(
                email_type=email_type,
                to_email=f"{email_type}{n}@example.com",
                context={"user_name": "Ann"},
                scheduled_for=start + timedelta(minutes=minutes_apart * n),
            )
            for n in range(count)
        )

    def _run_sender(self):
        call_command("send_queued_emails", "--rate-limit=100000", stdout=StringIO())

    def _counts(self, email_type="versioned_promo"):
        sent = QueuedEmail.objects.filter(email_type=email_type, status="sent")
        return {
            "original": sent.filter(version="original").count(),
            "short": sent.filter(version="short").count(),
            "queued": QueuedEmail.objects.filter(email_type=email_type, status="queued").count(),
        }

    def _age_sent_emails(self, days, click_short=0):
        """Pretend the test emails went out `days` ago, and that some of the short ones were clicked."""
        QueuedEmail.objects.filter(status="sent").update(sent_at=self.now - timedelta(days=days))
        EmailTest.objects.update(started_at=self.now - timedelta(days=days + 1), judged_at=None)
        for email in QueuedEmail.objects.filter(status="sent", version="short")[:click_short]:
            EmailClick.objects.create(queued_email=email, landing_url="/")

    def test_each_version_gets_exactly_its_test_emails_then_the_rest_is_held(self):
        self._queue(30)
        self._queue(3, email_type="plain")
        test = email_tests.start_test("versioned_promo", test_portion=5)

        self._run_sender()

        self.assertEqual(self._counts(), {"original": 5, "short": 5, "queued": 20})
        test.refresh_from_db()
        self.assertEqual(test.status, "running")
        self.assertIsNotNone(test.held_since)
        self.assertEqual(test.judgements.filter(kind="held").count(), 1)
        # other email types are not held
        self.assertEqual(QueuedEmail.objects.filter(email_type="plain", status="sent").count(), 3)
        # and no attempt was counted against the held emails
        self.assertEqual(QueuedEmail.objects.filter(status="queued", attempt_count__gt=0).count(), 0)

    def test_held_emails_stay_held_on_later_runs_and_when_sent_by_hand(self):
        self._queue(30)
        email_tests.start_test("versioned_promo", test_portion=5)
        self._run_sender()

        self._run_sender()
        held = QueuedEmail.objects.filter(status="queued").first()
        self.assertFalse(send_queued_email(held))

        held.refresh_from_db()
        self.assertEqual((held.status, held.attempt_count), ("queued", 0))
        self.assertEqual(self._counts()["queued"], 20)

    def test_not_judged_until_the_test_emails_have_had_their_days(self):
        self._queue(30)
        test = email_tests.start_test("versioned_promo", test_portion=5)
        self._run_sender()
        self._age_sent_emails(days=1, click_short=5)

        self._run_sender()

        test.refresh_from_db()
        self.assertEqual(test.status, "running")
        self.assertIn("days to be clicked", test.judgements.filter(kind="judged").first().note)
        self.assertEqual(self._counts()["queued"], 20)

    def test_winner_goes_to_the_rest_of_the_send(self):
        self._queue(60)
        test = email_tests.start_test("versioned_promo", test_portion=20)
        self._run_sender()
        self._age_sent_emails(days=4, click_short=15)

        mail.outbox.clear()
        self._run_sender()  # judges, releases, and sends the rest: they were held only for a moment

        test.refresh_from_db()
        self.assertEqual((test.status, test.winner), ("won", "short"))
        self.assertEqual(test.judgements.filter(kind="released").count(), 1)
        self.assertIn("20 emails were waiting", test.judgements.get(kind="released").note)

        self.assertEqual(self._counts(), {"original": 20, "short": 40, "queued": 0})
        self.assertEqual({message.subject for message in mail.outbox}, {"Short subject"})

    def test_original_goes_to_the_rest_when_nothing_is_shown(self):
        self._queue(60)
        test = email_tests.start_test("versioned_promo", test_portion=20)
        self._run_sender()
        self._age_sent_emails(days=4, click_short=1)

        self._run_sender()

        test.refresh_from_db()
        self.assertEqual((test.status, test.winner), ("no_difference", ""))
        self.assertEqual(self._counts(), {"original": 40, "short": 20, "queued": 0})

    def test_release_keeps_the_spacing_the_send_was_queued_with(self):
        self._queue(40, minutes_apart=15, start=self.now - timedelta(hours=10))
        test = email_tests.start_test("versioned_promo", test_portion=5)
        self._run_sender()
        waiting = list(QueuedEmail.objects.filter(status="queued").order_by("scheduled_for"))
        before = [email.scheduled_for for email in waiting]
        EmailTest.objects.filter(pk=test.pk).update(held_since=self.now - timedelta(days=4))
        test.refresh_from_db()

        email_tests.stop_test(test)

        after = list(QueuedEmail.objects.filter(status="queued").order_by("scheduled_for"))
        moved = {(new.scheduled_for - old).days for new, old in zip(after, before)}
        self.assertEqual(moved, {4})
        gaps = {b.scheduled_for - a.scheduled_for for a, b in zip(after, after[1:])}
        self.assertEqual(gaps, {timedelta(minutes=15)})

    def test_setting_a_winner_by_hand_releases_the_rest(self):
        self._queue(30)
        test = email_tests.start_test("versioned_promo", test_portion=5)
        self._run_sender()
        test.refresh_from_db()

        email_tests.set_winner(test, "short")

        self.assertFalse(email_tests.holding("versioned_promo"))
        self.assertEqual(pick_version("versioned_promo"), "short")
        self.assertEqual(test.judgements.filter(kind="released").count(), 1)

    def test_a_test_with_no_portion_never_holds(self):
        self._queue(30)
        email_tests.start_test("versioned_promo")
        self._run_sender()
        counts = self._counts()
        self.assertEqual(counts["queued"], 0)
        self.assertEqual(counts["original"] + counts["short"], 30)


@with_email_types
class StartOneOffTestFromPlanTest(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="admin", password="x")
        self.client.force_login(self.admin)
        self.plan_url = reverse("admin:email_queue_emailclick_plan")
        self.start_url = reverse("admin:email_queue_emailtest_start")

    def test_plan_rows_offer_to_start_the_test(self):
        response = self.client.get(self.plan_url, {"email_type": "versioned_promo", "rate": "2", "total": "24850"})
        each = email_tests.emails_per_version(0.02, 0.5)
        self.assertContains(response, f'name="test_portion" value="{each}"')
        self.assertContains(response, f"Start the test with {each:,} per version")
        # 2% against 2.2% needs more than the whole send, so that row has no button
        self.assertNotContains(response, f'value="{email_tests.emails_per_version(0.02, 0.1)}"')

    def test_no_button_without_a_total_or_for_a_type_with_no_versions(self):
        response = self.client.get(self.plan_url, {"email_type": "versioned_promo", "rate": "2"})
        self.assertNotContains(response, "Start the test with")
        response = self.client.get(self.plan_url, {"email_type": "plain", "rate": "2", "total": "24850"})
        self.assertNotContains(response, "Start the test with")

    def test_starting_stops_a_running_test_and_logs_who(self):
        old = email_tests.start_test("versioned_promo")

        response = self.client.post(self.start_url, {"email_type": "versioned_promo", "test_portion": "3823"})

        old.refresh_from_db()
        new = email_tests.current_test("versioned_promo")
        self.assertEqual(old.status, "stopped")
        self.assertEqual((new.status, new.test_portion), ("running", 3823))
        self.assertEqual(new.judgements.get(kind="started").by, self.admin)
        self.assertRedirects(response, reverse("admin:email_queue_emailtest_change", args=[new.pk]))

    def test_bad_input_starts_nothing(self):
        self.client.post(self.start_url, {"email_type": "plain", "test_portion": "100"})
        self.client.post(self.start_url, {"email_type": "versioned_promo", "test_portion": "abc"})
        self.assertFalse(EmailTest.objects.exists())

    def test_get_is_refused(self):
        self.assertEqual(self.client.get(self.start_url).status_code, 403)

    def test_test_portion_can_be_changed_on_the_test_page(self):
        test = email_tests.start_test("versioned_promo")
        url = reverse("admin:email_queue_emailtest_change", args=[test.pk])
        self.client.post(url, {"smallest_difference": "0.1", "test_portion": "500", "winner": ""})
        test.refresh_from_db()
        self.assertEqual(test.test_portion, 500)
        self.assertIn("none to 500", test.judgements.get(kind="changed").note)
