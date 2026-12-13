import re
from collections.abc import Mapping
from dataclasses import dataclass, field

AUTO_STOP_SCOPE_CATEGORY = "category"
AUTO_STOP_SCOPE_EMAIL_TYPE = "email_type"
AUTO_STOP_ALLOWED_SCOPES = {AUTO_STOP_SCOPE_CATEGORY, AUTO_STOP_SCOPE_EMAIL_TYPE}

# Reserved unsubscribe category: a row with this category stops every email to the address.
ALL_CATEGORY = "all"


# The name of the version every email type has: its own subject and its own template folder.
ORIGINAL_VERSION = "original"


@dataclass(frozen=True)
class EmailVersion:
    """
    Another version of an email type, sent to some recipients so the versions can be compared.

    It gets the same context as the original. Leave a field unset to keep the original's.

    Args:
        subject: Subject line for this version.
        template: Folder under `email_queue/` with this version's `body.txt` (and optional
            `body.html`), e.g. "welcome_short" for `email_queue/welcome_short/body.txt`.
    """

    subject: str | None = None
    template: str | None = None

    def __post_init__(self):
        if not self.subject and not self.template:
            raise ValueError("An email version must change the subject, the template, or both.")


@dataclass(frozen=True)
class EmailTypeConfig:
    """
    Configuration for a specific email type.

    Args:
        subject: Email subject line (can use Django template variables like {{ user_name }})
        category: Unsubscribe category for this email type (e.g., "marketing", "notification")
        allow_inactive: Whether to send to inactive users (default: False)
        require_verified_email: Whether to require verified email (default: True)
        skip_sending_if_unsubscribed: Whether to skip sends for unsubscribed recipients (default: True)
        include_unsubscribe_footer: Whether to append unsubscribe footer to the rendered email.
            If unset, defaults to skip_sending_if_unsubscribed behavior.
        auto_stop_on_reply: Whether inbound replies should trigger automatic send suppression (default: False)
        auto_stop_scope: Suppression scope when auto-stop is enabled ("category" or "email_type")
        versions: Other versions of this email, by name, e.g. {"short": EmailVersion(subject="Hi")}.
            Each email is sent as the original or as one of these, and the version is recorded on it.
    """

    subject: str
    category: str = "notification"
    allow_inactive: bool = False
    require_verified_email: bool = True
    skip_sending_if_unsubscribed: bool = True
    include_unsubscribe_footer: bool | None = None
    auto_stop_on_reply: bool = False
    auto_stop_scope: str = AUTO_STOP_SCOPE_CATEGORY
    versions: Mapping[str, EmailVersion] = field(default_factory=dict)

    def __post_init__(self):
        for name, version in self.versions.items():
            if name == ORIGINAL_VERSION:
                raise ValueError(f"'{ORIGINAL_VERSION}' is the name of the email type's own version.")
            if not re.fullmatch(r"[a-z0-9_]{1,50}", name):
                raise ValueError(
                    f"Invalid version name '{name}': use up to 50 lowercase letters, digits and underscores."
                )
            if not isinstance(version, EmailVersion):
                raise ValueError(f"Version '{name}' must be an EmailVersion.")
        category = (self.category or "").strip().lower().replace(" ", "_")
        if category == ALL_CATEGORY:
            raise ValueError(
                f"Email type category '{self.category}' is reserved: 'all' means unsubscribed from every "
                "email and cannot be used as an email type's category."
            )
        scope = (self.auto_stop_scope or AUTO_STOP_SCOPE_CATEGORY).strip().lower().replace(" ", "_")
        if scope not in AUTO_STOP_ALLOWED_SCOPES:
            allowed = ", ".join(sorted(AUTO_STOP_ALLOWED_SCOPES))
            raise ValueError(f"Invalid auto_stop_scope '{self.auto_stop_scope}'. Allowed values: {allowed}")
        object.__setattr__(self, "auto_stop_scope", scope)
