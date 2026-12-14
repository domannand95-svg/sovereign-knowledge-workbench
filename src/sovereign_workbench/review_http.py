"""Bound input on the two single-threaded HTTP/1.0 review servers."""
import io
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from .http_limits import body_length


class ReviewServer(HTTPServer):
    clock = staticmethod(time.monotonic)
    request_timeout = 10.0

    def get_request(self):
        sock, address = super().get_request()
        try:
            # The server finishes this connection before accepting another.
            self.input_deadline = self.clock() + self.request_timeout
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
        self.deadline = server.input_deadline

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
