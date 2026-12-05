"""Tests for gui/main.py — state management and logic without rendering.

Tkinter is instantiated headlessly (window withdrawn).  Tests are skipped
automatically when no display is available (e.g. headless CI).
"""

import tkinter as tk
import tkinter.ttk as ttk

import pytest

from gui.locals_tab import LocalsTabMixin
from src.parser import parse
from tests.conftest import make_rgb_image, make_xml

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tk_root():
    """One Tk root per test module — creating/destroying it per-test is slow."""
    try:
        root = tk.Tk()
        root.withdraw()
        yield root
        root.destroy()
    except tk.TclError:
        pytest.skip("No display available — Tkinter tests skipped")


@pytest.fixture
def app(tk_root):
    """Fresh App instance; GUI state is reset by the fixture."""
    from gui.main import App

    a = App(tk_root)
    yield a
    # Clean up widgets added during the test
    for w in tk_root.winfo_children():
        try:
            w.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# _build_crop_map
# ---------------------------------------------------------------------------


class TestMtgUrlDeckZones:
    def test_tokens_require_their_own_selection(self):
        from gui.main import MtgUrlDeck
        from src.deck_importer import DeckCard

        deck = MtgUrlDeck(
            url="https://moxfield.com/decks/example",
            cards=[
                DeckCard("Main", "m21", "1", 1, "main"),
                DeckCard("Side", "m21", "2", 1, "side"),
                DeckCard("Token", "tm21", "3", 1, "token"),
            ],
            include_side=True,
        )

        assert deck.active_count == 2
        deck.include_tokens = True
        assert deck.active_count == 3


class TestMtgExtras:
    def test_all_magic_decks_show_the_card_selector(self, app):
        from gui.main import MtgUrlDeck
        from src.deck_importer import DeckCard

        app.state.mtg_url_decks.extend(
            [
                MtgUrlDeck(
                    "https://moxfield.com/decks/no-tokens",
                    [DeckCard("Main", "m21", "1", 1, "main")],
                ),
                MtgUrlDeck(
                    "https://moxfield.com/decks/tokens",
                    [
                        DeckCard("Main", "m21", "1", 1, "main"),
                        DeckCard("Side", "m21", "2", 1, "side"),
                        DeckCard("Token", "tm21", "3", 1, "token"),
                    ],
                ),
            ]
        )
        app._refresh_xml_rows()

        assert app._mtg_deck_rows[0]["extras_btn"] is not None
        assert app._mtg_deck_rows[1]["extras_btn"].cget("text") == "Cartas ▼"

        app._toggle_mtg_extras(1)

        assert app._mtg_deck_rows[1]["extras_btn"].cget("text") == "Cartas ▲"


class TestBuildCropMap:
    def test_empty_returns_empty(self, app):
        assert app._build_crop_map() == {}

    def test_back_crop_true(self, app, tmp_path):
        p = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_backs.append(p)
        app.state.local_back_crop.append(True)
        m = app._build_crop_map()
        assert m.get(p) is True

    def test_back_crop_false(self, app, tmp_path):
        p = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_backs.append(p)
        app.state.local_back_crop.append(False)
        m = app._build_crop_map()
        assert m.get(p) is False

    def test_front_overrides_back_for_same_path(self, app, tmp_path):
        """When a path appears as both back and front, front's setting wins."""
        p = make_rgb_image(tmp_path / "shared.jpg")
        app.state.local_backs.append(p)
        app.state.local_back_crop.append(True)
        app.state.local_fronts.append(p)
        app.state.front_back_paths.append(p)
        app.state.local_front_crop.append(False)
        assert app._build_crop_map()[p] is False

    def test_multiple_items(self, app, tmp_path):
        for i in range(3):
            p = make_rgb_image(tmp_path / f"img{i}.jpg")
            app.state.local_fronts.append(p)
            app.state.front_back_paths.append(None)
            app.state.local_front_crop.append(bool(i % 2))
        m = app._build_crop_map()
        fronts = app.state.local_fronts
        assert m[fronts[0]] is False
        assert m[fronts[1]] is True
        assert m[fronts[2]] is False


# ---------------------------------------------------------------------------
# _resolve_extra_backs
# ---------------------------------------------------------------------------


