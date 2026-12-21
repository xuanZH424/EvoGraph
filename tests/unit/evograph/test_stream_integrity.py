import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, strategies as st

from evograph.evidence.jsonl import JsonlCorruptionError, JsonlEventReader

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "tail",
    [
        b"{",
        b'{"type":',
        b'{"type":"unfinished',
        b'{"value":tru',
        b'{"value":-12.3e+',
        b'{"value":[true,',
        b'{"value":"\\u12',
        b'{"value":"\\',
        b'{"value":"\xe4\xb8',
    ],
)
def test_interrupted_final_record_preserves_complete_prefix(tmp_path, tail):
    events = [{"type": "system"}, {"type": "assistant", "text": "完整"}]
    prefix = b"\n".join(json.dumps(event).encode() for event in events) + b"\n"
    source = tmp_path / "events"
    source.write_bytes(prefix + tail)
    reader = JsonlEventReader(source)

    assert list(reader) == events
    assert reader.integrity.status == "truncated_tail"
    assert reader.integrity.events_read == len(events)
    assert reader.integrity.discarded_line == 3
    assert reader.integrity.discarded_bytes == len(tail)
    assert source.read_bytes() == prefix + tail


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n", b" \t"])
def test_complete_final_event_does_not_need_a_newline(tmp_path, ending):
    source = tmp_path / "stream"
    source.write_bytes(b'\n {"done":true}' + ending)
    reader = JsonlEventReader(source)
    assert list(reader) == [{"done": True}]
    assert reader.integrity.status == "complete"
    assert reader.integrity.events_read == 1
    assert reader.integrity.discarded_bytes == 0


@pytest.mark.parametrize(
    "bad",
    [
        b'{"bad":}',
        b'{"bad":truX',
        b'{"bad":01',
        b'{"bad":1e+ ',
        b'{"bad":"\\q',
        b'{"bad":"\\u12X',
        b'{"bad":"\xff',
        b'{"bad":\xe4\xb8',
        b"{}\xe4\xb8",
        b"[]",
        b"null",
        b'{"unfinished":\n',
        b'{"unfinished":"\xe4\xb8\n',
    ],
)
def test_invalid_last_record_cannot_be_excused_as_truncation(tmp_path, bad):
    source = tmp_path / "stream"
    source.write_bytes(b'{"valid":1}\n' + bad)
    with pytest.raises(JsonlCorruptionError) as error:
        list(JsonlEventReader(source))
    assert error.value.line_number == 2
    assert error.value.byte_offset >= len(b'{"valid":1}\n')


def test_middle_corruption_stops_consumption_before_later_evidence(tmp_path):
    source = tmp_path / "stream"
    source.write_bytes(b'{"first":1}\n{"unfinished":\n{"last":2}\n')
    events = iter(JsonlEventReader(source))
    assert next(events) == {"first": 1}
    with pytest.raises(JsonlCorruptionError):
        next(events)


def test_complete_stream_policy_rejects_an_interrupted_tail(tmp_path):
    source = tmp_path / "stream"
    source.write_bytes(b'{}\n{"unfinished":')
    with pytest.raises(JsonlCorruptionError):
        list(JsonlEventReader(source, allow_truncated_tail=False))


@given(st.text(max_size=20))
def test_every_cut_inside_a_json_record_preserves_the_complete_prefix(value):
    encoded = json.dumps({"text": value}, ensure_ascii=True).encode()
    with TemporaryDirectory() as directory:
        source = Path(directory) / "stream"
        for cut in range(1, len(encoded)):
            source.write_bytes(b'{"first":1}\n' + encoded[:cut])
            reader = JsonlEventReader(source)
            assert list(reader) == [{"first": 1}]
            assert reader.integrity.status == "truncated_tail"
