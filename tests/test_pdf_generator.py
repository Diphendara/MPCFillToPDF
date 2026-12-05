"""Tests for src/pdf_generator.py — PDF layout and chunk splitting."""

import threading
from pathlib import Path
from unittest.mock import patch

import pymupdf
import pytest
from PIL import Image

from src.cancellation import Cancelled
from src.pdf_generator import (
    CARDS_PER_PAGE,
    YUGIOH_LAYOUT,
    _hex_to_rgb,
    _pair_drive_ids,
    _projected_pdf_bytes,
    _trim_origin,
    generate,
    mm,
)

# ─── helpers ────────────────────────────────────────────────────────────────


def _img(path: Path, w: int = 100, h: int = 140, color=(180, 80, 40)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (w, h), color).save(str(path), format="JPEG")
    return path


def _slot_maps(n: int, front_prefix="F", back_prefix="B"):
    """Return (ordered_slots, front_slot_to_id, back_slot_to_id) for n cards."""
    slots = list(range(n))
    front = {s: f"{front_prefix}{s}" for s in slots}
    back = {s: f"{back_prefix}{s}" for s in slots}
    return slots, front, back


def _id_to_path(front: dict, back: dict, path: Path) -> dict[str, Path]:
    """Map every drive ID in front+back to the same tiny image."""
    result = {}
    for did in {*front.values(), *back.values()}:
        result[did] = path
    return result


# ─── _projected_pdf_bytes ────────────────────────────────────────────────────


def test_projected_pdf_bytes_missing_path():
    assert _projected_pdf_bytes(None) == 0


def test_projected_pdf_bytes_nonexistent_file(tmp_path):
    assert _projected_pdf_bytes(tmp_path / "ghost.jpg") == 0


def test_projected_pdf_bytes_jpeg(tmp_path):
    p = _img(tmp_path / "card.jpg")
    size = p.stat().st_size
    projected = _projected_pdf_bytes(p)
    assert projected == int(size * 1.30)


def test_projected_pdf_bytes_png(tmp_path):
    p = tmp_path / "card.png"
    Image.new("RGB", (50, 70), (100, 150, 200)).save(str(p), format="PNG")
    size = p.stat().st_size
    assert _projected_pdf_bytes(p) == int(size * 2.00)


# ─── _pair_drive_ids ─────────────────────────────────────────────────────────


def test_pair_drive_ids_collects_front_and_back():
    slots, front, back = _slot_maps(3)
    ids = _pair_drive_ids(slots, front, back)
    assert ids == {*front.values(), *back.values()}


def test_pair_drive_ids_empty_slots():
    assert _pair_drive_ids([], {}, {}) == set()


# ─── generate — basic output ─────────────────────────────────────────────────


