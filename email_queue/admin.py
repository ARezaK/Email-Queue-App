import math
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max, Q
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from . import email_tests
from .models import EmailClick, EmailReplyEvent, EmailTest, EmailTestJudgement, EmailUnsubscribe, QueuedEmail
from .planning import click_window_days, email_history, plan_rows
from .rendering import render_email
from .sending import send_queued_email
from .types import ORIGINAL_VERSION
from .unsubscribe import (
    add_unsubscribe_footer,
    get_email_category,
    normalize_category,
    normalize_email,
    should_include_unsubscribe_footer,
)
from .versions import has_versions, version_names


# The periods offered on the results page: (value in the address, label, days back or None for all time).
RESULTS_PERIODS = [
    ("7", "Last 7 days", 7),
    ("30", "Last 30 days", 30),
    ("90", "Last 90 days", 90),
    ("365", "Last year", 365),
    ("all", "All time", None),
]
RESULTS_DEFAULT_PERIOD = "30"


def email_results(since=None):
    """
    One row per email type and version: how many were sent and how many of those were clicked.

    An email counts as clicked when at least one link in it was followed to the site, however many
    times. `since` limits the rows to emails sent at or after that moment. An email type with no
    other versions has one row, with a blank version.
    """
    sent_emails = QueuedEmail.objects.filter(status="sent")
    if since is not None:
        sent_emails = sent_emails.filter(sent_at__gte=since)

    rows = list(
        sent_emails.values("email_type", "version")
        .annotate(
            sent=Count("id", distinct=True),
            clicked=Count("id", filter=Q(clicks__isnull=False), distinct=True),
            clicks=Count("clicks"),
            last_sent_at=Max("sent_at"),
        )
        .order_by("email_type", "version")
    )
    sent_by_type = {}
    for row in rows:
        row["click_rate"] = 100 * row["clicked"] / row["sent"]
        sent_by_type[row["email_type"]] = sent_by_type.get(row["email_type"], 0) + row["sent"]

    # Most sent email type first; within a type the original, then the other versions by name,
    # then emails sent before the type had versions.
    def position(row):
        version_position = {ORIGINAL_VERSION: 0, "": 2}.get(row["version"], 1)
        return (-sent_by_type[row["email_type"]], row["email_type"], version_position, row["version"])

    rows.sort(key=position)
    return rows


