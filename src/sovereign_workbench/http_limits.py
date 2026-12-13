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
