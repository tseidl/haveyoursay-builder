"""Tests for the allow-lists: only named fields survive."""

import json

import pytest

from conftest import document, initiative, list_entry, publication

from haveyoursay_builder.privacy import clean_initiative, clean_list_entry


# Staff contact data and unknown fields are dropped from an initiative's detail at every level.
def test_clean_initiative_drops_staff_data_and_unknown_fields(canary):
    detail = initiative(
        13045,
        "Data Act",
        publications=[publication(14627, "OPC_LAUNCHED", 449, documents=[document(1)])],
    )
    detail["aBrandNewPortalField"] = canary
    cleaned = clean_initiative(detail)
    assert canary not in json.dumps(cleaned)
    assert "initiativeTranslations" not in cleaned
    kept_publication = cleaned["publications"][0]
    assert kept_publication["totalFeedback"] == 449
    assert kept_publication["referenceNumber"] == "PLAN/2020/1"
    assert kept_publication["attachments"][0]["workGroup"] == "COM(2020)825"
    assert "authorName" not in kept_publication
    assert cleaned["topics"] == [{"code": "DIGITAL", "label": "Digital economy and society"}]


# A list entry keeps title, codes and current statuses, nothing else.
def test_clean_list_entry(canary):
    cleaned = clean_list_entry(list_entry(12417, "Digital Services Act"))
    assert canary not in json.dumps(cleaned)
    assert cleaned["shortTitle"] == "Digital Services Act"
    assert cleaned["currentStatuses"][0]["receivingFeedbackStatus"] == "CLOSED"
    assert "initiativeTranslations" not in cleaned


# E-mail addresses in the Commission's free text are replaced.
def test_emails_in_free_text_are_removed():
    detail = initiative(1, "Something", publications=[publication(2)])
    detail["dossierSummary"] = "Contact jane.doe@ec.europa.eu for details."
    detail["publications"][0]["consultationObjective"] = "Write to mailto:unit-x@ec.europa.eu please."
    detail["publications"][0]["usefulLinks"] = [{"label": "Mail us", "url": "mailto:someone@example.org"}]
    cleaned = json.dumps(clean_initiative(detail))
    assert "@" not in cleaned
    assert cleaned.count("[e-mail removed]") == 3


# Organisations' published feedback is kept without names, login or internal fields.
def test_feedback_of_organisation_is_kept_without_names(canary):
    from conftest import feedback_item

    from haveyoursay_builder.privacy import clean_feedback, left_out_reason

    item = feedback_item(1, 10)
    assert left_out_reason(item, False, False) is None
    kept = clean_feedback(item, person_names=False)
    assert canary not in json.dumps(kept)
    assert kept["organization"] == "Example Industry Association"
    assert kept["attachments"][0]["fileName"] == "paper-0.pdf"


# Citizens' and rejected feedback are left out unless switched on; names only on request.
def test_feedback_rules():
    from conftest import feedback_item

    from haveyoursay_builder.privacy import clean_feedback, left_out_reason

    citizen = feedback_item(2, 10, organisation="", user_type="EU_CITIZEN")
    rejected = feedback_item(3, 10, status="REJECTED")
    assert left_out_reason(citizen, False, False) == "without_organisation"
    assert left_out_reason(citizen, True, False) is None
    assert left_out_reason(rejected, True, False) == "rejected"
    assert left_out_reason(rejected, False, True) is None
    named = clean_feedback(feedback_item(4, 10), person_names=True)
    assert named["firstName"].startswith("First")
    empty = feedback_item(5, 10)
    empty["firstName"] = ""
    assert "firstName" not in clean_feedback(empty, person_names=True)


# A citizen who typed something into the organisation field is still a citizen.
def test_citizen_type_with_organisation_text_is_not_an_organisation():
    from conftest import feedback_item

    from haveyoursay_builder.privacy import is_organisation, left_out_reason, rejected_only

    item = feedback_item(6, 10, organisation="My own name", user_type="EU_CITIZEN")
    assert not is_organisation(item)
    assert left_out_reason(item, False, False) == "without_organisation"
    rejected_org = feedback_item(7, 10, status="REJECTED")
    assert rejected_only(rejected_org, False)
    assert not rejected_only(feedback_item(8, 10, organisation="", user_type="EU_CITIZEN", status="REJECTED"), False)


# Phone numbers go, like e-mail addresses; figures, identifiers and references stay.
@pytest.mark.parametrize("text, expected", [
    ("Call +49 30 1234567 or 0033 1 44 55 66 77.", "Call [phone removed] or [phone removed]."),
    ("Tel.: 030 / 12 34 56-78, Fax 030 1234 5600", "Tel.: [phone removed], Fax [phone removed]"),
    ("Contact: jane.doe@example.org, Mobile: +32 475 12 34 56", "Contact: [e-mail removed], Mobile: [phone removed]"),
    ("an increase of +100 000 000 tonnes", None),
    ("Regulation 2019/1020, ISBN 978-3-16-148410-0", None),
    ("https://doi.org/10.1016/S2213-2600(15)00521-4", None),
    ("www.ofcom.org.uk/__data/assets/pdf_file/0023/241608/x.pdf", None),
    ("EU Transparency Register number: 00723343929-96", None),
    ("Official Journal L 251, P. 0012 - 0018", None),
])
def test_scrub_contacts(text, expected):
    from haveyoursay_builder.privacy import scrub_contacts

    assert scrub_contacts(text) == (expected if expected is not None else text)


# Comments are cleaned of e-mail addresses and phone numbers before anything is kept.
def test_feedback_text_is_scrubbed():
    from haveyoursay_builder.privacy import clean_feedback

    item = {"id": 1, "feedback": "Write to a@b.eu or call +49 30 1234567.",
            "feedbackTextUserLanguage": "Tel. 030 1234567"}
    kept = clean_feedback(item, person_names=False)
    assert kept["feedback"] == "Write to [e-mail removed] or call [phone removed]."
    assert kept["feedbackTextUserLanguage"] == "Tel. [phone removed]"
