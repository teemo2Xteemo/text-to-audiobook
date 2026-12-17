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
    units, layout = plan_text_units(text, max_chars=100)
    assert units == ["One.", "Two words.", "Three."]
    assert layout == [(0,), "", "", "", "***", (1,), "- - -", (2,)]


def test_render_text_layout_round_trips() -> None:
    units, layout = plan_text_units("A.\n\n\n====\nB.", max_chars=100)
    assert render_text_layout(layout, units) == "A.\n\n\n====\nB.\n"


def test_plan_text_units_splits_a_line_longer_than_max_chars() -> None:
    line = "First sentence here. Second one here! Third, with a clause, is long."
    units, layout = plan_text_units(f"Short.\n{line}", max_chars=25)
    assert units[0] == "Short."
    assert all(len(unit) <= 25 for unit in units)
    assert layout[0] == (0,)
    assert layout[1] == tuple(range(1, len(units)))
    assert render_text_layout(layout, units) == f"Short.\n{line}\n"
    for batch in pack_batches(units, 25):
        assert len("\n".join(units[index] for index in batch)) <= 25
