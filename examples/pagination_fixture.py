"""Serve synthetic cursor and offset pages on loopback."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer

PAGES = {
    "/items": {"items": [{"id": 1}, {"id": 2}], "next_cursor": "page-2"},
    "/items?cursor=page-2": {"items": [{"id": 3}], "next_cursor": None},
    "/offset-items?skip=0&take=2": {"items": [{"id": 1}, {"id": 2}], "totalResults": 5},
    "/offset-items?skip=2&take=2": {"items": [{"id": 3}, {"id": 4}], "totalResults": 5},
    "/offset-items?skip=4&take=2": {"items": [{"id": 5}], "totalResults": 5},
}


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        page = PAGES.get(self.path)
        if page is None:
            self.send_error(404)
            return
        body = json.dumps(page).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", 8765), FixtureHandler) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
