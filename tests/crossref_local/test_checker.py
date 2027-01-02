"""Regression tests for citation checking."""

from crossref_local import check_bibtex


def test_check_bibtex_keeps_keys_titles_and_dois(tmp_path):
    # Arrange
    bib = tmp_path / "references.bib"
    bib.write_text(
        """
@article{Direct, TiTlE = {Café studies}, DOI = {10.1126/science.aax0758}}
@article{ViaUrl, TITLE = {Another study}, URL = {https://doi.org/10.1000/example}}
@article{NoDoi, title = {No identifier}}
""",
        encoding="utf-8",
    )

    # Act
    result = check_bibtex(bib, validate_metadata=False)

    # Assert
    assert [(entry.source_key, entry.title, entry.identifier) for entry in result] == [
        ("Direct", "Café studies", "10.1126/science.aax0758"),
        ("ViaUrl", "Another study", "10.1000/example"),
        ("NoDoi", "No identifier", ""),
    ]
