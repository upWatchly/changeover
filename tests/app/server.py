"""A web service that can be told to misbehave."""
import http.server
import os
import signal
import socketserver
import sys
import threading
import time

VERSION, BEHAVIOUR = os.environ["APP_VERSION"], os.environ["BEHAVIOUR"]
if BEHAVIOUR == "broken":
    sys.exit("broken on purpose")
if BEHAVIOUR == "dying":
    threading.Timer(5, os._exit, (1,)).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(0.05)
        body = VERSION.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = False
    request_queue_size = 64


server = Server(("", 8000), Handler)
signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
server.server_close()
