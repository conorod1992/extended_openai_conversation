"""Static browser fixture server with portable JavaScript module MIME types."""

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar


class Handler(SimpleHTTPRequestHandler):
    extensions_map: ClassVar[dict[str, str]] = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "text/javascript",
        ".js": "text/javascript",
    }

    def do_GET(self) -> None:
        # Some supported browsers request this automatically for fixture pages.
        # Keep an optional browser resource out of the application error signal.
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        # Chromium can bypass Playwright routing for explicit download links.
        # Serve both synthetic attachments over the same HTTP origin as the UI.
        capture = "/api/extended_openai_conversation_responses/request_debug/entry/agent/capture"
        if self.path in (capture, capture + "/with_camera_frame"):
            camera = self.path != capture
            name = "camera" if camera else "capture"
            body = b'{"camera_frame":{}}' if camera else b'{"run":{}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header(
                "Content-Disposition", f'attachment; filename="request-debug-{name}.json"'
            )
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, _format: str, *_args: object) -> None:
        # Hundreds of module requests can fill a captured web-server pipe and
        # stall the fixture during a long browser run.
        pass


class FixtureServer(ThreadingHTTPServer):
    # Parallel cold browser contexts request many frontend modules at once.
    request_queue_size = 128


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    FixtureServer(("127.0.0.1", args.port), Handler).serve_forever()
