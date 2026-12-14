"""Invented portal answers for tests, shaped like the real ones. No real person appears here.

Fields that must never reach disk carry the marker CANARY, so a test can search every file
a command wrote and prove that nothing of them got through.
"""

import math

import pytest
from responses import matchers

from haveyoursay_builder.api import API_BASE, PAGE_SIZE

CANARY = "CANARY-7f3a"


# One entry in the list of all initiatives, as searchInitiatives returns it.
def list_entry(initiative_id, title, act_type="PROP_REG", topics=("DIGITAL",), feedback="CLOSED"):
    return {
        "id": float(initiative_id),  # the portal sends ids in this list as floats
        "initiativeStatus": "ACTIVE",
        "reference": f"Ares(2020){initiative_id}",
        "foreseenActType": act_type,
        "shortTitle": title,
        "topics": [{"code": code, "label": code.title()} for code in topics],
        "initiativeTranslations": [{"language": "DE", "value": f"{title} (de)"}],
        "currentStatuses": [
            {
                "frontEndStage": "ADOPTION_WORKFLOW",
                "receivingFeedbackStatus": feedback,
                "feedbackStartDate": "2020/06/02 13:10:07",
                "feedbackEndDate": "2020/09/08 23:00:00",
                "someNewField": CANARY,
            }
        ],
    }


# One page of searchInitiatives.
def list_page(entries, page, total_pages):
    return {
        "exactMatch": "True",
        "initiativeResultDtoPage": {
            "content": entries,
            "number": page,
            "totalPages": total_pages,
            "totalElements": len(entries) * total_pages,
        },
    }


# One Commission document at a publication.
def document(document_id, work_type="PROP_REG", language="EN"):
    return {
        "id": document_id,
        "documentId": f"090166e5{document_id:08d}",
        "type": "MAIN",
        "category": "ACT",
        "workType": work_type,
        "workGroup": "COM(2020)825",
        "language": language,
        "title": "Proposal",
        "filename": f"doc-{document_id}.pdf",
        "pages": 12,
        "size": 345678,
        "published": True,
        "isOriginal": language == "EN",
        "ersFileName": CANARY,
    }


# One publication of an initiative, with staff contact data that must be dropped.
def publication(
    publication_id,
    kind="CALL_FOR_EVIDENCE",
    total_feedback=0,
    feedback="CLOSED",
    reference_number="PLAN/2020/1",
    documents=(),
    published="2020/06/02 13:10:07",
    end="2020/09/08 23:00:00",
    title=None,
):
    return {
        "id": publication_id,
        "type": kind,
        "title": title or f"Publication {publication_id}",
        "reference": "Some_Reference",
        "referenceNumber": reference_number,
        "groupId": 1,
        "receivingFeedbackStatus": feedback,
        "publishedDate": published,
        "endDate": end,
        "totalFeedback": total_feedback,
        "isCurrent": False,
        "attachments": list(documents),
        "usefulLinks": [{"label": "Questionnaire", "url": "https://example.org/q"}],
        "publicationTranslations": [{"field": "title", "language": "DE", "value": "Titel"}],
        "authorName": CANARY,
        "authorSurname": CANARY,
        "authorMail": f"{CANARY}@example.org",
        "authorPhoneNumber": CANARY,
        "surveyContactMail": f"{CANARY}@example.org",
    }


# One initiative's detail, as groupInitiatives returns it.
def initiative(
    initiative_id, title, publications=(), dg="CNECT", published="2020/06/02 13:10:07", act_type="PROP_REG"
):
    return {
        "id": initiative_id,
        "shortTitle": title,
        "reference": f"Ares(2020){initiative_id}",
        "dg": dg,
        "unit": "UNIT-A1",
        "foreseenActType": act_type,
        "stage": "ADOPTION_WORKFLOW",
        "initiativeStatus": "ACTIVE",
        "receivingFeedbackStatus": "CLOSED",
        "isMajor": True,
        "isEvaluation": False,
        "publishedDate": published,
        "topics": [{"code": "DIGITAL", "label": "Digital economy and society", "id": 1}],
        "policyAreas": [{"code": "DSM", "label": "Digital Single Market", "id": 2}],
        "legalBasis": [],
        "initiativeCategory": [],
        "dossierSummary": f"Summary of {title}.",
        "initiativeTranslations": [{"language": "DE", "value": "Titel"}],
        "publications": list(publications),
    }


@pytest.fixture
def canary():
    return CANARY


