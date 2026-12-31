#!/usr/bin/env python3
"""The one way a CrossRef item becomes a record, for updater and bulk loader."""

import pytest

from crossref_local._core.normalize import (
    TEXT_MAX_BYTES,
    clean_item,
    reference_dois,
    work_values,
)


def test_a_nul_character_is_removed():
    # Arrange
    item = {"title": ["a\x00b"]}
    # Act
    cleaned = clean_item(item)
    # Assert
    assert cleaned == {"title": ["ab"]}


def test_a_lone_surrogate_becomes_the_replacement_character():
    # Arrange
    item = {"title": ["a\ud800b"]}
    # Act
    cleaned = clean_item(item)
    # Assert
    assert cleaned == {"title": ["a\ufffdb"]}


def test_a_removed_nul_is_counted():
    # Arrange
    notes = {}
    # Act
    clean_item({"title": ["a\x00b"]}, notes)
    # Assert
    assert notes == {"nul_removed": 1}


def test_a_non_ascii_doi_is_kept_and_lower_cased():
    # Arrange
    item = {"DOI": "10.1/ÄRZTE-日本"}
    # Act
    values = work_values(item)
    # Assert
    assert values["doi"] == "10.1/ärzte-日本"


@pytest.mark.parametrize(
    "published",
    [
        None,
        {},
        {"date-parts": None},
        {"date-parts": []},
        {"date-parts": [None]},
        {"date-parts": [[None]]},
        {"date-parts": [["soon"]]},
        {"date-parts": [[99999]]},
        {"date-parts": "2020"},
        "2020",
    ],
)
def test_an_odd_date_gives_no_year(published):
    # Arrange
    item = {"DOI": "10.1/a", "published": published}
    # Act
    values = work_values(item)
    # Assert
    assert values["year"] is None


def test_a_missing_title_is_counted():
    # Arrange
    notes = {}
    # Act
    work_values({"DOI": "10.1/a", "title": []}, notes)
    # Assert
    assert notes["missing_title"] == 1


@pytest.mark.parametrize("name", TEXT_MAX_BYTES)
def test_very_long_searchable_text_is_cut_at_its_limit(name):
    # Arrange
    long = "é" * (TEXT_MAX_BYTES[name])
    item = {
        "DOI": "10.1/a",
        "title": [long],
        "abstract": long,
        "author": [{"family": long}],
        "container-title": [long],
    }
    # Act
    size = len(work_values(item)[name].encode("utf-8"))
    # Assert
    assert size <= TEXT_MAX_BYTES[name]


def test_references_are_unique_and_lower_cased():
    # Arrange
    item = {
        "reference": [{"DOI": "10.1/A"}, {"DOI": "10.1/a"}, {"key": "x"}, None],
    }
    # Act
    dois = reference_dois(item)
    # Assert
    assert dois == ["10.1/a"]


# EOF
