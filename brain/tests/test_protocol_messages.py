import json

import pytest

from pocket_brain.protocol import limits as L
from pocket_brain.protocol import messages as M
from pocket_brain.protocol.catalogue import ALL_TYPES


def test_every_catalogue_type_has_a_class():
    assert set(ALL_TYPES) == set(M.message_types())


def test_screen_show_round_trip():
    msg = M.ScreenShow(sid=4, type="list", title="Notes", sel=1,
                       items=[M.ListItemData("new", "+ New recording"),
                              M.ListItemData("n1", "Standup", "12-28")])
    data = msg.encode()
    assert len(data) <= L.TARGET_JSON_BYTES
    back = M.decode(data)
    assert isinstance(back, M.ScreenShow)
    assert back.sid == 4 and back.type == "list" and back.sel == 1
    assert back.items[1].value == "12-28"
    assert json.loads(data)["t"] == "screen.show"
    assert "body" not in json.loads(data)       # unused fields are not encoded


def test_strings_are_clipped_with_an_ellipsis():
    msg = M.TextAppend(sid=1, text="x" * 500)
    payload = json.loads(msg.encode())
    assert len(payload["text"]) == L.MAX_TEXT_APPEND
    assert payload["text"].endswith(L.ELLIPSIS)
    show = M.ScreenShow(sid=1, type="list", title="t" * 60,
                        items=[M.ListItemData("a", "l" * 80, "v" * 30)])
    payload = json.loads(show.encode())
    assert len(payload["title"]) == L.MAX_TITLE
    assert len(payload["items"][0]["label"]) == L.MAX_LABEL
    assert len(payload["items"][0]["value"]) == L.MAX_VALUE


def test_too_big_is_rejected_on_encode_and_decode():
    big = M.TextBody(sid=1, body="y" * 3000)
    with pytest.raises(M.ProtocolError) as exc:
        big.encode()
    assert exc.value.code == "too_big"
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(b'{"t":"text.body","sid":1,"body":"' + b"z" * 3000 + b'"}')
    assert exc.value.code == "too_big"


def test_bad_json_and_bad_fields():
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(b"{not json")
    assert exc.value.code == "bad_json"
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(b"[1,2]")
    assert exc.value.code == "bad_field"
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(b'{"t":"ev.key","sid":1,"key":"sideways"}')
    assert exc.value.code == "bad_field"
    with pytest.raises(M.ProtocolError):
        M.decode(b'{"t":"screen.show","sid":0,"type":"text"}')      # sid out of range
    with pytest.raises(M.ProtocolError):
        M.decode(b'{"t":"screen.show","sid":3,"type":"list"}')      # list without items
    with pytest.raises(M.ProtocolError):
        M.decode(b'{"t":"ev.ptt","sid":3,"state":"start","stream":200}')  # device range is 1..127
    with pytest.raises(M.ProtocolError):
        M.decode(b'{"t":"hello","proto":1,"dev":"x"}')              # fw missing


def test_unknown_type_and_unknown_fields_are_tolerated():
    msg = M.decode(b'{"t":"future.thing","x":1}')
    assert isinstance(msg, M.Unknown) and msg.kind == "future.thing" and msg.payload == {"x": 1}
    msg = M.decode(b'{"t":"ev.key","sid":7,"key":"back","mystery":true}')
    assert isinstance(msg, M.EvKey) and msg.key == "back" and msg.extra == {"mystery": True}
    assert "mystery" not in json.loads(msg.encode())


def test_hello_and_welcome_defaults():
    hello = M.decode(b'{"t":"hello","proto":1,"dev":"esp-1","fw":"0.1"}')
    assert isinstance(hello, M.Hello)
    assert hello.cap("text_cap", L.DEFAULT_TEXT_CAP) == L.DEFAULT_TEXT_CAP
    welcome = M.Welcome(proto=1, brain="pocket-brain 0.1.0", session="s-1")
    payload = json.loads(welcome.encode())
    assert payload["keepalive_s"] == L.DEFAULT_KEEPALIVE_S and payload["resumed"] is False
    with pytest.raises(M.ProtocolError):
        M.Welcome(proto=1, brain="b", session="s", keepalive_s=0).encode()


def test_ping_pong_timestamp_uses_ts_not_t():
    ping = M.Ping(t_ms=42)
    assert json.loads(ping.encode()) == {"t": "ping", "ts": 42}
    pong = M.decode(b'{"t":"pong","ts":42}')
    assert isinstance(pong, M.Pong) and pong.t_ms == 42


def test_ev_local_encodes_null_screen():
    assert json.loads(M.EvLocal(screen=None).encode()) == {"t": "ev.local", "screen": None}


def test_rec_line_replace_flag_only_when_set():
    assert "replace" not in json.loads(M.RecLine(sid=9, text="a").encode())
    assert json.loads(M.RecLine(sid=9, text="a", replace=True).encode())["replace"] is True


def test_list_items_limit_per_message():
    items = [{"id": str(i), "label": f"item {i}"} for i in range(L.MAX_LIST_ITEMS_PER_MESSAGE + 1)]
    wire = json.dumps({"t": "list.items", "sid": 1, "items": items}).encode()
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(wire)
    assert exc.value.code == "bad_field"


def test_error_codes():
    err = M.decode(b'{"t":"error","code":"app","msg":"boom","show":true}')
    assert isinstance(err, M.Error) and err.show
    with pytest.raises(M.ProtocolError):
        M.decode(b'{"t":"error","code":"what"}')
