"""The app previews PDF bytes in its own renderer; direct navigation must not enter an active PDF viewer."""

import pytest
from pypdf.generic import DictionaryObject, NameObject, TextStringObject

from tests.support.content import pdf, stored


@pytest.mark.parametrize("who", ["admin", "owner_a"])
def test_pdf_actions_are_delivered_as_download_bytes_for_both_office_and_client(cast, who):
    def action(writer):
        writer._root_object[NameObject("/OpenAction")] = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/S"): NameObject("/JavaScript"),
                    NameObject("/JS"): TextStringObject("app.alert('SYNTHETIC PDF ACTION');"),
                }
            )
        )

    raw = pdf(("SYNTHETIC client PDF",), edit=action)
    document = stored(
        cast.A,
        "synthetic-actions.pdf",
        raw,
        source="client",
        uploaded_by=cast.owner_a,
        right="documents",
        kind="document",
    )
    client = cast.client(who)
    path = cast.page(cast.A, f"documents/{document.id}/")
    for headers in (
        {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"},
        {"Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors"},
    ):
        response = client.get(path + "view/", headers=headers)
        assert response.status_code == 200, response.content
        assert response["Content-Type"] == "application/pdf"
        assert response["Content-Disposition"].startswith("attachment; filename*=UTF-8''")
        assert "synthetic-actions.pdf" in response["Content-Disposition"]
        assert response["Content-Security-Policy"].startswith("sandbox;")
        assert (
            response.content == raw
        )  # PDF.js fetch and explicit original download retain the original bytes
    download = client.get(path + "download/")
    assert download.status_code == 200 and download.content == raw
    assert download["Content-Disposition"].startswith("attachment;")
    refused = cast.client("owner_b").get(path + "view/")
    assert refused.status_code == 404 and b"SYNTHETIC client PDF" not in refused.content