@admin.register(QueuedEmail)
class QueuedEmailAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "email_type",
        "to_email",
        "status_badge",
        "created_at",
        "scheduled_for",
        "failure_reason",
        "sent_at",
        "attempt_count",
        "batch_id",
        "version",
    ]
    list_filter = ["status", "email_type", "version", "created_at", "scheduled_for"]
    search_fields = ["to_email", "user__email", "user__username", "batch_id"]
    autocomplete_fields = ["user"]
    readonly_fields = [
        "created_at",
        "updated_at",
        "sent_at",
        "last_attempt_at",
        "attempt_count",
        "preview_email_link",
    ]
    date_hierarchy = "created_at"

    fieldsets = (
        (
            "Email Details",
            {"fields": ("user", "to_email", "email_type", "version", "context")},
        ),
        (
            "Scheduling",
            {"fields": ("scheduled_for", "expires_at", "batch_id")},
        ),
        (
            "Status",
            {"fields": ("status", "sent_at", "attempt_count", "last_attempt_at", "failure_reason")},
        ),
        (
            "Metadata",
            {
                "fields": ("created_at", "updated_at", "preview_email_link"),
                "classes": ("collapse",),
            },
        ),
    )

    actions = ["send_now_action", "cancel_emails", "cancel_batch"]

    def status_badge(self, obj):
        colors = {
            "queued": "#ffc107",
            "sending": "#17a2b8",
            "sent": "#28a745",
            "failed": "#dc3545",
            "cancelled": "#6c757d",
            "skipped": "#6c757d",
        }
        color = colors.get(obj.status, "#6c757d")
        return format_html(
            '<span style="background: {}; color: white; padding: 3px 8px; '
            'border-radius: 3px; font-size: 11px; font-weight: bold;">{}</span>',
            color,
            obj.status.upper(),
        )

    status_badge.short_description = "Status"

    def preview_email_link(self, obj):
        if obj.pk:
            url = f"/{getattr(settings, 'ADMIN_URL', 'admin')}/email_queue/queuedemail/{obj.pk}/preview/"
            return format_html('<a href="{}" target="_blank">Preview Email</a>', url)
        return "-"

    preview_email_link.short_description = "Preview"

    def send_now_action(self, request, queryset):
        """Force send selected emails immediately"""

        sent_count = 0
        failed_count = 0

        for email in queryset.filter(status__in=["queued", "failed"]):
            if send_queued_email(email):
                sent_count += 1
            else:
                failed_count += 1

        self.message_user(request, f"Sent {sent_count} emails successfully. {failed_count} failed/skipped.")

    send_now_action.short_description = "Send selected emails now"

    def cancel_emails(self, request, queryset):
        """Cancel selected emails"""
        count = queryset.filter(status__in=["queued", "failed"]).update(
            status="cancelled", failure_reason="Cancelled by admin"
        )
        self.message_user(request, f"Cancelled {count} emails.")

    cancel_emails.short_description = "Cancel selected emails"

    def cancel_batch(self, request, queryset):
        """Cancel all emails in the same batch as selected"""
        batch_ids = queryset.values_list("batch_id", flat=True).distinct()
        batch_ids = [bid for bid in batch_ids if bid]

        if not batch_ids:
            self.message_user(request, "No batch IDs found in selection.", level="warning")
            return

        count = QueuedEmail.objects.filter(batch_id__in=batch_ids, status__in=["queued", "failed"]).update(
            status="cancelled", failure_reason="Batch cancelled by admin"
        )

        self.message_user(request, f"Cancelled {count} emails across {len(batch_ids)} batch(es).")

    cancel_batch.short_description = "Cancel all emails in same batch"

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:email_id>/preview/",
                self.admin_site.admin_view(self.preview_email_view),
                name="email_queue_queuedemail_preview",
            ),
        ]
        return custom_urls + urls

    def preview_email_view(self, request, email_id):
        """Custom view to preview rendered email"""
        queued_email = QueuedEmail.objects.get(pk=email_id)

        # Preview any version with ?version=<name>; without it, the version the email was sent as
        # (the original when it has not been sent yet).
        versions = version_names(queued_email.email_type)
        version = request.GET.get("version") or queued_email.version
        if version not in versions:
            version = ORIGINAL_VERSION

        try:
            # Render with UTM parameters to show what will actually be sent
            rendered = render_email(
                queued_email.email_type, queued_email.context, email_id=queued_email.id, version=version
            )
            if should_include_unsubscribe_footer(queued_email.email_type):
                rendered["text_body"], rendered["html_body"] = add_unsubscribe_footer(
                    rendered["text_body"],
                    rendered["html_body"],
                    queued_email.to_email,
                    get_email_category(queued_email.email_type),
                )

            context = {
                "queued_email": queued_email,
                "subject": rendered["subject"],
                "text_body": rendered["text_body"],
                "html_body": rendered["html_body"],
                "versions": versions if len(versions) > 1 else [],
                "version": version,
                "site_header": self.admin_site.site_header,
                "site_title": self.admin_site.site_title,
            }

            return render(request, "admin/email_queue/preview_email.html", context)

        except Exception as e:
            context = {
                "queued_email": queued_email,
                "error": str(e),
                "site_header": self.admin_site.site_header,
                "site_title": self.admin_site.site_title,
            }
            return render(request, "admin/email_queue/preview_email.html", context)


