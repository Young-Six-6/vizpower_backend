"""WebDAV upload/download round-trip used by chat pictures."""
from __future__ import annotations

import http.client
import os
import sys
import tempfile
import threading

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from backend.web import WebState, serve_web


def main():
    with tempfile.TemporaryDirectory() as temp:
        state = WebState({}, lambda: None)
        state.absolutize = lambda path: os.path.join(temp, path)
        server = serve_web(state, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        path = "/uploads/55/ChatPicture/test-picture.jpg"
        body = b"\xff\xd8chat-picture\xff\xd9"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("PUT", path, body, {"Content-Length": str(len(body))})
        put = conn.getresponse()
        assert put.status == 201, put.status
        put.read()
        conn.request("HEAD", path)
        head = conn.getresponse()
        assert head.status == 200 and int(head.getheader("Content-Length")) == len(body)
        assert head.getheader("Content-Type") == "image/jpeg"
        head.read()
        conn.request("GET", path)
        get = conn.getresponse()
        assert get.status == 200 and get.read() == body
        conn.request("HEAD", "/uploads/55/ChatFilter/missing.txt")
        missing = conn.getresponse()
        assert missing.status == 404
        missing.read()
        conn.close()
        server.shutdown()
        server.server_close()
    print("ALL 4 WEB UPLOAD CHECKS PASSED")


if __name__ == "__main__":
    main()
