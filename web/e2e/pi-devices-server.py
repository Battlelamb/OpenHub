"""Serve only this worktree's built dashboard for offline browser tests."""

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DIST = Path(__file__).resolve().parents[1] / "dist"


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIST), **kwargs)

    def do_GET(self):
        path = urlsplit(self.path).path
        if not path.startswith("/dashboard/"):
            self.send_error(404)
            return
        self.path = (
            path[len("/dashboard") :]
            if path.startswith("/dashboard/assets/")
            else "/index.html"
        )
        super().do_GET()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 17973), Handler).serve_forever()