@admin.register(EmailClick)
class EmailClickAdmin(admin.ModelAdmin):
    change_list_template = "admin/email_queue/emailclick/change_list.html"
    list_display = [
        "id",
        "queued_email_link",
        "user_link",
        "landing_url",
        "clicked_at",
        "ip_address",
    ]
    list_filter = ["clicked_at", "queued_email__email_type", "queued_email__version"]
    search_fields = ["user__email", "user__username", "ip_address", "landing_url"]
    readonly_fields = ["queued_email", "user", "clicked_at", "ip_address", "user_agent", "landing_url"]
    date_hierarchy = "clicked_at"

    fieldsets = (
        (
            "Click Details",
            {"fields": ("queued_email", "user", "clicked_at", "landing_url")},
        ),
        (
            "Technical Details",
            {
                "fields": ("ip_address", "user_agent"),
                "classes": ("collapse",),
            },
        ),
    )

    def queued_email_link(self, obj):
        """Link to the queued email"""
        if obj.queued_email:
            url = f"/{getattr(settings, 'ADMIN_URL', 'admin')}/email_queue/queuedemail/{obj.queued_email.id}/change/"
            return format_html(
                '<a href="{}">{} (ID: {})</a>',
                url,
                obj.queued_email.email_type,
                obj.queued_email.id,
            )
        return "-"

    queued_email_link.short_description = "Email"

    def user_link(self, obj):
        """Link to the user"""
        if obj.user:
            url = f"/{getattr(settings, 'ADMIN_URL', 'admin')}/auth/user/{obj.user.id}/change/"
            return format_html('<a href="{}">{}</a>', url, obj.user.username)
        return "Anonymous"

    user_link.short_description = "User"

    def has_add_permission(self, request):
        """Disable manual creation of click records"""
        return False

    def get_urls(self):
        custom_urls = [
            path(
                "results/",
                self.admin_site.admin_view(self.results_view),
                name="email_queue_emailclick_results",
            ),
            path(
                "results/plan/",
                self.admin_site.admin_view(self.plan_view),
                name="email_queue_emailclick_plan",
            ),
        ]
        return custom_urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = {
            **(extra_context or {}),
            "results_url": reverse(f"{self.admin_site.name}:email_queue_emailclick_results"),
        }
        return super().changelist_view(request, extra_context=extra_context)

    def results_view(self, request):
        """Sent and clicked counts for each email type."""
        if not self.has_view_permission(request):
            raise PermissionDenied

        period = request.GET.get("period", RESULTS_DEFAULT_PERIOD)
        days_by_period = {value: days for value, _, days in RESULTS_PERIODS}
        if period not in days_by_period:
            period = RESULTS_DEFAULT_PERIOD
        days = days_by_period[period]
        since = timezone.now() - timedelta(days=days) if days is not None else None

        rows = email_results(since)
        changelist_url = reverse(f"{self.admin_site.name}:email_queue_emailclick_changelist")
        sent_emails_url = reverse(f"{self.admin_site.name}:email_queue_queuedemail_changelist")
        plan_url = reverse(f"{self.admin_site.name}:email_queue_emailclick_plan")
        # the newest test of each email type
        tests = {}
        for test in EmailTest.objects.order_by("started_at", "id"):
            tests[test.email_type] = test
        previous_type = None
        for row in rows:
            email_type, version = row["email_type"], row["version"]
            row["sent_url"] = f"{sent_emails_url}?status__exact=sent&email_type={email_type}"
            row["clicks_url"] = f"{changelist_url}?queued_email__email_type={email_type}"
            row["version_label"] = version
            if has_versions(email_type) or version:
                row["sent_url"] += f"&version={version}" if version else "&version__exact="
                row["clicks_url"] += f"&queued_email__version={version}" if version else ""
                if not version:
                    row["version_label"] = "(before it had versions)"
                elif version not in version_names(email_type):
                    row["version_label"] = f"{version} (no longer in settings)"
            # the email type is written once, on the first of its rows
            row["first_of_type"] = email_type != previous_type
            row["plan_url"] = f"{plan_url}?email_type={email_type}"
            test = tests.get(email_type)
            if test and row["first_of_type"]:
                row["test"] = test
                row["test_url"] = reverse(f"{self.admin_site.name}:email_queue_emailtest_change", args=[test.pk])
                row["test_text"] = test.get_status_display().lower()
                if test.status == EmailTest.STATUS_WON:
                    row["test_text"] = f"{test.winner} won"
            previous_type = email_type

        context = {
            **self.admin_site.each_context(request),
            "title": "Email results",
            "opts": self.model._meta,
            "rows": rows,
            "periods": [(value, label) for value, label, _ in RESULTS_PERIODS],
            "period": period,
            "total_sent": sum(row["sent"] for row in rows),
            "total_clicked": sum(row["clicked"] for row in rows),
            "changelist_url": changelist_url,
        }
        return render(request, "admin/email_queue/results.html", context)

    def plan_view(self, request):
        """How many emails, and how long, a test of an email type's versions needs."""
        if not self.has_view_permission(request):
            raise PermissionDenied

        def number(name, lowest, highest, whole=False):
            """A number from the address, or None when it is missing or out of range."""
            try:
                value = float(request.GET.get(name, ""))
            except ValueError:
                return None
            if not lowest <= value <= highest:
                return None
            return int(value) if whole else value

        email_types = sorted(getattr(settings, "EMAIL_QUEUE_TYPES", {}))
        email_type = request.GET.get("email_type", "")
        if email_type not in email_types:
            email_type = ""
        history = email_history(email_type) if email_type else None

        # What was typed in wins; otherwise the email type's own history fills the form.
        rate_percent = number("rate", 0.01, 99)
        if rate_percent is None and history and history["click_rate"]:
            rate_percent = round(100 * history["click_rate"], 1)
        per_week = number("per_week", 0.01, 10**9)
        if per_week is None and history and history["per_week"]:
            per_week = round(history["per_week"], 1)
        versions = number("versions", 2, 10, whole=True)
        if versions is None:
            versions = max(len(version_names(email_type)), 2) if email_type else 2
        total = number("total", 1, 10**9, whole=True)

        def text(value):
            """A count with thousands separators, rounded up to a whole number."""
            return f"{math.ceil(value):,}"

        rows = plan_rows(rate_percent / 100, versions, per_week, total) if rate_percent else []
        for row in rows:
            for key in ["per_version", "in_all", "weeks", "left_for_winner"]:
                row[f"{key}_text"] = text(row[key]) if row[key] is not None else ""
        if history:
            history["sent_text"] = text(history["sent"])
            history["clicked_text"] = text(history["clicked"])
            history["per_week_text"] = text(history["per_week"]) if history["per_week"] else ""

        context = {
            **self.admin_site.each_context(request),
            "title": "Plan an email test",
            "opts": self.model._meta,
            "email_types": email_types,
            "email_type": email_type,
            "history": history,
            "rate_percent": rate_percent,
            "per_week": per_week,
            "versions": versions,
            "total": total,
            "per_week_text": text(per_week) if per_week else "",
            "rows": rows,
            "click_window_days": click_window_days(),
            # a one-off test can be started from a row when the numbers are for this email type's own versions
            "can_start": bool(
                email_type
                and total
                and has_versions(email_type)
                and versions == len(version_names(email_type))
                and request.user.has_perm("email_queue.change_emailtest")
            ),
            "start_url": reverse(f"{self.admin_site.name}:email_queue_emailtest_start"),
            "changelist_url": reverse(f"{self.admin_site.name}:email_queue_emailclick_changelist"),
            "results_url": reverse(f"{self.admin_site.name}:email_queue_emailclick_results"),
        }
        return render(request, "admin/email_queue/plan.html", context)


