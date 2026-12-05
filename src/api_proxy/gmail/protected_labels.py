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

# The form of the id Gmail gives a label a person makes: ``Label_`` and a
# number. Only that form is taken as an entry. A label's name can pass for a
# looser form (``relay-ok``), and Gmail's own labels (INBOX, TRASH) are not
# what the setting is for. Every id of this form passes
# ``validate_resource_id`` in gmail/handlers.py, so it can reach the check.
_ID_FORM = re.compile(r"^label_[1-9][0-9]*\Z", re.IGNORECASE | re.ASCII)
_NUMBERED = re.compile(r"^label_([0-9]+)\Z", re.IGNORECASE | re.ASCII)

_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


def _fold(label_id: str) -> str:
    """
    What two spellings of one label id have in common, for comparison:
    ``Label_`` in any letter case with the same number, leading zeros or not.
    Anything else is compared ASCII-uppercased.
    """
    numbered = _NUMBERED.match(label_id)
    if numbered:
        return f"LABEL_{int(numbered.group(1))}"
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


def count_labels(ids) -> int:
    """How many labels the ids name: two spellings of one id are one label."""
    return len({_fold(label_id) for label_id in ids})


def unusable_ids(ids) -> list[str]:
    """
    The configured entries that are not of a label id's form, sorted.

    The likely cause is a label's name where its id belongs. Such an entry
    would protect nothing, so startup reports it as an error instead of
    carrying it silently. A name made only of digits after ``Label_`` is the
    one kind this cannot tell from an id.
    """
    return sorted(entry for entry in ids if not _ID_FORM.match(entry))


def protected_among(add_ids: list[str] | None, protected: frozenset[str]) -> list[str]:
    """
    The ids in ``add_ids`` that are protected, as the caller wrote them.

    Compared without regard to ASCII letter case or to leading zeros in the
    number. Whether Gmail itself reads a label id that loosely is not
    documented, and refusing a little too much is the safe side: the only
    thing lost is the ability to add a label whose id differs from a protected
    one in those ways alone.
    """
    if not add_ids or not protected:
        return []
    folded = {_fold(label_id) for label_id in protected}
    return [label_id for label_id in add_ids if _fold(label_id) in folded]
