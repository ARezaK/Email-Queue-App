"""Working out, before a test starts, how many emails it needs and how long that takes."""
from datetime import timedelta
from statistics import NormalDist

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from .models import QueuedEmail

# The relative differences in click rate the planner shows a row for, in percent.
PLAN_DIFFERENCES = [10, 20, 30, 50, 100]
# An email type's own click rate and volume are read from this much of its history.
HISTORY_DAYS = 180
VOLUME_WEEKS = 8
# Below this many sent emails the history says too little to plan from.
MIN_HISTORY = 30

CONFIDENCE = 0.95
POWER = 0.80


def click_window_days() -> int:
    """How many days an email is given to be clicked before it counts in a comparison."""
    return getattr(settings, "EMAIL_QUEUE_CLICK_WINDOW_DAYS", 3)


def emails_per_version(click_rate: float, difference: float, versions: int = 2) -> int | None:
    """
    About how many emails each version needs to tell `click_rate` from a rate `difference` higher.

    `click_rate` is a share (0.05 for 5%) and `difference` is relative (0.2 for 20% higher, so 5%
    against 6%). The answer is for 95% confidence and an 80% chance of finding a difference that is
    really there. With more than two versions every version is compared with every other, so the
    confidence is shared between those comparisons. None when the rates leave nothing to compare.
    """
    better_rate = click_rate * (1 + difference)
    if not 0 < click_rate < 1 or difference <= 0 or better_rate >= 1 or versions < 2:
        return None

    comparisons = versions * (versions - 1) // 2
    z_confidence = NormalDist().inv_cdf(1 - (1 - CONFIDENCE) / comparisons / 2)
    z_power = NormalDist().inv_cdf(POWER)
    spread = click_rate * (1 - click_rate) + better_rate * (1 - better_rate)
    needed = (z_confidence + z_power) ** 2 * spread / (better_rate - click_rate) ** 2
    return int(needed) + 1


def email_history(email_type: str, now=None) -> dict:
    """
    An email type's own click rate and weekly volume.

    The click rate is over emails sent in the last 180 days that have had the full click window.
    The weekly volume is over the last 8 weeks, or since the first of them when it is newer.
    """
    now = now or timezone.now()
    sent = QueuedEmail.objects.filter(email_type=email_type, status="sent")

    judged = sent.filter(
        sent_at__gte=now - timedelta(days=HISTORY_DAYS), sent_at__lte=now - timedelta(days=click_window_days())
    ).aggregate(sent=Count("id", distinct=True), clicked=Count("id", filter=Q(clicks__isnull=False), distinct=True))

    recent = sent.filter(sent_at__gte=now - timedelta(weeks=VOLUME_WEEKS))
    first_sent_at = recent.order_by("sent_at").values_list("sent_at", flat=True).first()
    per_week = None
    if first_sent_at is not None:
        weeks = max((now - first_sent_at) / timedelta(weeks=1), 1)
        per_week = recent.count() / weeks

    return {
        "sent": judged["sent"],
        "clicked": judged["clicked"],
        "click_rate": judged["clicked"] / judged["sent"] if judged["sent"] >= MIN_HISTORY else None,
        "per_week": per_week,
    }


def plan_rows(click_rate: float, versions: int = 2, per_week: float | None = None, total: int | None = None):
    """
    One row per difference in PLAN_DIFFERENCES: the emails a test needs to find it.

    `per_week` adds how many weeks that takes for an email that keeps being sent. `total` is the
    size of a one-off send: it adds how many are left to send with the winner after the test, or
    None when the whole send is smaller than the test.
    """
    rows = []
    for percent in PLAN_DIFFERENCES:
        each = emails_per_version(click_rate, percent / 100, versions)
        row = {
            "percent": percent,
            "from_rate": 100 * click_rate,
            "to_rate": 100 * click_rate * (1 + percent / 100),
            "per_version": each,
            "in_all": each * versions if each else None,
            "weeks": None,
            "left_for_winner": None,
            "fits_in_total": None,
        }
        if each and per_week:
            row["weeks"] = each * versions / per_week
        if each and total:
            row["fits_in_total"] = each * versions <= total
            row["left_for_winner"] = total - each * versions if row["fits_in_total"] else None
        rows.append(row)
    return rows
