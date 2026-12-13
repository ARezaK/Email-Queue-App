"""
Tests between the versions of an email type: which version the next email is sent as, and when a
test is decided.

While a test runs every version is equally likely. Once a day the test is judged from the emails
sent since it started that are old enough to have been clicked. It ends when a version's click
rate differs from the original's with enough confidence (the winner is then sent to everyone), or
when every version is shown to be within the smallest difference worth caring about of the
original (the original is then sent to everyone).

The confidence is an always-valid one (a mixture sequential probability ratio test: Johari,
Koomen, Pekelis and Walsh, "Always Valid Inference", 2015/2022), so judging every day and stopping
at the first decision does not find more false winners than the confidence allows. With more than
one other version, each is compared with the original and the allowed error is shared between
them (Bonferroni).
"""
import logging
import math
import random
from datetime import timedelta
from statistics import NormalDist

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from .models import EmailTest, EmailTestJudgement, QueuedEmail
from .planning import click_window_days, emails_per_version
from .types import ORIGINAL_VERSION

logger = logging.getLogger(__name__)

# A winner needs this much confidence that its click rate differs from the original's, and "no
# real difference" needs this much that every version is within the smallest difference.
CONFIDENCE = 0.95
# The always-valid test averages over how big the difference might be. This is the typical size
# it expects, as a share of the click rate. The result is not sensitive to it: the paper finds
# that being off by a factor of ten costs little.
EXPECTED_DIFFERENCE = 0.5

_NORMAL = NormalDist()


def smallest_difference_default() -> float:
    """The smallest difference in click rate worth caring about, relative: 0.1 is 10% better."""
    return getattr(settings, "EMAIL_QUEUE_TEST_SMALLEST_DIFFERENCE", 0.10)


def judge_hours() -> int:
    return getattr(settings, "EMAIL_QUEUE_TEST_JUDGE_HOURS", 24)


def emails_before_judging(click_rate: float, versions: int) -> int | None:
    """
    How many emails every version needs before the test is judged at all: enough to find a click
    rate twice the present one (or, for a rate above a third, one halfway to 100%).
    """
    if not 0 < click_rate < 1:
        return None
    difference = min(1.0, (1 - click_rate) / (2 * click_rate))
    return emails_per_version(click_rate, difference, versions)


def _rate(sent, clicked):
    # half a click and one email are added so that no clicks, or all clicked, still has a spread
    return (clicked + 0.5) / (sent + 1)


def judge_counts(counts: dict, smallest_difference: float) -> dict:
    """
    Judge a test from its counts: {version: (sent, clicked)}, with the original among them.

    Returns:
        outcome: "running", "won" or "no_difference"
        winner: the winning version when outcome is "won" (it can be the original), else ""
        needed: emails every version needs before the test is judged, or None when unknown
        versions: {version: {sent, clicked, rate, confidence, within}} where `confidence` is how
            sure it is that the version's click rate differs from the original's and `within` how
            sure it is that the rate is within the smallest difference of the original's. Both are
            None for the original and before there are enough emails.
        note: one sentence saying why
    """
    names = list(counts)
    others = [name for name in names if name != ORIGINAL_VERSION]
    result = {
        "outcome": "running",
        "winner": "",
        "needed": None,
        "versions": {
            name: {
                "sent": sent,
                "clicked": clicked,
                "rate": clicked / sent if sent else None,
                "confidence": None,
                "within": None,
            }
            for name, (sent, clicked) in counts.items()
        },
        "note": "",
    }

    total_sent = sum(sent for sent, _ in counts.values())
    total_clicked = sum(clicked for _, clicked in counts.values())
    if not total_clicked:
        result["note"] = "No clicks yet."
        return result
    pooled_rate = total_clicked / total_sent
    needed = emails_before_judging(pooled_rate, len(names))
    result["needed"] = needed
    fewest = min(sent for sent, _ in counts.values())
    if needed is None:
        result["note"] = "Every email so far was clicked, so there is nothing to compare yet."
        return result
    if fewest < needed:
        result["note"] = f"Every version needs {needed:,} emails before it is judged; the fewest so far is {fewest:,}."
        return result

    needed_confidence = 1 - (1 - CONFIDENCE) / len(others)
    original_sent, original_clicked = counts[ORIGINAL_VERSION]
    original_rate = _rate(original_sent, original_clicked)
    original_spread = original_rate * (1 - original_rate) / original_sent
    expected = (EXPECTED_DIFFERENCE * pooled_rate) ** 2

    better, worse, all_within = [], [], True
    for name in others:
        sent, clicked = counts[name]
        rate = _rate(sent, clicked)
        spread = rate * (1 - rate) / sent
        difference = rate - original_rate
        both = spread + original_spread

        # always-valid confidence that the two click rates differ
        evidence = math.sqrt(both / (both + expected)) * math.exp(
            expected * difference**2 / (2 * both * (both + expected))
        )
        confidence = 1 - min(1.0, 1 / evidence)

        # how sure it is that this rate is within the smallest difference of the original's
        low, high = 1 - smallest_difference, 1 + smallest_difference
        below_high = _NORMAL.cdf((high * original_rate - rate) / math.sqrt(spread + high**2 * original_spread))
        below_low = _NORMAL.cdf((low * original_rate - rate) / math.sqrt(spread + low**2 * original_spread))
        within = below_high - below_low

        result["versions"][name]["confidence"] = confidence
        result["versions"][name]["within"] = within
        if confidence >= needed_confidence:
            (better if difference > 0 else worse).append((rate, name))
        if within < needed_confidence:
            all_within = False

    if better:
        result["outcome"] = "won"
        result["winner"] = max(better)[1]
        result["note"] = f"{result['winner']} has a higher click rate than the original."
    elif len(worse) == len(others):
        result["outcome"] = "won"
        result["winner"] = ORIGINAL_VERSION
        result["note"] = "The original has a higher click rate than every other version."
    elif all_within:
        result["outcome"] = "no_difference"
        result["note"] = (
            f"Every version is within {smallest_difference:.0%} of the original's click rate, "
            "so the original is kept."
        )
    else:
        result["note"] = "No version is far enough from the original yet."
    return result


