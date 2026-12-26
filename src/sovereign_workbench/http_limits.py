"""Shared limits for the local HTTP servers."""
from http.server import ThreadingHTTPServer
from threading import BoundedSemaphore


def body_length(headers):
    lengths = headers.get_all("Content-Length", [])
    if headers.get_all("Transfer-Encoding") or len(lengths) > 1:
        raise ValueError("Ambiguous request length")
    value = lengths[0] if lengths else "0"
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise ValueError("Invalid request length")
    length = int(value)
    if length > 65536:
        raise ValueError("Request body too large")
    return length


class BoundedHTTPServer(ThreadingHTTPServer):
    """Bound accepted sockets before ThreadingMixIn can allocate workers."""

    connection_limit = 16
    request_timeout = 10.0

    def __init__(self, *args, **kwargs):
        self._slots = BoundedSemaphore(self.connection_limit)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\n"
                                b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            request.settimeout(self.request_timeout)
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
