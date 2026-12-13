from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class QueuedEmail(models.Model):
    """
    Queue for all outbound emails with scheduling, tracking, and retry support.
    """

    STATUS_CHOICES = [
        ("queued", "Queued"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("cancelled", "Cancelled"),
        ("skipped", "Skipped"),
    ]

    # Recipient information
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="queued_emails")
    to_email = models.CharField(max_length=254)

    # Email details
    email_type = models.CharField(max_length=50, db_index=True)
    context = models.JSONField(default=dict)
    # Which version of the email type this was sent as: "original" or a name from the type's
    # `versions`. Set when the email is sent. Blank when the type had no other versions.
    version = models.CharField(max_length=50, blank=True, default="")

    # Scheduling
    scheduled_for = models.DateTimeField(default=timezone.now, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # Status tracking
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="queued", db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    # Retry tracking
    attempt_count = models.IntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)

    # Batch tracking
    batch_id = models.CharField(max_length=100, blank=True, db_index=True)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "email_queue_queued_email"
        verbose_name = "Queued Email"
        verbose_name_plural = "Queued Emails"
        ordering = ["scheduled_for"]
        indexes = [
            models.Index(fields=["status", "scheduled_for"], name="emailq_status_sched_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["to_email", "email_type", "scheduled_for", "context"],
                name="emailq_toemail_type_sched_ctx_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.email_type} to {self.to_email} ({self.status})"


class EmailClick(models.Model):
    """
    Track clicks on email links using UTM parameters.

    Captures when users click through from emails to the site,
    enabling attribution and campaign effectiveness analysis.
    """

    queued_email = models.ForeignKey(QueuedEmail, on_delete=models.CASCADE, related_name="clicks")
    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL)
    clicked_at = models.DateTimeField(auto_now_add=True, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    landing_url = models.CharField(max_length=500)

    class Meta:
        db_table = "email_queue_email_click"
        verbose_name = "Email Click"
        verbose_name_plural = "Email Clicks"
        ordering = ["-clicked_at"]
        indexes = [
            models.Index(fields=["queued_email", "-clicked_at"], name="emailclick_qe_time_idx"),
            models.Index(fields=["user", "-clicked_at"], name="emailclick_user_time_idx"),
        ]

    def __str__(self):
        user_str = self.user.username if self.user else "Anonymous"
        return f"{user_str} clicked {self.queued_email.email_type} at {self.clicked_at}"


class EmailUnsubscribe(models.Model):
    """
    Track unsubscribe preferences by email category.
    """

    REASON_LINK = "link"
    REASON_BOUNCE = "bounce"
    REASON_ADMIN = "admin"
    REASON_ACCOUNT_CLOSED = "account_closed"
    REASON_CHOICES = [
        (REASON_LINK, "Unsubscribe link or reply"),
        (REASON_BOUNCE, "Email bounced"),
        (REASON_ADMIN, "Added by staff"),
        (REASON_ACCOUNT_CLOSED, "Account closed"),
    ]

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="email_unsubscribes")
    email = models.CharField(max_length=254, db_index=True)
    category = models.CharField(max_length=50, db_index=True)
    reason = models.CharField(max_length=20, choices=REASON_CHOICES, default=REASON_LINK, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    unsubscribed_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "email_queue_email_unsubscribe"
        verbose_name = "Email Unsubscribe"
        verbose_name_plural = "Email Unsubscribes"
        ordering = ["-unsubscribed_at"]
        indexes = [
            models.Index(fields=["category", "-unsubscribed_at"], name="emailunsub_cat_time_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["email", "category"], name="emailunsub_email_category_uniq"),
        ]

    def __str__(self):
        return f"{self.email} unsubscribed from {self.category}"


class EmailReplyEvent(models.Model):
    """
    Audit trail for inbound reply-stop webhook events.

    message_id is unique to make processing idempotent.
    """

    ACTION_IGNORED_AUTO_REPLY = "ignored_auto_reply"
    ACTION_IGNORED_NOT_ENABLED = "ignored_not_enabled"
    ACTION_CATEGORY_STOP = "category_stop"
    ACTION_EMAIL_TYPE_STOP = "email_type_stop"
    ACTION_DUPLICATE = "duplicate"

    ACTION_CHOICES = [
        (ACTION_IGNORED_AUTO_REPLY, "Ignored Auto Reply"),
        (ACTION_IGNORED_NOT_ENABLED, "Ignored Not Enabled"),
        (ACTION_CATEGORY_STOP, "Category Stop"),
        (ACTION_EMAIL_TYPE_STOP, "Email Type Stop"),
        (ACTION_DUPLICATE, "Duplicate"),
    ]

    message_id = models.CharField(max_length=255, unique=True)
    from_email = models.CharField(max_length=254, blank=True)
    to_email = models.CharField(max_length=254, blank=True)
    subject = models.CharField(max_length=255, blank=True)
    token_email = models.CharField(max_length=254, blank=True)
    token_email_type = models.CharField(max_length=50, blank=True, db_index=True)
    token_category = models.CharField(max_length=50, blank=True, db_index=True)
    action = models.CharField(max_length=32, choices=ACTION_CHOICES)
    cancelled_count = models.IntegerField(default=0)
    processed_at = models.DateTimeField(auto_now_add=True, db_index=True)
    raw_payload = models.JSONField(default=dict)

    class Meta:
        db_table = "email_queue_email_reply_event"
        verbose_name = "Email Reply Event"
        verbose_name_plural = "Email Reply Events"
        ordering = ["-processed_at"]
        indexes = [
            models.Index(fields=["action", "-processed_at"], name="emailreply_action_time_idx"),
        ]

    def __str__(self):
        return f"{self.message_id} ({self.action})"


class EmailTest(models.Model):
    """
    A test between the versions of an email type.

    The newest test of an email type decides which version its emails are sent as: every version
    equally while it runs, the winner once it is won, and the original when it ended with no real
    difference or was stopped.
    """

    STATUS_RUNNING = "running"
    STATUS_WON = "won"
    STATUS_NO_DIFFERENCE = "no_difference"
    STATUS_STOPPED = "stopped"
    STATUS_CHOICES = [
        (STATUS_RUNNING, "Running"),
        (STATUS_WON, "Won"),
        (STATUS_NO_DIFFERENCE, "No real difference"),
        (STATUS_STOPPED, "Stopped"),
    ]

    email_type = models.CharField(max_length=50, db_index=True)
    # The versions in the test, the original first, as they were in the settings when it started.
    versions = models.JSONField(default=list)
    smallest_difference = models.FloatField(
        default=0.10,
        help_text="The smallest difference in click rate worth caring about, relative: 0.1 is 10% better. "
        "The test ends as 'no real difference' once every version is shown to be closer than this to the original.",
    )
    # For a one-off send: how many emails each version gets in the test. Once every version has
    # that many, the rest of the send is held until the test is decided. Empty for an email that
    # keeps being sent, where the test just runs until it is decided.
    test_portion = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="For a one-off send: the emails each version gets in the test. The rest of the send is held "
        "until the test is decided, then goes out as the winner. Leave empty for an email that keeps being sent.",
    )
    # When the rest of the send started being held.
    held_since = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_RUNNING, db_index=True)
    winner = models.CharField(max_length=50, blank=True, default="")
    started_at = models.DateTimeField(default=timezone.now)
    judged_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "email_queue_email_test"
        verbose_name = "Email Test"
        verbose_name_plural = "Email Tests"
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.email_type} test started {self.started_at:%Y-%m-%d} ({self.status})"