class EmailUnsubscribeAdminForm(forms.ModelForm):
    class Meta:
        model = EmailUnsubscribe
        fields = ["user", "email", "category", "reason"]
        help_texts = {
            "category": "The email category, or 'all' to stop every email to this address.",
            "user": "Optional. Left blank, it is filled in from the address when a user has it.",
        }

    # Normalising here, before validation, lets Django's own unique check catch a duplicate that
    # differs only in casing or spacing and show a form error instead of a database error.
    def clean_email(self):
        return normalize_email(self.cleaned_data.get("email"))

    def clean_category(self):
        return normalize_category(self.cleaned_data.get("category"))


@admin.register(EmailUnsubscribe)
class EmailUnsubscribeAdmin(admin.ModelAdmin):
    form = EmailUnsubscribeAdminForm
    list_display = ["id", "email", "category", "reason", "user", "unsubscribed_at"]
    list_filter = ["reason", "category", "unsubscribed_at"]
    search_fields = ["email", "user__email", "user__username", "category"]
    autocomplete_fields = ["user"]
    readonly_fields = ["created_at", "unsubscribed_at"]
    date_hierarchy = "unsubscribed_at"

    def get_changeform_initial_data(self, request):
        # Rows added by hand start as "Added by staff"; the model default stays "link" for code.
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("reason", EmailUnsubscribe.REASON_ADMIN)
        return initial

    def save_model(self, request, obj, form, change):
        # Same lookup as record_unsubscribe(): when several users share the address, the oldest wins.
        if obj.user_id is None:
            obj.user = get_user_model().objects.filter(email__iexact=obj.email).first()
        super().save_model(request, obj, form, change)


