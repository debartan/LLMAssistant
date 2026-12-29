from pocket_brain.util.text import slugify, strip_code_fence, take_sentences


def test_take_sentences_streams_in_chunks():
    sentences, rest = take_sentences("Hello there. How are")
    assert sentences == ["Hello there."]
    assert rest == "How are"
    sentences, rest = take_sentences(rest + " you today? Fine")
    assert sentences == ["How are you today?"]
    assert rest == "Fine"


def test_take_sentences_merges_short_fragments():
    sentences, rest = take_sentences("Dr. Smith is here. Ok.")
    assert sentences == ["Dr. Smith is here."]
    assert rest == "Ok."


def test_take_sentences_paragraph_break():
    sentences, rest = take_sentences("First part without period\n\nsecond")
    assert sentences == ["First part without period"]
    assert rest == "second"


def test_first_chunk_clause_split_starts_speech_early():
    text = "The tallest mountain in Europe is Mount Elbrus in Russia, which rises to"
    sentences, rest = take_sentences(text, first_chunk=True)
    assert sentences == ["The tallest mountain in Europe is Mount Elbrus in Russia,"]
    assert rest == "which rises to"
    # without the flag, nothing is ready yet
    assert take_sentences(text) == ([], text)
    # and short text never splits on a clause
    assert take_sentences("Well, maybe", first_chunk=True) == ([], "Well, maybe")


def test_strip_code_fence_and_slugify():
    assert strip_code_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_code_fence('{"a": 1}') == '{"a": 1}'
    assert slugify("Weekly Sync: Q4 planning!") == "weekly-sync-q4-planning"
    assert slugify("") == "note"
