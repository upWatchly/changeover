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


def job(seconds):
    """Work that goes on after the response, in the same process."""
    with open("/w/journal", "a") as journal:
        print(VERSION, "started", file=journal, flush=True)
        time.sleep(seconds)
        print(VERSION, "finished", file=journal, flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        # /slow/40 answers after 40 s, /job/30 answers at once and works for 30 s.
        kind, _, seconds = self.path.strip("/").partition("/")
        time.sleep(float(seconds) if kind == "slow" else 0.05)
        if kind == "job":
            threading.Thread(target=job, args=(float(seconds),)).start()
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
if BEHAVIOUR == "hasty":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
else:
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
server.server_close()  # Waits for the requests. Python itself then waits for the jobs.