@admin.register(EmailReplyEvent)
class EmailReplyEventAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "message_id",
        "action",
        "token_email",
        "token_email_type",
        "token_category",
        "cancelled_count",
        "processed_at",
    ]
    list_filter = ["action", "token_category", "token_email_type", "processed_at"]
    search_fields = ["message_id", "from_email", "to_email", "token_email", "subject"]
    readonly_fields = [
        "message_id",
        "from_email",
        "to_email",
        "subject",
        "token_email",
        "token_email_type",
        "token_category",
        "action",
        "cancelled_count",
        "processed_at",
        "raw_payload",
    ]
    date_hierarchy = "processed_at"

    def has_add_permission(self, request):
        return False


class EmailTestAdminForm(forms.ModelForm):
    winner = forms.ChoiceField(
        required=False,
        help_text="Pick a version to end the test by hand and send that version to everyone.",
    )

    class Meta:
        model = EmailTest
        fields = ["smallest_difference", "test_portion", "winner"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        versions = list(self.instance.versions or [])
        self.fields["winner"].choices = [("", "(no winner)")] + [(name, name) for name in versions]

    def clean_smallest_difference(self):
        value = self.cleaned_data["smallest_difference"]
        if not 0 < value < 1:
            raise forms.ValidationError("Enter a number between 0 and 1: 0.1 is 10% better.")
        return value


@admin.register(EmailTest)
class EmailTestAdmin(admin.ModelAdmin):
    form = EmailTestAdminForm
    list_display = ["email_type", "status", "winner", "test_portion", "started_at", "judged_at", "decided_at"]
    list_filter = ["status", "email_type"]
    readonly_fields = [
        "email_type",
        "versions",
        "status",
        "started_at",
        "judged_at",
        "decided_at",
        "held_since",
        "history",
    ]
    fieldsets = (
        (None, {"fields": ("email_type", "versions", "status", "winner", "smallest_difference", "test_portion")}),
        ("Dates", {"fields": ("started_at", "judged_at", "held_since", "decided_at")}),
        ("History", {"fields": ("history",)}),
    )
    actions = ["stop_tests", "start_new_tests"]

    def has_add_permission(self, request):
        """A test starts by itself when an email type with versions is sent."""
        return False

    def get_urls(self):
        custom_urls = [
            path(
                "start/",
                self.admin_site.admin_view(self.start_view),
                name="email_queue_emailtest_start",
            ),
        ]
        return custom_urls + super().get_urls()

    def start_view(self, request):
        """Start a test with a test portion, for a one-off send. Posted from the plan page."""
        if request.method != "POST" or not self.has_change_permission(request):
            raise PermissionDenied
        email_type = request.POST.get("email_type", "")
        try:
            test_portion = int(request.POST.get("test_portion", ""))
        except ValueError:
            test_portion = 0
        if not has_versions(email_type) or test_portion < 1:
            messages.error(request, "Pick an email type that has versions and a test portion of at least 1.")
            return redirect(reverse(f"{self.admin_site.name}:email_queue_emailclick_plan"))

        newest = email_tests.current_test(email_type)
        if newest and newest.status == EmailTest.STATUS_RUNNING:
            email_tests.stop_test(newest, by=request.user, note="A new test was started.")
        test = email_tests.start_test(
            email_type, by=request.user, note="Started from the plan page for a one-off send.", test_portion=test_portion
        )
        messages.success(
            request,
            f"Started. Each version of {email_type} gets {test_portion:,} emails, then the rest of the send "
            "is held until the test is decided.",
        )
        return redirect(reverse(f"{self.admin_site.name}:email_queue_emailtest_change", args=[test.pk]))

    def history(self, obj):
        """Every time the test was judged or changed, newest first."""

        def percent(value):
            return "" if value is None else f"{100 * value:.1f}%"

        def versions_text(judgement):
            return format_html_join(
                format_html("<br>"),
                "{}: {} sent, {} clicked ({}){}",
                (
                    (
                        name,
                        numbers["sent"],
                        numbers["clicked"],
                        percent(numbers["rate"]) or "no rate yet",
                        (
                            f", {percent(numbers['confidence'])} sure it differs from the original"
                            if numbers.get("confidence") is not None
                            else ""
                        ),
                    )
                    for name, numbers in judgement.versions.items()
                ),
            )

        rows = format_html_join(
            "",
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
            (
                (
                    timezone.localtime(judgement.created_at).strftime("%Y-%m-%d %H:%M"),
                    judgement.get_kind_display(),
                    judgement.by or "",
                    dict(EmailTest.STATUS_CHOICES).get(judgement.outcome, judgement.outcome)
                    + (f": {judgement.winner}" if judgement.winner else ""),
                    versions_text(judgement),
                    judgement.note,
                )
                for judgement in obj.judgements.select_related("by")
            ),
        )
        return format_html(
            "<table><thead><tr><th>When</th><th>What</th><th>By</th><th>Test after it</th>"
            "<th>Versions</th><th>Why</th></tr></thead><tbody>{}</tbody></table>",
            rows,
        )

    def save_model(self, request, obj, form, change):
        before = EmailTest.objects.get(pk=obj.pk)
        if obj.winner and obj.winner != before.winner:
            EmailTest.objects.filter(pk=obj.pk).update(
                smallest_difference=obj.smallest_difference, test_portion=obj.test_portion
            )
            email_tests.set_winner(before, obj.winner, by=request.user)
        elif not obj.winner and before.winner:
            # taking the winner away sends the original again
            EmailTest.objects.filter(pk=obj.pk).update(
                smallest_difference=obj.smallest_difference, test_portion=obj.test_portion
            )
            email_tests.stop_test(before, by=request.user, note="The winner was taken away.")
        else:
            obj.save(update_fields=["smallest_difference", "test_portion"])
            if obj.smallest_difference != before.smallest_difference:
                email_tests.log(
                    obj,
                    EmailTestJudgement.KIND_CHANGED,
                    f"Smallest difference changed from {before.smallest_difference} to {obj.smallest_difference}.",
                    by=request.user,
                )
            if obj.test_portion != before.test_portion:
                email_tests.log(
                    obj,
                    EmailTestJudgement.KIND_CHANGED,
                    f"Test portion changed from {before.test_portion or 'none'} to {obj.test_portion or 'none'}.",
                    by=request.user,
                )

    def stop_tests(self, request, queryset):
        stopped = 0
        for test in queryset.filter(status=EmailTest.STATUS_RUNNING):
            email_tests.stop_test(test, by=request.user)
            stopped += 1
        self.message_user(request, f"Stopped {stopped} test(s). The original is sent from now on.")

    stop_tests.short_description = "Stop the test and send only the original"

    def start_new_tests(self, request, queryset):
        started = 0
        for email_type in sorted(set(queryset.values_list("email_type", flat=True))):
            if not has_versions(email_type):
                self.message_user(request, f"{email_type} has no other versions in the settings.", level="warning")
                continue
            newest = email_tests.current_test(email_type)
            if newest.status == EmailTest.STATUS_RUNNING:
                email_tests.stop_test(newest, by=request.user, note="A new test was started.")
            email_tests.start_test(email_type, by=request.user)
            started += 1
        self.message_user(request, f"Started {started} new test(s).")

    start_new_tests.short_description = "Start a new test of this email type"