class TestResolveExtraBacks:
    def test_no_fronts_returns_empty(self, app):
        assert app._resolve_extra_backs() == []

    def test_explicit_back(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_fronts.append(make_rgb_image(tmp_path / "front.jpg"))
        app.state.front_back_paths.append(back)
        assert app._resolve_extra_backs() == [back]

    def test_none_assignment_passes_through(self, app, tmp_path):
        app.state.local_fronts.append(make_rgb_image(tmp_path / "front.jpg"))
        app.state.front_back_paths.append(None)
        assert app._resolve_extra_backs() == [None]

    def test_mixed_assignments(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        for i in range(3):
            app.state.local_fronts.append(make_rgb_image(tmp_path / f"f{i}.jpg"))
            app.state.front_back_paths.append(back if i == 1 else None)
        result = app._resolve_extra_backs()
        assert result == [None, back, None]


# ---------------------------------------------------------------------------
# _refresh_generate_state
# ---------------------------------------------------------------------------


class TestGenerateState:
    def test_disabled_when_nothing_loaded(self, app):
        app._refresh_generate_state()
        assert "disabled" in str(app.soriano_btn.state())
        assert "disabled" in str(app.fronts_only_btn.state())

    def test_enabled_with_xml(self, app, tmp_path):
        xml = make_xml(
            tmp_path / "t.xml",
            fronts=[{"id": "F1", "name": "C1", "slots": "0"}],
        )
        app.state.xml_paths.append(xml)
        app.running = False
        app._refresh_generate_state()
        assert "disabled" not in str(app.soriano_btn.state())

    def test_enabled_fronts_alone_no_backs(self, app, tmp_path):
        """Fronts alone enable generation (generic cardback is used as fallback)."""
        app.state.local_fronts.append(make_rgb_image(tmp_path / "f.jpg"))
        app.state.front_back_paths.append(None)
        app.state.local_front_crop.append(False)
        app.running = False
        app._refresh_generate_state()
        assert "disabled" not in str(app.soriano_btn.state())
        assert "disabled" not in str(app.fronts_only_btn.state())

    def test_enabled_fronts_with_backs(self, app, tmp_path):
        front = make_rgb_image(tmp_path / "f.jpg")
        back = make_rgb_image(tmp_path / "b.jpg")
        app.state.local_fronts.append(front)
        app.state.front_back_paths.append(back)
        app.state.local_front_crop.append(False)
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        app.running = False
        app._refresh_generate_state()
        assert "disabled" not in str(app.soriano_btn.state())

    def test_disabled_while_running(self, app, tmp_path):
        xml = make_xml(
            tmp_path / "t.xml",
            fronts=[{"id": "F1", "name": "C1", "slots": "0"}],
        )
        app.state.xml_paths.append(xml)
        app.running = True
        app._refresh_generate_state()
        assert "disabled" in str(app.soriano_btn.state())


class TestXmlPlanPreview:
    def test_plan_includes_cards_appended_to_last_xml_pdf(self, app, tmp_path):
        first = make_xml(
            tmp_path / "first.xml",
            fronts=[{"id": f"F{i}", "name": f"First {i}", "slots": str(i)} for i in range(5)],
        )
        second = make_xml(
            tmp_path / "second.xml",
            fronts=[{"id": f"S{i}", "name": f"Second {i}", "slots": str(i)} for i in range(5)],
        )
        app.state.xml_paths.extend([first, second])
        app._xml_orders[first] = parse(first)
        app._xml_orders[second] = parse(second)
        app.state.local_fronts.extend([tmp_path / f"local{i}.jpg" for i in range(8)])

        current_plan = app._loaded_xml_plan()

        assert current_plan is not None
        assert len(current_plan.jobs) == 1
        assert current_plan.jobs[0].is_merged
        assert current_plan.jobs[0].extra_locals == 8
        assert current_plan.jobs[0].total_cards == 18
        assert not current_plan.has_blanks


# ---------------------------------------------------------------------------
# Batch crop toggle (_on_front_crop_all / _on_back_crop_all)
# ---------------------------------------------------------------------------


class TestCropAllToggle:
    def test_set_all_fronts_true(self, app, tmp_path):
        for i in range(4):
            app.state.local_fronts.append(make_rgb_image(tmp_path / f"f{i}.jpg"))
            app.state.front_back_paths.append(None)
            app.state.local_front_crop.append(False)
        app._front_crop_all.set(True)
        app._on_front_crop_all()
        assert all(app.state.local_front_crop)

    def test_clear_all_fronts(self, app, tmp_path):
        for i in range(3):
            app.state.local_fronts.append(make_rgb_image(tmp_path / f"f{i}.jpg"))
            app.state.front_back_paths.append(None)
            app.state.local_front_crop.append(True)
        app._front_crop_all.set(False)
        app._on_front_crop_all()
        assert not any(app.state.local_front_crop)

    def test_set_all_backs_true(self, app, tmp_path):
        for i in range(3):
            p = make_rgb_image(tmp_path / f"b{i}.jpg")
            app.state.local_backs.append(p)
            app.state.local_back_crop.append(False)
        app._back_crop_all.set(True)
        app._on_back_crop_all()
        assert all(app.state.local_back_crop)

    def test_clear_all_backs(self, app, tmp_path):
        for i in range(3):
            p = make_rgb_image(tmp_path / f"b{i}.jpg")
            app.state.local_backs.append(p)
            app.state.local_back_crop.append(True)
        app._back_crop_all.set(False)
        app._on_back_crop_all()
        assert not any(app.state.local_back_crop)

    def test_toggle_empty_list_is_noop(self, app):
        app._front_crop_all.set(True)
        app._on_front_crop_all()  # should not raise
        assert app.state.local_front_crop == []


# ---------------------------------------------------------------------------
# Individual crop-change callbacks
# ---------------------------------------------------------------------------


class TestCropChange:
    def test_front_crop_change(self, app, tmp_path):
        app.state.local_fronts.append(make_rgb_image(tmp_path / "f.jpg"))
        app.state.front_back_paths.append(None)
        app.state.local_front_crop.append(False)
        var = tk.BooleanVar(value=True)
        app._on_front_crop_change(0, var)
        assert app.state.local_front_crop[0] is True

    def test_back_crop_change(self, app, tmp_path):
        app.state.local_backs.append(make_rgb_image(tmp_path / "b.jpg"))
        app.state.local_back_crop.append(False)
        var = tk.BooleanVar(value=True)
        app._on_back_crop_change(0, var)
        assert app.state.local_back_crop[0] is True

    def test_crop_change_out_of_range_is_noop(self, app):
        var = tk.BooleanVar(value=True)
        app._on_front_crop_change(99, var)  # no IndexError

    def test_crop_change_applies_to_selected_fronts(self, app, tmp_path):
        for i in range(3):
            app.state.local_fronts.append(make_rgb_image(tmp_path / f"f{i}.jpg"))
            app.state.front_back_paths.append(None)
            app.state.local_front_crop.append(False)
        app._front_selected_indices = {0, 2}
        app._on_front_crop_change(0, tk.BooleanVar(value=True))
        assert app.state.local_front_crop == [True, False, True]


class TestFrontMultiselection:
    def test_clicking_any_row_label_selects_the_front(self, app, tmp_path):
        app.state.local_fronts.append(make_rgb_image(tmp_path / "front.jpg"))
        app.state.front_back_paths.append(None)
        app.state.local_front_crop.append(False)
        app._front_multiselect_var.set(True)
        app._refresh_front_rows()

        # Delete button is child 0; the selectable number label is child 1.
        app._front_rows[0]["frame"].winfo_children()[1].event_generate("<ButtonPress-1>")

        assert app._front_selected_indices == {0}

    def test_front_rows_render_delete_button_first(self, app, tmp_path):
        """The trash button is the first widget of each front row."""
        front = make_rgb_image(tmp_path / "front.jpg")
        app.state.local_fronts.append(front)
        app.state.front_back_paths.append(None)
        app.state.local_front_crop.append(False)
        app._refresh_front_rows()

        children = app._front_rows[0]["frame"].winfo_children()
        assert isinstance(children[0], ttk.Button)
        assert children[0].cget("text") == "🗑"

    def test_front_delete_button_wires_to_remove_front(self, app, tmp_path):
        front = make_rgb_image(tmp_path / "front.jpg")
        app.state.local_fronts.append(front)
        app.state.front_back_paths.append(None)
        app.state.local_front_crop.append(False)
        app._refresh_front_rows()

        button = app._front_rows[0]["frame"].winfo_children()[0]
        button.invoke()

        assert app.state.local_fronts == []

    def test_back_rows_render_delete_button_first(self, app, tmp_path):
        """The trash button is the first widget of each back row."""
        back = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        app._refresh_back_rows()

        children = app._back_rows[0]["frame"].winfo_children()
        assert isinstance(children[0], ttk.Button)
        assert children[0].cget("text") == "🗑"

    def test_back_delete_button_wires_to_remove_back(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        app._refresh_back_rows()

        button = app._back_rows[0]["frame"].winfo_children()[0]
        button.invoke()

        assert app.state.local_backs == []

    def test_back_choice_number_parses_name_format(self):
        assert LocalsTabMixin._back_choice_number("3 — back.jpg") == 3
        assert LocalsTabMixin._back_choice_number("12 — b…") == 12

    def test_back_choice_number_parses_bare_number(self):
        assert LocalsTabMixin._back_choice_number("7") == 7

    def test_back_choice_number_dash_is_none(self):
        assert LocalsTabMixin._back_choice_number("—") is None

    def test_back_choice_number_garbage_is_none(self):
        assert LocalsTabMixin._back_choice_number("abc") is None

    def test_back_change_applies_to_selected_fronts(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        for i in range(3):
            app.state.local_fronts.append(make_rgb_image(tmp_path / f"f{i}.jpg"))
            app.state.front_back_paths.append(None)
            app.state.local_front_crop.append(False)
        app._front_selected_indices = {0, 2}
        app._on_front_back_change(0, tk.StringVar(value="1"))
        assert app.state.front_back_paths == [back, None, back]

    def test_selection_start_adds_to_previous_selection(self, app):
        app._front_multiselect_var.set(True)
        app._front_selected_indices = {0, 1}
        assert app._on_front_selection_start(2) == "break"
        assert app._front_selected_indices == {0, 1, 2}

    def test_selection_drag_adds_front(self, app):
        app._front_multiselect_var.set(True)
        app._front_selected_indices = {0}
        assert app._on_front_selection_drag(2) == "break"
        assert app._front_selected_indices == {0, 2}


# ---------------------------------------------------------------------------
# Duplicate local images
# ---------------------------------------------------------------------------


class TestDuplicateLocalImages:
    def test_drop_duplicate_fronts_creates_parallel_entries(self, app, tmp_path):
        front = make_rgb_image(tmp_path / "front.jpg")
        app._decode_drop = lambda _files: [front, front]

        app._on_drop_fronts("ignored")

        assert app.state.local_fronts == [front, front]
        assert app.state.front_back_paths == [None, None]
        assert app.state.local_front_crop == [False, False]

    def test_drop_duplicate_backs_creates_parallel_entries(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        app._decode_drop = lambda _files: [back, back]

        app._on_drop_backs("ignored")

        assert app.state.local_backs == [back, back]
        assert app.state.local_back_crop == [False, False]

    def test_removing_one_duplicate_back_keeps_front_assignments(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "back.jpg")
        front = make_rgb_image(tmp_path / "front.jpg")
        app.state.local_backs = [back, back]
        app.state.local_back_crop = [False, False]
        app.state.local_fronts = [front]
        app.state.front_back_paths = [back]
        app.state.local_front_crop = [False]

        app._remove_back(0)

        assert app.state.local_backs == [back]
        assert app.state.front_back_paths == [back]


# ---------------------------------------------------------------------------
# _on_mtg_back_change
# ---------------------------------------------------------------------------


class TestMtgBackChange:
    def _add_deck(self, app, url="https://moxfield.com/decks/abc"):
        from gui.main import MtgUrlDeck
        from src.deck_importer import DeckCard

        deck = MtgUrlDeck(url=url, cards=[DeckCard("Forest", "m21", "1", 1, "main")])
        app.state.mtg_url_decks.append(deck)
        return deck

    def test_selecting_numbered_back_sets_path(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "b.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        deck = self._add_deck(app)
        var = tk.StringVar(value="1")
        app._on_mtg_back_change(0, var)
        assert deck.back_path == back

    def test_selecting_default_clears_path(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "b.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        deck = self._add_deck(app)
        deck.back_path = back
        var = tk.StringVar(value="default")
        app._on_mtg_back_change(0, var)
        assert deck.back_path is None

    def test_out_of_range_deck_idx_is_noop(self, app):
        var = tk.StringVar(value="1")
        app._on_mtg_back_change(99, var)  # no IndexError

    def test_removed_back_cleared_on_refresh(self, app, tmp_path):
        back = make_rgb_image(tmp_path / "b.jpg")
        app.state.local_backs.append(back)
        app.state.local_back_crop.append(False)
        deck = self._add_deck(app)
        deck.back_path = back
        app.state.local_backs.clear()
        app.state.local_back_crop.clear()
        app._refresh_xml_rows()
        assert deck.back_path is None


class TestYugiohRows:
    def test_side_deck_count_is_visible_and_selectable(self, app):
        from src.ygo_scraper import YGOCard, YGODeck

        app._ygo_decks.append(
            YGODeck(
                "Prueba",
                "id",
                [YGOCard(1, "Main", 2, "main"), YGOCard(2, "Side", 15, "side")],
            )
        )

        app._ygo_refresh_rows()

        row = app._ygo_deck_rows[0]
        # Checkboxes are now in the second row (options row), not the summary row
        all_texts = []
        for child in row["outer"].winfo_children():
            for widget in child.winfo_children():
                try:
                    all_texts.append(widget.cget("text"))
                except Exception:
                    pass
        assert "Incluir Side (+15)" in all_texts
        assert row["include_side_var"].get() is False
