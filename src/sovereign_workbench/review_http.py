"""Bound input and connections on the two HTTP/1.0 review servers.

Connections are read and answered in a small fixed number of threads, so one slow
client cannot hold up another. Everything that touches review state still happens
one request at a time, under ``state_lock``; no client is waited for while it is held.
"""
import io
import time
from http.server import BaseHTTPRequestHandler
from threading import Lock
from weakref import WeakKeyDictionary

from .http_limits import BoundedHTTPServer, body_length


class ReviewServer(BoundedHTTPServer):
    clock = staticmethod(time.monotonic)

    def __init__(self, *args, **kwargs):
        self.state_lock = Lock()
        self.input_deadlines = WeakKeyDictionary()  # one per accepted connection
        super().__init__(*args, **kwargs)

    def get_request(self):
        sock, address = super().get_request()
        try:
            self.input_deadlines[sock] = self.clock() + self.request_timeout
            sock.settimeout(self.request_timeout)
            return sock, address
        except Exception:
            sock.close()
            raise


class _DeadlineReader(io.RawIOBase):
    """Apply the remaining budget below buffering, including partial reads."""

    def __init__(self, sock, server):
        self.sock = sock
        self.server = server
        self.deadline = server.input_deadlines[sock]

    def readable(self):
        return True

    def remaining(self):
        seconds = self.deadline - self.server.clock()
        if seconds <= 0:
            raise TimeoutError("Review input deadline exceeded")
        return seconds

    def readinto(self, buffer):
        self.sock.settimeout(self.remaining())
        try:
            return self.sock.recv_into(buffer)
        finally:
            # A response write should not inherit the last read's residual time.
            self.sock.settimeout(self.server.request_timeout)


class ReviewHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, self.server))
        self.wfile = io.BytesIO()  # sent whole in finish(), after any lock is released

    def finish(self):
        try:
            self.connection.sendall(self.wfile.getvalue())
        except OSError:
            pass  # the client went away or stopped reading
        super().finish()

    def parse_request(self):
        if not super().parse_request():
            return False
        # The final read may have completed at expiry, including buffered data.
        self.rfile.raw.remaining()
        return True

    def read_body(self):
        size = body_length(self.headers)
        if not size:
            raise ValueError("The review request size is invalid")
        data = self.rfile.read(size)
        self.rfile.raw.remaining()
        if len(data) != size:
            raise ValueError("Incomplete request body")
        return data
