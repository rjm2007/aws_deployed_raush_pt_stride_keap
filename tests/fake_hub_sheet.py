"""A local Google Sheets server for the Hub feed: the real gspread client talks to it over HTTP.

It keeps typed cells in a grid, applies a batchUpdate all-or-nothing, and refuses what Google refuses
(a range outside the grid, an unknown request, a second tab with the same name).

Run as a script it starts the real sheet-worker against it and a disposable LOCAL Postgres, waits for
the feed, and prints both tabs (docs/HUB_FEED.md, "Check it locally").
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

SHEET_ID = "hub-sheet"


class Refused(Exception):
    pass


class FakeHub:
    def __init__(self):
        self.tabs: dict[str, dict] = {}  # title -> {id, rows, cols, cells: {(row, col): cell}}
        self.requests: list[tuple[str, str]] = []  # every call: (method, path)
        self.bodies: list[str] = []                # every body sent to us
        self.fail: dict[str, int] = {}             # part of a path or body -> HTTP status
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hub._handle(self, "GET", "")

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                hub._handle(self, "POST", self.rfile.read(length).decode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # --- what a test sets up and reads ---

    def add_tab(self, title: str, rows: list[list] = (), *, size=(1000, 26)) -> dict:
        tab = self.tabs[title] = {"id": len(self.tabs) + 1, "rows": size[0], "cols": size[1],
                                  "cells": {}}
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                kind = "stringValue" if isinstance(value, str) else "numberValue"
                tab["cells"][r, c] = {"userEnteredValue": {kind: value}}
        return tab

    def rows(self, title: str) -> list[list]:
        """Unformatted values, trailing blanks trimmed, as values.get returns them."""
        return self._values(title, 0, 10**6, 0, 10**6)

    def shown(self, title: str) -> list[list[str]]:
        """What a person sees: dates and times through their number format."""
        out = []
        for r, row in enumerate(self.rows(title)):
            line = []
            for c, value in enumerate(row):
                fmt = (self.tabs[title]["cells"].get((r, c), {}).get("userEnteredFormat") or {}
                       ).get("numberFormat", {}).get("type")
                if fmt in {"DATE", "DATE_TIME"}:
                    when = datetime(1899, 12, 30, tzinfo=UTC) + timedelta(days=value)
                    value = f"{when:%Y-%m-%d}" if fmt == "DATE" else f"{when:%Y-%m-%d %I:%M %p}"
                line.append(str(value))
            out.append(line)
        return out

    def install(self, monkeypatch, tmp_path: Path) -> str:
        """Point gspread here; returns a throwaway service-account key file."""
        import gspread.http_client as client

        for name in [n for n in vars(client) if n.startswith("SPREADSHEET") and n.endswith("_URL")]:
            monkeypatch.setattr(client, name, getattr(client, name).replace(
                "https://sheets.googleapis.com", self.url))
        return self.key_file(tmp_path)

    def key_file(self, folder: Path) -> str:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        path = folder / "fake-sa.json"
        path.write_text(json.dumps({
            "type": "service_account", "client_email": "fake@example.test", "private_key": key,
            "private_key_id": "1", "project_id": "fake", "token_uri": f"{self.url}/token"}))
        return str(path)

    # --- the API ---

    def _handle(self, handler, method: str, body: str) -> None:
        path = unquote(handler.path)
        self.requests.append((method, path))
        if "/token" not in path:
            self.bodies.append(body)
        status = next((code for part, code in self.fail.items() if part in path or part in body), 200)
        reply: dict = {"error": {"code": status, "message": "injected", "status": "FAILED"}}
        if status == 200:
            try:
                reply = self._reply(handler.path, body)
            except Refused as exc:
                status = 400
                reply = {"error": {"code": 400, "message": str(exc), "status": "INVALID_ARGUMENT"}}
        data = json.dumps(reply).encode()
        handler.send_response(status)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _reply(self, raw_path: str, body: str) -> dict:
        parts = urlsplit(raw_path)
        if parts.path == "/token":
            return {"access_token": "fake", "expires_in": 3600, "token_type": "Bearer"}
        base = f"/v4/spreadsheets/{SHEET_ID}"
        if parts.path == base:
            return {"sheets": [{"properties": {
                "sheetId": tab["id"], "title": title, "gridProperties": {
                    "rowCount": tab["rows"], "columnCount": tab["cols"]}}}
                for title, tab in self.tabs.items()]}
        if parts.path == base + "/values:batchGet":
            query = parse_qs(parts.query)
            assert query["valueRenderOption"] == ["UNFORMATTED_VALUE"]
            return {"valueRanges": [{"range": r, "values": self._range(r)} for r in query["ranges"]]}
        if parts.path == base + ":batchUpdate":
            before = copy.deepcopy(self.tabs)
            try:
                for request in json.loads(body)["requests"]:
                    self._apply(request)
            except Exception:
                self.tabs = before  # all-or-nothing, as Google
                raise
            return {"replies": []}
        raise Refused(f"unknown path {parts.path}")

    def _range(self, text: str) -> list[list]:
        title, first, last_col, last_row = re.fullmatch(r"'(.+)'!A(\d+):([A-Z]+)(\d+)", text).groups()
        cols = 0
        for letter in last_col:
            cols = cols * 26 + ord(letter) - 64
        tab = self.tabs[title]
        if cols > tab["cols"] or int(last_row) > tab["rows"]:
            raise Refused(f"Range ({text}) exceeds grid limits")
        return self._values(title, int(first) - 1, int(last_row), 0, cols)

    def _values(self, title, row0, row1, col0, col1) -> list[list]:
        out: list[list] = []
        for (r, c), cell in sorted(self.tabs[title]["cells"].items()):
            value = next(iter((cell.get("userEnteredValue") or {}).values()), None)
            if value in (None, "") or not (row0 <= r < row1 and col0 <= c < col1):
                continue
            out += [[] for _ in range(r - row0 + 1 - len(out))]
            out[r - row0] += [""] * (c - col0 + 1 - len(out[r - row0]))
            out[r - row0][c - col0] = value
        return out

    def _apply(self, request: dict) -> None:
        (kind, args), = request.items()
        if kind == "addSheet":
            new = args["properties"]
            titles = {title.casefold() for title in self.tabs}  # Google: the same in any case
            if new["title"].casefold() in titles or new["sheetId"] in {t["id"] for t in self.tabs.values()}:
                raise Refused("a sheet with that name or id already exists")
            grid = new["gridProperties"]
            self.tabs[new["title"]] = {"id": new["sheetId"], "rows": grid["rowCount"],
                                       "cols": grid["columnCount"], "cells": {}}
            return
        sheet_id = args["range"]["sheetId"] if kind == "updateCells" else args["sheetId"]
        tab = next((t for t in self.tabs.values() if t["id"] == sheet_id), None)
        if tab is None:
            raise Refused(f"no grid with id {sheet_id}")
        if kind == "appendDimension":
            tab["rows" if args["dimension"] == "ROWS" else "cols"] += args["length"]
        elif kind == "updateCells":
            r0, r1 = args["range"]["startRowIndex"], args["range"]["endRowIndex"]
            c0, c1 = args["range"]["startColumnIndex"], args["range"]["endColumnIndex"]
            if r1 > tab["rows"] or c1 > tab["cols"] or r0 >= r1 or c0 >= c1:
                raise Refused("range outside the grid")
            rows = args["rows"]
            if len(rows) > r1 - r0 or any(len(r.get("values", [])) > c1 - c0 for r in rows):
                raise Refused("more cells than the range")
            for r in range(r0, r1):
                values = rows[r - r0].get("values", []) if r - r0 < len(rows) else []
                for c in range(c0, c1):
                    cell = values[c - c0] if c - c0 < len(values) else {}
                    tab["cells"].pop((r, c), None)
                    if cell:
                        tab["cells"][r, c] = cell
        else:
            raise Refused(f"unknown request {kind}")


def main() -> None:
    import tempfile

    if urlsplit(os.environ.get("SUPABASE_DB_URL", "")).hostname not in {"127.0.0.1", "localhost"}:
        raise SystemExit("SUPABASE_DB_URL must be a disposable local Postgres")
    from _pytest.monkeypatch import MonkeyPatch

    hub = FakeHub()
    folder = Path(tempfile.mkdtemp())
    os.environ.update(
        PROVIDER_MODE="mock", APP_ENV="development", SHEET_SYNC_ENABLED="false",
        HUB_FEED_ENABLED="true", HUB_SHEET_ID=SHEET_ID, LOG_DIR=str(folder),
        DASHBOARD_PUBLIC_URL="https://demo.aibolt.ai",
        GOOGLE_SHEET_CREDENTIALS_FILE=hub.install(MonkeyPatch(), folder))
    from rpt_agent import sheet_sync_worker

    threading.Thread(target=sheet_sync_worker.main, daemon=True).start()
    deadline = time.monotonic() + float(sys.argv[1] if len(sys.argv) > 1 else 15)
    while len(hub.tabs) < 2 and time.monotonic() < deadline:
        time.sleep(0.2)
    for title in hub.tabs:
        print(f"\n== {title}")
        for row in hub.shown(title):
            print(" | ".join(row))


if __name__ == "__main__":
    main()
