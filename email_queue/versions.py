"""Which version of an email type an email is sent as."""
import random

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

    Every version is equally likely. An email type with no other versions gives "" so its emails
    are not marked as part of a comparison.
    """
    names = version_names(email_type)
    if len(names) == 1:
        return ""
    return random.choice(names)
