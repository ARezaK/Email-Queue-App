"""Which version of an email type an email is sent as."""
from django.conf import settings

from .types import ORIGINAL_VERSION


def version_names(email_type: str) -> list[str]:
    """The versions of an email type: the original first, then the ones listed in its config."""
    config = getattr(settings, "EMAIL_QUEUE_TYPES", {}).get(email_type)
    if config is None:
        return [ORIGINAL_VERSION]
    return [ORIGINAL_VERSION, *config.versions]


def has_versions(email_type: str) -> bool:
    return len(version_names(email_type)) > 1


def pick_version(email_type: str) -> str:
    """
    The version the next email of this type is sent as.

    The email type's test decides: every version is equally likely while it runs, and after it the
    winner, or the original, is sent to everyone (see email_tests). An email type with no other
    versions gives "" so its emails are not marked as part of a test.
    """
    names = version_names(email_type)
    if len(names) == 1:
        return ""
    from .email_tests import version_for_next_email

    return version_for_next_email(email_type, names)