def test_counts(test: EmailTest, now=None) -> dict:
    """{version: (sent, clicked)} for the emails that count in a test."""
    now = now or timezone.now()
    until = now - timedelta(days=click_window_days())
    if test.decided_at:
        until = min(until, test.decided_at)
    rows = (
        QueuedEmail.objects.filter(
            email_type=test.email_type,
            status="sent",
            version__in=test.versions,
            sent_at__gte=test.started_at,
            sent_at__lte=until,
        )
        .values("version")
        .annotate(sent=Count("id", distinct=True), clicked=Count("id", filter=Q(clicks__isnull=False), distinct=True))
        # an explicit order: on older Django the model's default ordering would otherwise be added
        # to the grouping and split every version into one row per email
        .order_by("version")
    )
    counts = {name: (0, 0) for name in test.versions}
    for row in rows:
        counts[row["version"]] = (row["sent"], row["clicked"])
    return counts


def log(test: EmailTest, kind: str, note: str = "", by=None, judged: dict | None = None):
    """Add a line to a test's history."""
    return EmailTestJudgement.objects.create(
        test=test,
        kind=kind,
        outcome=test.status,
        winner=test.winner,
        note=note,
        by=by,
        versions=judged["versions"] if judged else {},
    )


def judge(test: EmailTest, now=None) -> EmailTest:
    """Judge a running test from the emails sent so far, save the outcome and log it."""
    now = now or timezone.now()
    judged = judge_counts(test_counts(test, now), test.smallest_difference)
    test.judged_at = now
    if judged["outcome"] != "running":
        test.status = judged["outcome"]
        test.winner = judged["winner"]
        test.decided_at = now
        logger.info(f"Email test {test.id} ({test.email_type}) decided: {judged['note']}")
    test.save(update_fields=["judged_at", "status", "winner", "decided_at"])
    log(test, EmailTestJudgement.KIND_JUDGED, judged["note"], judged=judged)
    return test


def start_test(email_type: str, by=None, note: str = "") -> EmailTest:
    """Start a new test of an email type's versions as they are in the settings now."""
    from .versions import version_names

    test = EmailTest.objects.create(
        email_type=email_type,
        versions=version_names(email_type),
        smallest_difference=smallest_difference_default(),
    )
    log(test, EmailTestJudgement.KIND_STARTED, note, by=by)
    return test


def stop_test(test: EmailTest, by=None, note: str = "") -> EmailTest:
    """End a test without a winner. The original is sent from then on."""
    test.status = EmailTest.STATUS_STOPPED
    test.winner = ""
    test.decided_at = timezone.now()
    test.save(update_fields=["status", "winner", "decided_at"])
    log(test, EmailTestJudgement.KIND_STOPPED, note, by=by)
    return test


def set_winner(test: EmailTest, winner: str, by=None, note: str = "") -> EmailTest:
    """Name a test's winner by hand. That version is sent from then on."""
    test.status = EmailTest.STATUS_WON
    test.winner = winner
    test.decided_at = timezone.now()
    test.save(update_fields=["status", "winner", "decided_at"])
    log(test, EmailTestJudgement.KIND_WINNER_SET, note, by=by)
    return test


def current_test(email_type: str) -> EmailTest | None:
    """The newest test of an email type."""
    return EmailTest.objects.filter(email_type=email_type).order_by("-started_at", "-id").first()


def version_for_next_email(email_type: str, versions: list[str]) -> str:
    """
    The version the next email of this type is sent as, for a type with more than one version.

    A type gets a test the first time one of its emails is sent, and a new one whenever the
    versions in its settings change. A running test is judged here when it is due.
    """
    test = current_test(email_type)
    if test is None:
        test = start_test(email_type, note="The email type has versions and had no test.")
    elif list(test.versions) != list(versions):
        if test.status == EmailTest.STATUS_RUNNING:
            stop_test(test, note="The versions in the settings changed.")
        test = start_test(email_type, note="The versions in the settings changed.")

    if test.status == EmailTest.STATUS_RUNNING:
        now = timezone.now()
        due = test.judged_at is None or test.judged_at <= now - timedelta(hours=judge_hours())
        # only one sender judges: the one that moves judged_at on from the value it read
        if due and EmailTest.objects.filter(pk=test.pk, judged_at=test.judged_at).update(judged_at=now):
            test = judge(test, now)

    if test.status == EmailTest.STATUS_RUNNING:
        return random.choice(list(test.versions))
    if test.status == EmailTest.STATUS_WON and test.winner in versions:
        return test.winner
    return ORIGINAL_VERSION
