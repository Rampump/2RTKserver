from rtkserver.ntrip_wire.chunked import ChunkedDecoder, ChunkedEncoder
from rtkserver.ntrip_wire.response import (
    NtripResponse, classify_pull_response, classify_upload_response,
    read_response_header,
)


class _Sock:
    def __init__(self, payload):
        self.payload = payload

    def settimeout(self, _value):
        pass

    def recv(self, _size):
        result, self.payload = self.payload, b''
        return result


def test_chunked_split_and_trailer():
    wire = b'5;foo=bar\r\nhello\r\n0\r\nX-Test: 1\r\n\r\n'
    decoder = ChunkedDecoder()
    out = b''.join(decoder.feed(bytes([b])) for b in wire)
    assert out == b'hello'
    assert decoder.finished is True
    assert decoder.error is None


def test_chunked_lf_split():
    decoder = ChunkedDecoder()
    assert decoder.feed(b'5\nhello\n0\n\n') == b'hello'
    assert decoder.finished


def test_chunked_rejects_negative_size():
    decoder = ChunkedDecoder()
    assert decoder.feed(b'-1\r\nx\r\n0\r\n\r\n') == b''
    assert decoder.error == 'bad hex'


def test_chunked_encoder_round_trip():
    enc = ChunkedEncoder()
    wire = enc.encode(b'abc') + enc.finish()
    dec = ChunkedDecoder()
    assert dec.feed(wire) == b'abc'
    assert dec.finished


def test_header_leftover_and_direction_classification():
    sock = _Sock(b'ICY 200 OK\r\n\r\n\xd3\x00\x00abc')
    resp = read_response_header(sock, 'pull', 1)
    assert resp.leftover == b'\xd3\x00\x00abc'
    assert classify_pull_response(resp) == 'ok_icy'


def test_upload_accepts_http_200_without_content_type():
    sock = _Sock(b'HTTP/1.0 200 OK\r\n\r\n')
    resp = read_response_header(sock, 'upload', 1)
    assert classify_upload_response(resp) == 'ok'


def test_request_rejects_mountpoint_whitespace():
    from rtkserver.ntrip_wire.request import build_get

    try:
        build_get('bad mount', 'caster.example', 2101, 'ntrip2', '', '')
    except ValueError:
        pass
    else:
        raise AssertionError('mountpoint whitespace must be rejected')


def test_pull_ssr_accepts_non_html_2xx():
    resp = NtripResponse('HTTP/1.1 200 OK', 'http/1.1', '2xx', '200',
                         {'content-type': 'application/octet-stream'}, b'', 'pull')
    assert classify_pull_response(resp, 'ssr') == 'ok_http'
    assert classify_pull_response(resp, 'auto') == 'protocol'
