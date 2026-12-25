"""A CrossRef-like ``/works`` server on localhost, for tests of the download.

It answers real HTTP requests: the update and created date filters, ``rows``,
``total-results`` and cursors, with the faults a test asks for. It is written
after CrossRef's documentation, not checked against the real service.
"""

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


EMPTY = "empty page"


class CrossrefServer:
    """``works`` is a list of ``(updated, created, item)``, dates as text.

    ``faults`` maps the number of a request (from 1) to what it gets instead of
    an answer: ``(status, headers, body)``, or a function that changes the
    message, or ``EMPTY``: a page without works that does not move the cursor.
    """

    def __init__(self, works, faults=None):
        self.works = list(works)
        self.faults = dict(faults or {})
        self.requests = []
        self.agents = []
        self.at_once = self.most_at_once = 0
        self._cursors = {}
        self._lock = threading.Lock()

    def __enter__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with outer._lock:
                    outer.at_once += 1
                    outer.most_at_once = max(outer.most_at_once, outer.at_once)
                status, headers, body = outer.answer(self.path, self.headers)
                with outer._lock:
                    outer.at_once -= 1
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}/works"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._http.shutdown()
        self._http.server_close()

    def _select(self, text):
        bounds = dict(part.split(":", 1) for part in text.split(","))
        for name in bounds:
            assert re.fullmatch(r"(from|until)-(update|created)-date", name), name

        def fits(updated, created):
            return (
                bounds.get("from-update-date", "") <= updated
                and updated <= bounds.get("until-update-date", "9999")
                and bounds.get("from-created-date", "") <= created
                and created <= bounds.get("until-created-date", "9999")
            )

        return [item for updated, created, item in self.works if fits(updated, created)]

    def answer(self, path, headers):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query))
        self.requests.append(query)
        self.agents.append(headers["User-Agent"])
        fault = self.faults.get(len(self.requests))
        if isinstance(fault, tuple):
            return fault
        rows, cursor = int(query["rows"]), query.get("cursor")
        if fault == EMPTY:
            found, _start = self._cursors[cursor]
            message = {"total-results": len(found), "items": [], "next-cursor": cursor}
            return self._ok(message)
        if cursor in (None, "*"):
            found, start = self._select(query["filter"]), 0
        elif cursor in self._cursors:
            found, start = self._cursors[cursor]  # can be asked for again
        else:
            return 400, {}, b'{"status": "failed"}'
        message = {"total-results": len(found), "items": found[start : start + rows]}
        if cursor:
            message["next-cursor"] = f"cursor-{len(self.requests)}"
            self._cursors[message["next-cursor"]] = (found, start + rows)
        if fault:
            fault(message)
        return self._ok(message)

    @staticmethod
    def _ok(message):
        body = json.dumps({"status": "ok", "message": message}).encode()
        return 200, {"Content-Type": "application/json"}, body
