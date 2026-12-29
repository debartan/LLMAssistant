from datetime import datetime

from pocket_brain.services.notes_store import Note, NotesStore


def test_note_round_trips_through_markdown():
    when = datetime(2026, 12, 28, 9, 30)
    note = Note.new(when, 125, "Weekly sync: Q4", "We agreed on the plan.\n\nSecond paragraph.",
                    ["Alice: send the deck", "Bob: book a room"], "line one\nline two")
    text = note.to_markdown()
    back = Note.from_markdown(text)
    assert back.id == note.id and back.title == "Weekly sync: Q4"
    assert back.date == when and back.duration_seconds == 125
    assert back.summary == note.summary
    assert back.action_items == note.action_items
    assert back.transcript == "line one\nline two"
    assert note.brief()["title"] == "Weekly sync: Q4"


def test_store_saves_lists_newest_first_and_gets(tmp_path):
    store = NotesStore(tmp_path / "notes")
    a = Note.new(datetime(2026, 1, 1, 8, 0), 10, "Older", "s", [], "t")
    b = Note.new(datetime(2026, 1, 2, 8, 0), 10, "Newer", "s", [], "t")
    store.save(a)
    store.save(b)
    assert [n.title for n in store.list()] == ["Newer", "Older"]
    assert store.get(a.id).title == "Older"
    assert store.get("nope") is None
    assert store.get("../escape") is None


def test_partial_is_separate_from_notes_and_can_be_deleted(tmp_path):
    store = NotesStore(tmp_path)
    assert store.partial() is None
    started = datetime(2026, 3, 4, 10, 0)
    store.save_partial("20260304-100000-recording", started, ["first line", "second line"])
    partial = store.partial()
    assert partial is not None
    assert partial.id == "20260304-100000-recording"
    assert partial.started == started
    assert partial.lines == ["first line", "second line"]
    assert partial.transcript == "first line\nsecond line"
    assert store.list() == []                       # partials are not notes
    store.save_partial(partial.id, started, ["first line", "second line", "third"])
    assert store.partial().lines[-1] == "third"
    store.delete_partial(partial.id)
    assert store.partial() is None
    store.delete_partial(partial.id)                # idempotent