def test_generate_creates_pdf_file(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(1)
    id_to_path = _id_to_path(front, back, img)

    results = generate(tmp_path / "out", "deck", slots, front, back, id_to_path)
    assert len(results) == 1
    assert results[0].exists()
    assert results[0].stat().st_size > 0


def test_generate_pdf_named_correctly(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(1)
    results = generate(
        tmp_path / "out", "mydeck", slots, front, back, _id_to_path(front, back, img)
    )
    assert results[0].name == "mydeck.pdf"


def test_generate_uses_numbered_fallback_name_for_an_overlong_output_path(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(1)

    results = generate(
        tmp_path / "out",
        "a" * 252,
        slots,
        front,
        back,
        _id_to_path(front, back, img),
        fallback_base_name="fusion_2_mazos",
    )

    assert results[0].name == "fusion_2_mazos_1.pdf"


def test_generate_creates_output_dir(tmp_path):
    img = _img(tmp_path / "card.jpg")
    out_dir = tmp_path / "nested" / "output"
    slots, front, back = _slot_maps(1)
    generate(out_dir, "deck", slots, front, back, _id_to_path(front, back, img))
    assert out_dir.exists()


def test_generate_no_slots_returns_empty(tmp_path):
    results = generate(tmp_path / "out", "empty", [], {}, {}, {})
    assert results == []


def test_yugioh_layout_uses_a_dedicated_smaller_three_by_three_grid(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE)
    result = generate(
        tmp_path / "out",
        "yugioh",
        slots,
        front,
        back,
        _id_to_path(front, back, img),
        layout=YUGIOH_LAYOUT,
    )
    first_x, first_y = _trim_origin(0, 0, YUGIOH_LAYOUT)
    last_x, last_y = _trim_origin(2, 2, YUGIOH_LAYOUT)
    assert result[0].exists()
    assert YUGIOH_LAYOUT.card_w == 59 * mm
    assert first_x < last_x
    assert first_y > last_y


# ─── generate — page counts ──────────────────────────────────────────────────


def test_generate_without_fronts_only_has_two_pages_per_batch(tmp_path):
    """With 1 page-batch: PDF should have 2 pages (front + back)."""
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE)
    results = generate(tmp_path / "out", "deck", slots, front, back, _id_to_path(front, back, img))
    doc = pymupdf.open(str(results[0]))
    try:
        assert doc.page_count == 2
    finally:
        doc.close()


def test_generate_a4_page_dimensions(tmp_path):
    """Generated PDF pages must be A4 (595.28 × 841.89 pt)."""
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(1)
    results = generate(tmp_path / "out", "deck", slots, front, back, _id_to_path(front, back, img))
    doc = pymupdf.open(str(results[0]))
    try:
        page = doc[0]
        rect = page.rect
        assert abs(rect.width - 595.28) < 1.0
        assert abs(rect.height - 841.89) < 1.0
    finally:
        doc.close()


def test_generate_fronts_only_produces_smaller_file(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE)
    id_map = _id_to_path(front, back, img)

    r_both = generate(tmp_path / "out_both", "deck", slots, front, back, id_map, fronts_only=False)
    r_fronts = generate(
        tmp_path / "out_fronts", "deck", slots, front, back, id_map, fronts_only=True
    )

    assert r_fronts[0].stat().st_size < r_both[0].stat().st_size


# ─── generate — progress callback ────────────────────────────────────────────


def test_generate_progress_callback_fires_for_each_pair(tmp_path):
    img = _img(tmp_path / "card.jpg")
    # Two full page batches = 2 pairs
    slots, front, back = _slot_maps(CARDS_PER_PAGE * 2)
    id_map = _id_to_path(front, back, img)

    calls = []
    generate(
        tmp_path / "out",
        "deck",
        slots,
        front,
        back,
        id_map,
        progress_callback=lambda d, t: calls.append((d, t)),
    )

    assert len(calls) == 2
    assert calls[-1] == (2, 2)


def test_generate_progress_total_matches_page_count(tmp_path):
    img = _img(tmp_path / "card.jpg")
    n_pages = 3
    slots, front, back = _slot_maps(CARDS_PER_PAGE * n_pages)
    id_map = _id_to_path(front, back, img)

    totals = set()
    generate(
        tmp_path / "out",
        "deck",
        slots,
        front,
        back,
        id_map,
        progress_callback=lambda d, t: totals.add(t),
    )

    assert totals == {n_pages}


# ─── generate — cancellation ─────────────────────────────────────────────────


def test_generate_raises_cancelled_when_event_set(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE)
    event = threading.Event()
    event.set()

    with pytest.raises(Cancelled):
        generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            _id_to_path(front, back, img),
            cancel_event=event,
        )


# ─── generate — chunk splitting ──────────────────────────────────────────────


def test_generate_splits_into_multiple_chunks(tmp_path):
    """Setting max_bytes=1 forces every page pair into its own chunk."""
    img = _img(tmp_path / "card.jpg")
    # Two page batches worth of cards
    slots, front, back = _slot_maps(CARDS_PER_PAGE * 2)
    id_map = _id_to_path(front, back, img)

    results = generate(tmp_path / "out", "deck", slots, front, back, id_map, max_bytes=1)

    assert len(results) == 2


def test_generate_split_files_named_with_index(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE * 2)
    id_map = _id_to_path(front, back, img)

    results = generate(tmp_path / "out", "deck", slots, front, back, id_map, max_bytes=1)

    names = {r.name for r in results}
    assert "deck_1.pdf" in names
    assert "deck_2.pdf" in names


def test_generate_no_split_when_under_cap(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE * 2)
    id_map = _id_to_path(front, back, img)

    results = generate(
        tmp_path / "out", "deck", slots, front, back, id_map, max_bytes=10 * 1000 * 1000 * 1000
    )  # 10 GB cap

    assert len(results) == 1


def test_generate_split_all_files_exist(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(CARDS_PER_PAGE * 3)
    id_map = _id_to_path(front, back, img)

    results = generate(tmp_path / "out", "deck", slots, front, back, id_map, max_bytes=1)

    for r in results:
        assert r.exists()
        assert r.stat().st_size > 0


def test_generate_enforces_actual_size_limit_after_projection(tmp_path):
    """A low image projection must not allow an oversized multi-pair PDF."""
    img = _img(tmp_path / "card.jpg")
    one_slots, one_front, one_back = _slot_maps(CARDS_PER_PAGE)
    one_paths = _id_to_path(one_front, one_back, img)
    one_pdf = generate(
        tmp_path / "one",
        "deck",
        one_slots,
        one_front,
        one_back,
        one_paths,
        max_bytes=10**9,
    )[0]

    slots, front, back = _slot_maps(CARDS_PER_PAGE * 2)
    paths = _id_to_path(front, back, img)
    unbounded = generate(
        tmp_path / "unbounded", "deck", slots, front, back, paths, max_bytes=10**9
    )[0]
    max_bytes = (one_pdf.stat().st_size + unbounded.stat().st_size) // 2

    with patch("src.pdf_generator._projected_pdf_bytes", return_value=0):
        outputs = generate(
            tmp_path / "limited", "deck", slots, front, back, paths, max_bytes=max_bytes
        )

    assert len(outputs) == 2
    assert all(output.stat().st_size <= max_bytes for output in outputs)


# ─── _hex_to_rgb ─────────────────────────────────────────────────────────────


class TestHexToRgb:
    def test_black(self):
        assert _hex_to_rgb("#000000") == (0.0, 0.0, 0.0)

    def test_white(self):
        r, g, b = _hex_to_rgb("#ffffff")
        assert abs(r - 1.0) < 1e-6
        assert abs(g - 1.0) < 1e-6
        assert abs(b - 1.0) < 1e-6

    def test_red(self):
        r, g, b = _hex_to_rgb("#ff0000")
        assert abs(r - 1.0) < 1e-6
        assert g == 0.0
        assert b == 0.0

    def test_shorthand(self):
        assert _hex_to_rgb("#fff") == _hex_to_rgb("#ffffff")


# ─── cut line params ─────────────────────────────────────────────────────────


class TestGenerateCutLineParams:
    def test_generate_accepts_custom_color(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_color="#ff0000",
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_accepts_full_style(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_style="full",
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_full_and_custom_color(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(9)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_color="#0000ff",
            cut_line_style="full",
        )
        assert len(results) == 1 and results[0].exists()
        assert results[0].stat().st_size > 0

    def test_generate_custom_cut_line_width(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_width=3.0,
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_cut_line_over_cards(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_over_cards=True,
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_over_fronts_only(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_over_cards=True,
            cut_line_over_fronts=True,
            cut_line_over_backs=False,
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_over_backs_only(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_over_cards=True,
            cut_line_over_fronts=False,
            cut_line_over_backs=True,
        )
        assert len(results) == 1 and results[0].exists()

    def test_generate_over_cards_neither_sub_checked(self, tmp_path):
        img = _img(tmp_path / "card.jpg")
        slots, front, back = _slot_maps(1)
        id_map = _id_to_path(front, back, img)
        results = generate(
            tmp_path / "out",
            "deck",
            slots,
            front,
            back,
            id_map,
            cut_line_over_cards=True,
            cut_line_over_fronts=False,
            cut_line_over_backs=False,
        )
        assert len(results) == 1 and results[0].exists()


# ─── watermark ──────────────────────────────────────────────────────────────


def _page_texts(pdf_path: Path) -> list[str]:
    doc = pymupdf.open(str(pdf_path))
    try:
        return [page.get_text() for page in doc]
    finally:
        doc.close()


def test_generate_watermark_draws_proxy_on_every_card(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(3)
    id_map = _id_to_path(front, back, img)

    results = generate(
        tmp_path / "out",
        "deck",
        slots,
        front,
        back,
        id_map,
        watermark_text="Proxy",
    )
    assert len(results) == 1
    texts = _page_texts(results[0])
    # 3 cards -> front page has 3 'Proxy' labels, back page another 3.
    assert sum(t.count("Proxy") for t in texts) == 6


def test_generate_no_watermark_by_default(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(2)
    id_map = _id_to_path(front, back, img)

    results = generate(tmp_path / "out", "deck", slots, front, back, id_map)
    assert len(results) == 1
    texts = _page_texts(results[0])
    assert all("Proxy" not in t for t in texts)


def test_generate_empty_watermark_text_draws_nothing(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(1)
    id_map = _id_to_path(front, back, img)

    results = generate(
        tmp_path / "out",
        "deck",
        slots,
        front,
        back,
        id_map,
        watermark_text="",
    )
    assert len(results) == 1
    texts = _page_texts(results[0])
    # Pages carry printer marks but no watermark text.
    assert all("Proxy" not in t for t in texts)


def test_generate_watermark_fronts_only(tmp_path):
    img = _img(tmp_path / "card.jpg")
    slots, front, back = _slot_maps(2)
    id_map = _id_to_path(front, back, img)

    results = generate(
        tmp_path / "out",
        "deck",
        slots,
        front,
        back,
        id_map,
        fronts_only=True,
        watermark_text="Proxy",
    )
    assert len(results) == 1
    texts = _page_texts(results[0])
    assert sum(t.count("Proxy") for t in texts) == 2
