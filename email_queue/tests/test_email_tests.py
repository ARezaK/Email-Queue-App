from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from email_queue import email_tests
from email_queue.email_tests import emails_before_judging, judge, judge_counts, version_for_next_email
from email_queue.models import EmailClick, EmailTest, EmailTestJudgement, QueuedEmail
from email_queue.types import EmailTypeConfig, EmailVersion
from email_queue.versions import pick_version

EMAIL_TYPES = {
    "promo": EmailTypeConfig(subject="Promo", versions={"b": EmailVersion(subject="B")}),
    "three": EmailTypeConfig(
        subject="Three", versions={"b": EmailVersion(subject="B"), "c": EmailVersion(subject="C")}
    ),
    "plain": EmailTypeConfig(subject="Plain"),
}


class JudgeCountsTest(TestCase):
    def test_keeps_running_until_every_version_has_enough_emails(self):
        # at a 10% click rate about 200 per version are needed
        needed = emails_before_judging(0.10, 2)
        self.assertTrue(150 < needed < 250, needed)

        judged = judge_counts({"original": (100, 5), "b": (100, 15)}, 0.10)

        self.assertEqual(judged["outcome"], "running")
        self.assertEqual(judged["needed"], needed)
        self.assertIsNone(judged["versions"]["b"]["confidence"])
        self.assertIn("needs", judged["note"])

    def test_no_clicks_or_all_clicked_keeps_running(self):
        self.assertEqual(judge_counts({"original": (500, 0), "b": (500, 0)}, 0.10)["outcome"], "running")
        self.assertEqual(judge_counts({"original": (0, 0), "b": (0, 0)}, 0.10)["outcome"], "running")
        self.assertEqual(judge_counts({"original": (3, 3), "b": (2, 2)}, 0.10)["outcome"], "running")

    def test_a_clearly_better_version_wins(self):
        judged = judge_counts({"original": (1000, 50), "b": (1000, 110)}, 0.10)
        self.assertEqual((judged["outcome"], judged["winner"]), ("won", "b"))
        self.assertGreater(judged["versions"]["b"]["confidence"], 0.95)
        self.assertIsNone(judged["versions"]["original"]["confidence"])

    def test_a_clearly_worse_version_makes_the_original_win(self):
        judged = judge_counts({"original": (1000, 110), "b": (1000, 50)}, 0.10)
        self.assertEqual((judged["outcome"], judged["winner"]), ("won", "original"))

    def test_a_small_lead_is_not_enough(self):
        # 10% against 12% on 1,000 each would pass an ordinary test checked once; it must not pass here
        judged = judge_counts({"original": (1000, 100), "b": (1000, 128)}, 0.10)
        self.assertEqual(judged["outcome"], "running")
        self.assertLess(judged["versions"]["b"]["confidence"], 0.95)

    def test_no_real_difference_needs_a_lot_of_emails(self):
        same = {"original": (2000, 200), "b": (2000, 202)}
        self.assertEqual(judge_counts(same, 0.10)["outcome"], "running")

        many = {"original": (200_000, 20_000), "b": (200_000, 20_050)}
        judged = judge_counts(many, 0.10)
        self.assertEqual((judged["outcome"], judged["winner"]), ("no_difference", ""))
        self.assertGreater(judged["versions"]["b"]["within"], 0.95)

    def test_a_bigger_smallest_difference_gives_up_sooner(self):
        counts = {"original": (5000, 500), "b": (5000, 502)}
        self.assertEqual(judge_counts(counts, 0.10)["outcome"], "running")
        self.assertEqual(judge_counts(counts, 0.30)["outcome"], "no_difference")

    def test_three_versions_the_best_of_the_better_ones_wins(self):
        judged = judge_counts({"original": (2000, 100), "b": (2000, 190), "c": (2000, 230)}, 0.10)
        self.assertEqual((judged["outcome"], judged["winner"]), ("won", "c"))

    def test_three_versions_original_wins_only_when_it_beats_every_other(self):
        counts = {"original": (2000, 230), "b": (2000, 100), "c": (2000, 225)}
        self.assertEqual(judge_counts(counts, 0.10)["outcome"], "running")
        counts["c"] = (2000, 100)
        self.assertEqual(judge_counts(counts, 0.10)["winner"], "original")

    def test_three_versions_need_more_confidence_each(self):
        # this lead wins against one other version but not when the error is shared between two
        two = judge_counts({"original": (1000, 100), "b": (1000, 146)}, 0.10)
        three = judge_counts({"original": (1000, 100), "b": (1000, 146), "c": (1000, 100)}, 0.10)
        self.assertTrue(0.95 < two["versions"]["b"]["confidence"] < 0.975)
        self.assertEqual(two["outcome"], "won")
        self.assertEqual(three["outcome"], "running")


