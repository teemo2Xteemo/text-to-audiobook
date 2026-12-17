from app.application.pipeline.subtitle_batch import (
    estimate_duration_ms,
    pack_batches,
    plan_text_units,
    render_text_layout,
    split_batch,
)


def test_split_batch_matches_count() -> None:
    assert split_batch(" A\n\nB \n", 2) == ["A", "B"]


def test_count_mismatch_returns_none() -> None:
    assert split_batch("A B", 2) is None


def test_pack_batches_respects_max_chars() -> None:
    assert pack_batches(["aaaa", "bbbb", "cccc"], max_chars=9) == [[0, 1], [2]]


def test_oversize_unit_is_its_own_batch() -> None:
    assert pack_batches(["abcdefghij", "bb"], max_chars=5) == [[0], [1]]


def test_duration_clamped() -> None:
    assert estimate_duration_ms("Hi") == 1000
    assert estimate_duration_ms("x " * 200) == 7000


def test_plan_text_units_keeps_dividers_and_blank_runs() -> None:
    text = "\ufeffOne.\r\n\n\n\n***\nTwo  words.\n- - -\nThree.\n"
    units, layout = plan_text_units(text)
    assert units == ["One.", "Two words.", "Three."]
    assert layout == [(0,), "", "", "", "***", (1,), "- - -", (2,)]


def test_render_text_layout_round_trips() -> None:
    units, layout = plan_text_units("A.\n\n\n====\nB.")
    assert render_text_layout(layout, units) == "A.\n\n\n====\nB.\n"
