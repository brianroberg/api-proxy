"""Protected Gmail labels: labels no caller may add through the proxy.

The operator applies these labels by hand in Gmail, to mark a thread as one an
agent may do more with. An agent that could apply the label itself would be
granting itself that permission, so the proxy refuses any request that adds
one. Removing a protected label is allowed, since that only takes permission
away.

Labels are identified by their Gmail id (``Label_4896…``), never by name: an
id survives a rename, and a second label given the same name does not acquire
it. The functions here are pure; the refusal is in ``gmail/handlers.py`` and
the startup report in ``main.py``.
"""

import re
import string

PROTECTED_LABELS_ENV = "PROTECTED_LABEL_IDS"

# The form a label id must have to pass ``validate_resource_id`` in
# gmail/handlers.py. An entry of any other form could never equal an id in a
# request that got as far as the protection check.
_ID_FORM = re.compile(r"^[a-zA-Z0-9_-]+\Z")

_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


def _fold(label_id: str) -> str:
    """ASCII-uppercase, for comparison. Ids that reach a comparison are ASCII."""
    return label_id.translate(_ASCII_UPPER)


def parse_protected_label_ids(raw: str | None) -> frozenset[str]:
    """
    Parse the PROTECTED_LABEL_IDS value: comma-separated label ids, trimmed,
    empty entries dropped. None, empty and whitespace-only all mean nothing is
    protected.
    """
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def unusable_ids(ids) -> list[str]:
    """
    The configured entries that are not of a label id's form, sorted.

    The likely cause is a label's name where its id belongs. Such an entry
    protects nothing, so startup reports it as an error instead of carrying it
    silently.
    """
    return sorted(entry for entry in ids if not _ID_FORM.match(entry))


def protected_among(add_ids: list[str] | None, protected: frozenset[str]) -> list[str]:
    """
    The ids in ``add_ids`` that are protected, as the caller wrote them.

    Compared without regard to ASCII letter case. Whether Gmail itself reads a
    label id case-insensitively is not documented, and refusing a little too
    much is the safe side: the only thing lost is the ability to add a label
    whose id differs from a protected one in case alone.
    """
    if not add_ids or not protected:
        return []
    folded = {_fold(label_id) for label_id in protected}
    return [label_id for label_id in add_ids if _fold(label_id) in folded]
