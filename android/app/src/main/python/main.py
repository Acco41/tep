"""Runs server.py inside the app; the WebView then opens it like the desktop browser does."""
import os
import threading
from http.server import ThreadingHTTPServer

_httpd = None


def start(home, port):
    global _httpd
    if _httpd:  # activity recreated while the process lived on
        return
    os.environ["TEP_HOME"] = home
    import server  # loads (and on first run downloads) the TEP data: slow
    _httpd = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    threading.Thread(target=_httpd.serve_forever, daemon=True).start()
