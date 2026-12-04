from rtkserver.core.framing import IngressClassifier, crc24q


def _frame(payload=b'\x01\x02'):
    head = bytes([0xD3, 0, len(payload)])
    return head + payload + crc24q(head + payload).to_bytes(3, 'big')


def test_mixed_rtcm_nmea_vendor_and_false_d3():
    frame = _frame()
    gga = b'$GPGGA,1,2,3*00\r\n'
    stream = b'VENDOR' + gga + b'\xD3\x03\xff' + frame + b'TAIL'
    classifier = IngressClassifier('rtcm3')
    out = []
    for byte in stream:
        out.extend(classifier.push(bytes([byte]), 1.0))
    assert [s.data for s in out if s.kind == 'frame'] == [frame]
    assert any(s.kind == 'vendor' for s in out)


def test_parser_skips_incomplete_false_d3():
    from rtkserver.sources.rtcm_parser import extract_rtcm_frames
    frame = _frame(b'\x11\x22')
    frames, tail = extract_rtcm_frames(b'\xD3\x03\xFF' + frame)
    assert frames == [frame]
    assert tail == b''


def test_raw_passthrough_does_not_require_rtcm():
    classifier = IngressClassifier('raw')
    out = classifier.push(b'not-rtcm', 1.0)
    assert len(out) == 1
    assert out[0].kind == 'stream'
    assert out[0].payload_format == 'raw'


def test_nmea_checksum_is_required_for_nmea_kind():
    body = b'GPGGA,1,2,3'
    checksum = 0
    for b in body:
        checksum ^= b
    line = b'$' + body + f'*{checksum:02X}\r\n'.encode()
    classifier = IngressClassifier('rtcm3')
    out = classifier.push(line, 1.0)
    assert len(out) == 1
    assert out[0].kind == 'nmea'
    assert out[0].subtype == 'GGA'


def test_nested_run_status_redaction():
    from rtkserver.web.ws import _redact_for_public

    message = {'run_status': {'local_caster': {'password': '2RTK'}}}
    redacted = _redact_for_public(message)
    assert redacted['run_status']['local_caster']['password'] == '***'
