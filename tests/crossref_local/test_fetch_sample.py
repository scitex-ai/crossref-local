"""Sample downloads and offline queries against an invented HTTP response."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from click.testing import CliRunner

from crossref_local import fetch_sample
from crossref_local._core import sample, sample_store
from crossref_local.cli import cli


@pytest.fixture
def crossref_response():
    records = [
        {
            "DOI": doi,
            "title": ["Invented astronomy paper"],
            "container-title": ["Invented journal"],
            "published": {"date-parts": [[2024]]},
            "abstract": "Repeated observations toward a black hole.",
            "license": [
                {
                    "URL": "https://creativecommons.org/licenses/by/4.0/",
                    "content-version": "vor",
                }
            ],
        }
        for doi in sample.DOIS
    ]
    records[1]["reference"] = [{"DOI": sample.DOIS[0]}]
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = json.dumps(
                {"message": {"items": records, "total-results": len(records)}}
            )
            encoded = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/works", records, requests
        finally:
            server.shutdown()
            thread.join()


def test_sample_request_has_no_contact(crossref_response):
    # Arrange
    source, _, requests = crossref_response
    # Act
    sample.download(source)
    # Assert
    assert set(parse_qs(urlsplit(requests[0]).query)) == {"filter", "rows", "select"}


def test_sample_rejects_missing_doi(crossref_response):
    # Arrange
    source, records, _ = crossref_response
    # Act
    missing = records.pop()
    # Assert
    with pytest.raises(sample.SampleError, match=missing["DOI"]):
        sample.download(source)


def test_sample_keeps_licensed_abstracts(crossref_response):
    # Arrange
    source, _, _ = crossref_response
    # Act
    data, _ = sample.download(source)
    # Assert
    assert (
        json.loads(data.splitlines()[1])["abstract"]
        == "Repeated observations toward a black hole."
    )


def test_dry_run_does_not_create_destination(tmp_path):
    # Arrange
    folder = tmp_path / "sample"
    # Act
    result = CliRunner().invoke(cli, ["fetch-sample", "--to", str(folder), "--dry-run"])
    # Assert
    assert (result.exit_code, folder.exists()) == (0, False)


def test_sample_refuses_nonempty_destination(tmp_path):
    # Arrange
    original = tmp_path / "original"
    # Act
    original.write_text("existing data")
    # Assert
    with pytest.raises(sample.SampleError, match="not empty"):
        fetch_sample(tmp_path)


def test_interrupted_sample_resumes_and_searches_offline(tmp_path, crossref_response):
    # Arrange
    source, _, _ = crossref_response
    folder = tmp_path / "sample in a directory with spaces"
    with sample_store._destination(folder):
        sample._write_part(folder / "parts", source)

    # Act
    fetch_sample(folder)
    report = json.loads((folder / "sample.json").read_text())
    try:
        env = dict(os.environ, SCITEX_STORE_DSN=report["dsn"], CROSSREF_LOCAL_MODE="db")
        query = (
            "import json; from crossref_local import get_citing; "
            f"print(json.dumps(get_citing({sample.DOIS[0]!r})))"
        )
        citing = json.loads(
            subprocess.check_output([sys.executable, "-c", query], env=env)
        )
    finally:
        subprocess.run(
            [report["pg_ctl"], "-D", folder / "postgres", "-m", "fast", "stop"],
            check=True,
            capture_output=True,
        )

    # Assert
    assert citing == [sample.DOIS[1]]


def test_sample_rejects_abstract_without_cc_by(crossref_response):
    # Arrange
    source, records, _ = crossref_response
    # Act
    records[0]["license"].clear()
    # Assert
    with pytest.raises(sample.SampleError, match="CC BY"):
        sample.download(source)
