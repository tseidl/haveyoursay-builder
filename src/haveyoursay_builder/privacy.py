"""What is kept from the portal's answers: allow-lists of fields, applied before anything is written.

Only the fields named here reach disk. A field the portal adds later is dropped until it is
added to a list on purpose. Contact data of Commission staff on publications (`authorName`,
`authorSurname`, `authorMail`, `authorPhoneNumber`, `surveyContactMail`) is never listed, and
e-mail addresses inside the Commission's free text are replaced.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

# E-mail addresses in the Commission's free text (rare, but they can name a person).
EMAIL = re.compile(r"(?:mailto:)?[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
EMAIL_REMOVED = "[e-mail removed]"

# One entry in the list of all initiatives (searchInitiatives).
LIST_ENTRY_FIELDS = ("id", "initiativeStatus", "reference", "foreseenActType", "shortTitle")
CURRENT_STATUS_FIELDS = (
    "frontEndStage",
    "receivingFeedbackStatus",
    "feedbackStartDate",
    "feedbackEndDate",
)

# One initiative's detail (groupInitiatives), without its publications.
INITIATIVE_FIELDS = (
    "id",
    "shortTitle",
    "reference",
    "dg",
    "unit",
    "foreseenActType",
    "stage",
    "initiativeStatus",
    "receivingFeedbackStatus",
    "isMajor",
    "isEvaluation",
    "publishedDate",
    "createdDate",
    "modifiedDate",
    "initiativeCategory",
    "betterRegulationRequirement",
    "committee",
    "expertGroup",
    "dossierSummary",
)
CODE_FIELDS = ("code", "label")
LEGAL_BASIS_FIELDS = ("documentLegal", "article", "paragraph", "alinea", "point", "phrase")

# One publication of an initiative.
PUBLICATION_FIELDS = (
    "id",
    "type",
    "title",
    "reference",
    "referenceNumber",
    "groupId",
    "stage",
    "frontEndStage",
    "initiativeStatus",
    "receivingFeedbackStatus",
    "publishedDate",
    "adoptionDate",
    "endDate",
    "feedbackPeriod",
    "plannedPeriod",
    "plannedStartDate",
    "plannedEndDate",
    "totalFeedback",
    "isCurrent",
    "consultationObjective",
    "targetGroups",
)
LINK_FIELDS = ("label", "url")

# One file the Commission published at a publication (the portal's "attachments" of a publication).
DOCUMENT_FIELDS = (
    "id",
    "documentId",
    "type",
    "category",
    "workType",
    "workGroup",
    "language",
    "title",
    "filename",
    "pages",
    "size",
    "reference",
    "registrationNumber",
    "date",
    "published",
    "isOriginal",
)


# Keep only the named fields of a record.
def keep(record: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    return {field: record[field] for field in fields if field in record}


# Keep the named fields of every dictionary in a list, skipping anything that is not one.
def keep_each(items: Any, fields: Iterable[str]) -> list[dict[str, Any]]:
    fields = tuple(fields)
    return [keep(item, fields) for item in (items or []) if isinstance(item, dict)]


# Phone numbers: in international format (+49 30 1234567, 0033 1 ...), or after a label (Tel., Tél.,
# Telefon, Phone, Fax, Mobile ...). Letterheads and signatures carry them, sometimes direct lines
# of persons (in about 17% of attachment texts, 14 December 2026).
PHONE = re.compile(
    r"(?:(?<![\w+/.\-=_%#:)])(?:\+|00\s?)[1-9][\d\s./()-]{6,22}\d"  # not inside URLs, DOIs or ids
    r"|\b(?:Tel|Tél|Telefon|Téléphone|Telephone|Phone|Fax|Mobile?|Mob|Handy|Tfn|Puh|Cell)\.?\s*[:.]?\s*"
    r"\(?0[\d\s./()-]{5,20}\d)",
    re.IGNORECASE,
)
PHONE_REMOVED = "[phone removed]"
THOUSANDS = re.compile(r"^\+?\d{1,3}(?:[ .,]\d{3}){2,}$")  # "+100 000 000": a figure, not a phone number
REGISTER_NUMBER = re.compile(r"^\d{9,13}-\d{2}$")  # an EU Transparency Register number, an organisation's id
NOT_A_PHONE_BEFORE = re.compile(r"(register|iban|bic|swift|doi|isbn|issn|vat|tva|iva|ust|account|konto|"
                                r"reference|ref\.|no\.|nr\.|n°|number|p\.|pp\.|page|s\.)\W*$", re.IGNORECASE)


# A phone number match replaced, unless it is too short or long to be one, or a figure in thousands.
def _phone(match: re.Match) -> str:
    found = match.group(0)
    digits = sum(character.isdigit() for character in found)
    before = match.string[max(0, match.start() - 30): match.start()]
    if (not 7 <= digits <= 15 or THOUSANDS.match(found.strip()) or REGISTER_NUMBER.match(found.strip())
            or NOT_A_PHONE_BEFORE.search(before)):
        return found
    label = re.match(r"\D+", found) if not found.lstrip().startswith(("+", "0")) else None
    return (label.group(0) if label else "") + PHONE_REMOVED


# A free text with e-mail addresses and phone numbers replaced.
def scrub_contacts(text: str) -> str:
    return PHONE.sub(_phone, EMAIL.sub(EMAIL_REMOVED, text))


# Replace e-mail addresses and phone numbers in the free-text fields of a record.
def scrub_emails(record: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    for field in fields:
        if isinstance(record.get(field), str):
            record[field] = scrub_contacts(record[field])
    return record


# The kept part of one entry in the list of all initiatives.
def clean_list_entry(entry: dict[str, Any]) -> dict[str, Any]:
    kept = keep(entry, LIST_ENTRY_FIELDS)
    kept["topics"] = keep_each(entry.get("topics"), CODE_FIELDS)
    kept["currentStatuses"] = keep_each(entry.get("currentStatuses"), CURRENT_STATUS_FIELDS)
    return kept


# The kept part of one publication, with its Commission documents.
def clean_publication(publication: dict[str, Any]) -> dict[str, Any]:
    kept = scrub_emails(keep(publication, PUBLICATION_FIELDS), ("title", "consultationObjective", "targetGroups"))
    kept["usefulLinks"] = [
        scrub_emails(link, ("label", "url"))
        for link in keep_each(publication.get("usefulLinks"), LINK_FIELDS)
    ]
    kept["attachments"] = keep_each(publication.get("attachments"), DOCUMENT_FIELDS)
    return kept


# The kept part of one initiative's detail, with its publications.
def clean_initiative(detail: dict[str, Any]) -> dict[str, Any]:
    kept = scrub_emails(keep(detail, INITIATIVE_FIELDS), ("dossierSummary",))
    kept["topics"] = keep_each(detail.get("topics"), CODE_FIELDS)
    kept["policyAreas"] = keep_each(detail.get("policyAreas"), CODE_FIELDS)
    kept["legalBasis"] = keep_each(detail.get("legalBasis"), LEGAL_BASIS_FIELDS)
    kept["publications"] = [
        clean_publication(publication)
        for publication in detail.get("publications") or []
        if isinstance(publication, dict)
    ]
    return kept


# --- Feedback -----------------------------------------------------------------------------

# One feedback. `feedback` is the original text; `feedbackTextUserLanguage` is the portal's
# English version of feedback written in another language, where it offers one.
FEEDBACK_FIELDS = (
    "id",
    "publicationId",
    "dateFeedback",
    "userType",
    "organization",
    "companySize",
    "trNumber",
    "scope",
    "country",
    "language",
    "status",
    "publication",
    "feedback",
    "feedbackTextUserLanguage",
)
# Kept only when names of persons are switched on.
NAME_FIELDS = ("firstName", "surname")
# One file attached to a feedback.
ATTACHMENT_FIELDS = ("id", "documentId", "fileName", "pages", "size")


# Types of respondent that are private persons, whatever they typed as organisation.
CITIZEN_TYPES = ("EU_CITIZEN", "NON_EU_CITIZEN")


# True if a feedback counts as an organisation's: it names an organisation and its respondent
# is not of a citizen type. Failing closed: a citizen who typed their own name into the
# organisation field does not end up in a public `organisation` column.
def is_organisation(item: dict[str, Any]) -> bool:
    return bool((item.get("organization") or "").strip()) and item.get("userType") not in CITIZEN_TYPES


# Why the privacy settings leave a feedback out ("rejected", "without_organisation"), or None.
def left_out_reason(
    item: dict[str, Any], feedback_without_organisation: bool, include_rejected: bool
) -> str | None:
    if item.get("status") == "REJECTED" and not include_rejected:
        return "rejected"
    if not is_organisation(item) and not feedback_without_organisation:
        return "without_organisation"
    return None


# True if a feedback is left out only because it was rejected. Its id and status are kept
# (nothing else), so that a dataset holding it from before can record the rejection.
def rejected_only(item: dict[str, Any], feedback_without_organisation: bool) -> bool:
    return item.get("status") == "REJECTED" and (is_organisation(item) or feedback_without_organisation)


# The kept part of one feedback that the privacy settings let through.
def clean_feedback(item: dict[str, Any], person_names: bool) -> dict[str, Any]:
    kept = scrub_emails(keep(item, FEEDBACK_FIELDS), ("feedback", "feedbackTextUserLanguage"))
    if person_names:
        for field in NAME_FIELDS:
            value = (item.get(field) or "").strip()
            if value:  # the portal sends "" for a missing name
                kept[field] = value
    kept["attachments"] = keep_each(item.get("attachments"), ATTACHMENT_FIELDS)
    return kept


# --- Campaigns ----------------------------------------------------------------------------

# One campaign of written feedback: identical submissions the portal lists once. Only its id
# and number of submissions are kept, to explain the portal's count; the representative text
# is a citizen's submission as a rule, and campaigns are not part of the data.
CAMPAIGN_FIELDS = ("id", "totalFeedback")


# The kept part of one campaign.
def clean_campaign(campaign: dict[str, Any]) -> dict[str, Any]:
    return keep(campaign, CAMPAIGN_FIELDS)