class EmailTestJudgement(models.Model):
    """A line in a test's history: each time it was judged, and each time it was changed by hand."""

    KIND_STARTED = "started"
    KIND_JUDGED = "judged"
    KIND_STOPPED = "stopped"
    KIND_WINNER_SET = "winner_set"
    KIND_CHANGED = "changed"
    KIND_HELD = "held"
    KIND_RELEASED = "released"
    KIND_CHOICES = [
        (KIND_STARTED, "Started"),
        (KIND_JUDGED, "Judged"),
        (KIND_STOPPED, "Stopped"),
        (KIND_WINNER_SET, "Winner set by hand"),
        (KIND_CHANGED, "Changed"),
        (KIND_HELD, "Rest of the send held"),
        (KIND_RELEASED, "Rest of the send released"),
    ]

    test = models.ForeignKey(EmailTest, on_delete=models.CASCADE, related_name="judgements")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    # The test's status and winner after this line.
    outcome = models.CharField(max_length=20)
    winner = models.CharField(max_length=50, blank=True, default="")
    # For a judgement: {version: {sent, clicked, rate, confidence, within}}.
    versions = models.JSONField(default=dict)
    note = models.TextField(blank=True)
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        db_table = "email_queue_email_test_judgement"
        verbose_name = "Email Test Judgement"
        verbose_name_plural = "Email Test Judgements"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.test.email_type}: {self.kind} at {self.created_at:%Y-%m-%d %H:%M}"