@override_settings(EMAIL_QUEUE_TYPES=EMAIL_TYPES)
class EmailTestFlowTest(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def _sent(self, email_type, version, sent, clicked, days_ago=10):
        emails = QueuedEmail.objects.bulk_create(
            QueuedEmail(
                email_type=email_type,
                to_email=f"{version}-{days_ago}-{n}@example.com",
                status="sent",
                version=version,
                sent_at=self.now - timedelta(days=days_ago),
            )
            for n in range(sent)
        )
        emails = list(QueuedEmail.objects.filter(email_type=email_type, version=version).order_by("id"))[-sent:]
        EmailClick.objects.bulk_create(EmailClick(queued_email=email, landing_url="/") for email in emails[:clicked])

    def _test(self, email_type="promo", days_ago=30, **fields):
        return EmailTest.objects.create(
            email_type=email_type,
            versions=["original", "b"],
            started_at=self.now - timedelta(days=days_ago),
            **fields,
        )

    def test_a_type_with_versions_gets_a_test_on_its_first_email(self):
        version = pick_version("promo")

        test = EmailTest.objects.get()
        self.assertIn(version, ["original", "b"])
        self.assertEqual((test.email_type, test.versions, test.status), ("promo", ["original", "b"], "running"))
        self.assertEqual(test.smallest_difference, 0.10)
        kinds = list(test.judgements.values_list("kind", flat=True))
        self.assertEqual(sorted(kinds), ["judged", "started"])

    def test_a_type_with_no_other_versions_gets_no_test(self):
        self.assertEqual(pick_version("plain"), "")
        self.assertFalse(EmailTest.objects.exists())

    @override_settings(EMAIL_QUEUE_TEST_SMALLEST_DIFFERENCE=0.25)
    def test_default_smallest_difference_comes_from_settings(self):
        pick_version("promo")
        self.assertEqual(EmailTest.objects.get().smallest_difference, 0.25)

    def test_a_running_test_splits_evenly(self):
        self._test(judged_at=self.now)
        picks = [pick_version("promo") for _ in range(400)]
        self.assertTrue(150 < picks.count("b") < 250, picks.count("b"))

    def test_judged_once_a_day_not_on_every_email(self):
        test = self._test()
        for _ in range(5):
            pick_version("promo")
        self.assertEqual(test.judgements.filter(kind="judged").count(), 1)

        EmailTest.objects.filter(pk=test.pk).update(judged_at=self.now - timedelta(hours=25))
        pick_version("promo")
        self.assertEqual(test.judgements.filter(kind="judged").count(), 2)

    def test_winner_is_sent_to_everyone_and_logged(self):
        test = self._test()
        self._sent("promo", "original", 1000, 50)
        self._sent("promo", "b", 1000, 110)

        picks = {pick_version("promo") for _ in range(50)}

        test.refresh_from_db()
        self.assertEqual(picks, {"b"})
        self.assertEqual((test.status, test.winner), ("won", "b"))
        self.assertIsNotNone(test.decided_at)
        line = test.judgements.get(kind="judged")
        self.assertEqual((line.outcome, line.winner), ("won", "b"))
        self.assertEqual(line.versions["b"]["sent"], 1000)
        self.assertEqual(line.versions["b"]["clicked"], 110)
        self.assertIn("higher click rate", line.note)

    def test_original_is_sent_when_it_wins(self):
        self._test()
        self._sent("promo", "original", 1000, 110)
        self._sent("promo", "b", 1000, 50)
        self.assertEqual({pick_version("promo") for _ in range(20)}, {"original"})

    def test_only_emails_old_enough_and_sent_during_the_test_count(self):
        test = self._test(days_ago=30)
        self._sent("promo", "original", 1000, 50)
        self._sent("promo", "b", 1000, 50)
        self._sent("promo", "b", 1000, 900, days_ago=1)  # too new: still inside the click window
        self._sent("promo", "b", 1000, 900, days_ago=40)  # before the test started
        self._sent("three", "b", 1000, 900)  # another email type

        self.assertEqual(email_tests.test_counts(test, self.now), {"original": (1000, 50), "b": (1000, 50)})
        judge(test, self.now)
        test.refresh_from_db()
        self.assertEqual(test.status, "running")

    def test_stopped_and_no_difference_send_the_original(self):
        for status in ["stopped", "no_difference"]:
            EmailTest.objects.all().delete()
            self._test(status=status)
            self.assertEqual({pick_version("promo") for _ in range(20)}, {"original"}, status)

    def test_changed_versions_in_settings_start_a_new_test(self):
        old = self._test(judged_at=self.now)
        types = {"promo": EmailTypeConfig(subject="Promo", versions={"c": EmailVersion(subject="C")})}

        with override_settings(EMAIL_QUEUE_TYPES=types):
            picks = {pick_version("promo") for _ in range(60)}

        old.refresh_from_db()
        new = email_tests.current_test("promo")
        self.assertEqual(old.status, "stopped")
        self.assertEqual((new.versions, new.status), (["original", "c"], "running"))
        self.assertEqual(picks, {"original", "c"})
        self.assertEqual(EmailTest.objects.count(), 2)

    def test_changed_versions_after_a_win_start_a_new_test_too(self):
        self._test(status="won", winner="b")
        types = {"promo": EmailTypeConfig(subject="Promo", versions={"c": EmailVersion(subject="C")})}
        with override_settings(EMAIL_QUEUE_TYPES=types):
            pick_version("promo")
        self.assertEqual(email_tests.current_test("promo").versions, ["original", "c"])

    def test_two_senders_at_once_judge_only_once(self):
        test = self._test()
        stale = EmailTest.objects.get(pk=test.pk)
        with patch("email_queue.email_tests.current_test", return_value=stale):
            version_for_next_email("promo", ["original", "b"])
            stale.judged_at = None  # the second sender read the test before the first judged it
            version_for_next_email("promo", ["original", "b"])
        self.assertEqual(test.judgements.filter(kind="judged").count(), 1)


@override_settings(EMAIL_QUEUE_TYPES=EMAIL_TYPES)
class EmailTestAdminTest(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="admin", password="x")
        self.client.force_login(self.admin)
        self.test = email_tests.start_test("promo")
        self.url = reverse("admin:email_queue_emailtest_change", args=[self.test.pk])

    def test_change_page_shows_the_history(self):
        judge(self.test)
        response = self.client.get(self.url)
        self.assertContains(response, "Started")
        self.assertContains(response, "Judged")
        self.assertContains(response, "No clicks yet.")

    def test_setting_a_winner_by_hand_is_logged_with_who(self):
        self.client.post(self.url, {"smallest_difference": "0.1", "winner": "b"})

        self.test.refresh_from_db()
        self.assertEqual((self.test.status, self.test.winner), ("won", "b"))
        line = self.test.judgements.get(kind="winner_set")
        self.assertEqual((line.by, line.winner), (self.admin, "b"))
        self.assertEqual(pick_version("promo"), "b")

    def test_a_winner_must_be_one_of_the_versions(self):
        response = self.client.post(self.url, {"smallest_difference": "0.1", "winner": "nope"})
        self.assertEqual(response.status_code, 200)  # the form is shown again with an error
        self.test.refresh_from_db()
        self.assertEqual(self.test.status, "running")

    def test_changing_the_smallest_difference_is_logged(self):
        self.client.post(self.url, {"smallest_difference": "0.3", "winner": ""})

        self.test.refresh_from_db()
        self.assertEqual((self.test.smallest_difference, self.test.status), (0.3, "running"))
        self.assertIn("0.1 to 0.3", self.test.judgements.get(kind="changed").note)

    def test_smallest_difference_must_be_a_share(self):
        self.client.post(self.url, {"smallest_difference": "10", "winner": ""})
        self.test.refresh_from_db()
        self.assertEqual(self.test.smallest_difference, 0.10)

    def test_stop_action(self):
        self.client.post(
            reverse("admin:email_queue_emailtest_changelist"),
            {"action": "stop_tests", "_selected_action": [self.test.pk]},
        )
        self.test.refresh_from_db()
        self.assertEqual(self.test.status, "stopped")
        self.assertEqual(self.test.judgements.get(kind="stopped").by, self.admin)
        self.assertEqual(pick_version("promo"), "original")

    def test_start_a_new_test_action(self):
        self.client.post(
            reverse("admin:email_queue_emailtest_changelist"),
            {"action": "start_new_tests", "_selected_action": [self.test.pk]},
        )
        self.test.refresh_from_db()
        new = email_tests.current_test("promo")
        self.assertEqual(self.test.status, "stopped")
        self.assertNotEqual(new.pk, self.test.pk)
        self.assertEqual(new.status, "running")

    def test_tests_cannot_be_added_by_hand(self):
        self.assertEqual(self.client.get(reverse("admin:email_queue_emailtest_add")).status_code, 403)

    def test_results_page_links_to_the_test(self):
        QueuedEmail.objects.create(email_type="promo", to_email="a@example.com", status="sent", sent_at=timezone.now())
        response = self.client.get(reverse("admin:email_queue_emailclick_results"))
        self.assertContains(response, f'Test: <a href="{self.url}">running</a>')

        email_tests.set_winner(self.test, "b")
        response = self.client.get(reverse("admin:email_queue_emailclick_results"))
        self.assertContains(response, "b won")