# A small invented portal: the DSA and DMA share a questionnaire as twins (two ids, same
# reference number; only the DSA's lists the answer table) and a call for evidence under one
# id listed by both; the Data Act has four publications; one recent initiative is open.
def small_portal():
    future = "2099/12/22 23:59:00"
    details = {
        12417: initiative(
            12417,
            "Digital Services Act: deepening the Internal Market",
            publications=[
                publication(13127, "OPC_LAUNCHED", 2863, reference_number="PLAN/2020/7444",
                            title="Digital Services Act package: open public consultation",
                            documents=[document(1, "CONTRIBUTIONS_METADATA"), document(2, "FACT_SUM_REPORT_CONSULT")]),
                publication(14000, "CALL_FOR_EVIDENCE", 120, reference_number="PLAN/2020/7444"),
            ],
        ),
        12418: initiative(
            12418,
            "Ex ante regulatory instrument for gatekeepers",
            publications=[
                publication(25545, "OPC_LAUNCHED", 2863, reference_number="PLAN/2020/7444",
                            title="Digital Services Act package: open public consultation"),
                # The same call for evidence as under 12417: one id listed by both initiatives.
                publication(14000, "CALL_FOR_EVIDENCE", 120, reference_number="PLAN/2020/7444"),
            ],
        ),
        13045: initiative(
            13045,
            "Data Act",
            dg="CNECT",
            publications=[
                publication(14614, "INIT_PLANNED", 0, feedback="DISABLED", reference_number=None),
                publication(14626, "IMPACT_ASSESS_INCEP", 91, reference_number="PLAN/2021/1"),
                publication(14627, "OPC_LAUNCHED", 449, reference_number="PLAN/2021/2"),
                publication(15717, "PROP_REG", 163, reference_number="COM(2022)68", documents=[document(3)]),
            ],
        ),
        19595: initiative(
            19595,
            "Common incident reporting templates for maintaining cybersecurity",
            dg="CNECT",
            act_type="REG_IMPL",
            published="2026/11/24 17:51:00",
            publications=[
                publication(30001, "REG_IMPL_DRAFT", 0, feedback="OPEN", end=future, reference_number="PLAN/2026/9"),
            ],
        ),
    }
    entries = [
        list_entry(19595, details[19595]["shortTitle"], act_type="REG_IMPL", feedback="OPEN"),
        list_entry(13045, "Data Act"),
        list_entry(12418, details[12418]["shortTitle"]),
        list_entry(12417, details[12417]["shortTitle"]),
    ]
    return entries, details


# Register the small portal with the `responses` mock: the list in pages of two, and details.
def mock_portal(rsps, entries, details, missing=()):
    pages = [entries[i : i + 2] for i in range(0, len(entries), 2)]
    for number, page_entries in enumerate(pages):
        answer = list_page(page_entries, number, len(pages))
        answer["initiativeResultDtoPage"]["totalElements"] = len(entries)
        rsps.get(
            API_BASE + "/brpapi/searchInitiatives",
            json=answer,
            match=[matchers.query_param_matcher({"size": "100", "page": str(number)})],
        )
    for initiative_id, detail in details.items():
        rsps.get(f"{API_BASE}/brpapi/groupInitiatives/{initiative_id}", json=detail)
    for initiative_id in missing:
        rsps.get(f"{API_BASE}/brpapi/groupInitiatives/{initiative_id}", status=404, body=b"not found")


# One feedback as allFeedback returns it. Names and the login carry the marker.
def feedback_item(
    feedback_id, publication_id, organisation="Example Industry Association", user_type="BUSINESS_ASSOCIATION",
    status="PUBLISHED", attachments=1, text="We support the proposal.",
):
    return {
        "id": feedback_id,
        "publicationId": publication_id,
        "dateFeedback": "2021/06/25 10:00:00",
        "userType": user_type,
        "organization": organisation,
        "companySize": "LARGE" if organisation else None,
        "trNumber": "123456789-01" if organisation else None,
        "country": "BEL",
        "language": "EN",
        "status": status,
        "publication": "WITHINFO",
        "publicationStatus": "CLOSED",
        "feedback": text,
        "firstName": f"First{CANARY}",
        "surname": f"Last{CANARY}",
        "login": CANARY,
        "isMyFeedback": False,
        "referenceInitiative": "Ares(2021)1",
        "attachments": [
            {"id": feedback_id * 10 + n, "documentId": f"doc-{feedback_id}-{n}", "fileName": f"paper-{n}.pdf",
             "ersFileName": CANARY, "pages": 3, "size": 1000, "pdfSize": 900, "isRendered": True}
            for n in range(attachments)
        ],
    }


# Invented feedback on a publication: every third from a citizen, every seventh rejected.
def items_for(publication_id, count, first_id=1000):
    items = []
    for n in range(count):
        feedback_id = first_id + n
        if n % 3 == 0:
            items.append(feedback_item(feedback_id, publication_id, organisation="", user_type="EU_CITIZEN"))
        elif n % 7 == 0:
            items.append(feedback_item(feedback_id, publication_id, status="REJECTED"))
        else:
            items.append(feedback_item(feedback_id, publication_id))
    return items


# Register a publication's feedback with the mock: pages in ascending order, and the probe.
def mock_feedback(rsps, publication_id, items):
    total = len(items)
    pages = math.ceil(total / PAGE_SIZE)
    for page in range(max(pages, 1)):
        rsps.get(
            API_BASE + "/api/allFeedback",
            json={"content": items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE], "totalElements": total, "totalPages": pages},
            match=[matchers.query_param_matcher(
                {"publicationId": str(publication_id), "size": "100", "page": str(page), "sort": "id,asc"}
            )],
        )
    rsps.get(
        API_BASE + "/api/allFeedback",
        json={"content": items[-1:], "totalElements": total, "totalPages": total},
        match=[matchers.query_param_matcher(
            {"publicationId": str(publication_id), "size": "1", "page": "0", "sort": "id,desc"}
        )],
    )
