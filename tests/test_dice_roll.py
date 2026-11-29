"""Testy przycisku rzutu kością k20 i zapisu wyniku w game_state["ostatni_rzut"]."""
import json
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import main
import save_manager
from helpers import make_game_app, make_point


def _app_waiting_for_roll(threshold=12, **state):
    game_state = {"tura": 0, "ostatni_rzut": None, "rzut_wykonany": False}
    game_state.update(state)
    return make_game_app([make_point("rzut", threshold)], game_state)


# ---------------------------------------------------------------------------
# Wynik rzutu: liczba całkowita 1-20 zapisana pod kluczem ostatni_rzut
# ---------------------------------------------------------------------------

def test_roll_stores_integer_1_to_20_under_ostatni_rzut():
    app = _app_waiting_for_roll()

    for _ in range(300):
        app.game_state["rzut_wykonany"] = False
        app.handle_roll()
        result = app.game_state["ostatni_rzut"]
        assert isinstance(result, int) and not isinstance(result, bool)
        assert 1 <= result <= 20


def test_roll_asks_random_for_d20_range(monkeypatch):
    calls = []
    monkeypatch.setattr(main.random, "randint", lambda a, b: calls.append((a, b)) or 7)

    app = _app_waiting_for_roll()
    app.handle_roll()

    assert calls == [(1, 20)]
    assert app.game_state["ostatni_rzut"] == 7


@pytest.mark.parametrize("value", [1, 20])
def test_roll_boundary_values_are_stored_and_shown(monkeypatch, value):
    monkeypatch.setattr(main.random, "randint", lambda a, b: value)

    app = _app_waiting_for_roll()
    app.handle_roll()

    assert app.game_state["ostatni_rzut"] == value
    assert any(str(value) in text for text, _ in app.chat_display.segments)


def test_successful_roll_updates_flags_chat_and_panel(monkeypatch):
    monkeypatch.setattr(main.random, "randint", lambda a, b: 15)
    app = _app_waiting_for_roll()

    app.handle_roll()

    assert app.game_state["ostatni_rzut"] == 15
    assert app.game_state["rzut_wykonany"] is True
    assert app.has_unsaved_changes is True
    app.update_turning_points_ui.assert_called_once()
    # wynik pokazany graczowi jako zwykła wiadomość systemowa (nie błąd)
    assert ("System: ", ("system_tag",)) in app.chat_display.segments
    assert "15" in app.chat_display.content
    all_tags = [tag for _, tags in app.chat_display.segments for tag in tags]
    assert "error_tag" not in all_tags


# ---------------------------------------------------------------------------
# Blokady: rzut tylko gdy wymaga go punkt zwrotny i tylko raz na turę
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "points",
    [
        [],
        [make_point("tura", 3)],
        [make_point("rzut", 10, status="wykonany")],
        # pierwszy oczekujący punkt wymaga tury – rzut z kolejnego punktu nie wystarczy
        [make_point("tura", 3, point_id=1), make_point("rzut", 10, point_id=2)],
    ],
    ids=["brak_punktow", "punkt_tury", "punkt_wykonany", "najpierw_tura"],
)
def test_roll_refused_when_story_does_not_need_it(points):
    app = make_game_app(points, {"tura": 0, "ostatni_rzut": None, "rzut_wykonany": False})

    app.handle_roll()

    assert app.game_state["ostatni_rzut"] is None
    assert app.game_state["rzut_wykonany"] is False
    assert app.has_unsaved_changes is False
    app.update_turning_points_ui.assert_not_called()
    assert "nie wymaga rzutu" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("nie wymaga rzutu")


def test_second_roll_in_same_turn_is_refused_and_keeps_first_result(monkeypatch):
    results = iter([7, 19])
    monkeypatch.setattr(main.random, "randint", lambda a, b: next(results))
    app = _app_waiting_for_roll()

    app.handle_roll()
    app.handle_roll()

    assert app.game_state["ostatni_rzut"] == 7
    assert "już rzut" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("już rzut")
    app.update_turning_points_ui.assert_called_once()


def test_roll_allowed_again_after_turn_flag_is_cleared(monkeypatch):
    results = iter([4, 18])
    monkeypatch.setattr(main.random, "randint", lambda a, b: next(results))
    app = _app_waiting_for_roll()

    app.handle_roll()
    app.game_state["rzut_wykonany"] = False  # tak robi safe_stream_and_parse po udanej turze
    app.handle_roll()

    assert app.game_state["ostatni_rzut"] == 18


# ---------------------------------------------------------------------------
# is_roll_allowed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "points, expected",
    [
        ([], False),
        ([make_point("rzut", 10)], True),
        ([make_point("tura", 2)], False),
        ([make_point("rzut", 10, status="wykonany"), make_point("rzut", 12, point_id=2)], True),
        ([make_point("rzut", 10, status="wykonany"), make_point("tura", 2, point_id=2)], False),
        ([make_point("tura", 2), make_point("rzut", 10, point_id=2)], False),
        ([make_point("rzut", 10, status="wykonany")], False),
    ],
    ids=["pusto", "rzut", "tura", "rzut_po_wykonanym", "tura_po_wykonanym", "tura_blokuje_rzut", "wszystko_wykonane"],
)
def test_is_roll_allowed_looks_only_at_first_pending_point(points, expected):
    assert make_game_app(points).is_roll_allowed() is expected


def test_is_roll_allowed_supports_dict_conditions():
    dict_point = SimpleNamespace(status="oczekujacy", condition={"type": "rzut", "value": 10})
    other_point = SimpleNamespace(status="oczekujacy", condition={"type": "tura", "value": 1})

    assert make_game_app([dict_point]).is_roll_allowed() is True
    assert make_game_app([other_point]).is_roll_allowed() is False


# ---------------------------------------------------------------------------
# Przycisk i etykieta stanu w panelu (update_turning_points_ui)
# ---------------------------------------------------------------------------

def _panel_app(points, game_state):
    app = make_game_app(points, game_state)
    # prawdziwa metoda zamiast atrapy z make_game_app; panel kart pomijamy (brak points_container)
    app.update_turning_points_ui = main.HybridGMRoleplayChatApp.update_turning_points_ui.__get__(app)
    app.roll_button = MagicMock()
    app.state_label = MagicMock()
    return app


@pytest.mark.parametrize(
    "points, state, expected",
    [
        ([make_point("rzut", 10)], {"rzut_wykonany": False}, tk.NORMAL),
        ([make_point("rzut", 10)], {"rzut_wykonany": True}, tk.DISABLED),
        ([make_point("tura", 2)], {"rzut_wykonany": False}, tk.DISABLED),
        ([], {"rzut_wykonany": False}, tk.DISABLED),
    ],
    ids=["mozna_rzucac", "juz_rzucono", "punkt_tury", "brak_punktow"],
)
def test_roll_button_enabled_only_when_roll_is_possible(points, state, expected):
    app = _panel_app(points, {"tura": 0, "ostatni_rzut": None, **state})

    app.update_turning_points_ui()

    app.roll_button.config.assert_called_with(state=expected)


@pytest.mark.parametrize("roll, shown", [(None, "brak"), (14, "14")])
def test_state_label_shows_last_roll(roll, shown):
    app = _panel_app([make_point("rzut", 10)], {"tura": 3, "ostatni_rzut": roll})

    app.update_turning_points_ui()

    text = app.state_label.config.call_args.kwargs["text"]
    assert f"Ostatni rzut: {shown}" in text
    assert "Tura 3" in text


# ---------------------------------------------------------------------------
# Dyrektywa dla GM: wynik rzutu trafia do promptu
# ---------------------------------------------------------------------------

def _sent_prompt(app, prompt="Otwieram drzwi."):
    app.llm_chat = MagicMock()
    app.safe_stream_and_parse = MagicMock(return_value=True)
    app.simulate_llm_response(prompt)
    return app.llm_chat.send_message_stream.call_args.args[0]


def test_failed_roll_tells_gm_to_describe_consequences():
    app = make_game_app([make_point("rzut", 12)], {"tura": 0, "ostatni_rzut": 5})
    sent = _sent_prompt(app)
    assert sent.startswith("Otwieram drzwi.")
    assert "NIEUDANY RZUT" in sent and "wynik 5" in sent and "min. 12" in sent


def test_successful_roll_tells_gm_it_can_close_the_stage():
    app = make_game_app([make_point("rzut", 12)], {"tura": 0, "ostatni_rzut": 12})
    sent = _sent_prompt(app)
    assert "zweryfikowany rzutem" in sent and "NIEUDANY" not in sent


def test_no_roll_means_no_dice_directive():
    app = make_game_app([make_point("rzut", 12)], {"tura": 0, "ostatni_rzut": None})
    assert _sent_prompt(app) == "Otwieram drzwi."


def test_turn_point_directive_does_not_mention_dice():
    app = make_game_app([make_point("tura", 3, title="Zasadzka")], {"tura": 1, "ostatni_rzut": 20})
    sent = _sent_prompt(app)
    assert "Zasadzka" in sent and "rzutem" not in sent and "NIEUDANY" not in sent


# ---------------------------------------------------------------------------
# Życie rzutu: zużycie po ocenie przez GM i reset flagi po udanej turze
# ---------------------------------------------------------------------------

def test_roll_at_threshold_completes_point_and_is_consumed():
    app = make_game_app([make_point("rzut", 12)], {"tura": 2, "ostatni_rzut": 12, "rzut_wykonany": True})

    cleaned = app._extract_and_complete_turning_points("GM opisuje sukces.")

    assert cleaned == "GM opisuje sukces."
    assert app.turning_points[0].status == "wykonany"
    assert app.game_state["ostatni_rzut"] is None
    assert app.game_state["rzut_wykonany"] is False
    assert app.game_state["tura"] == 0


def test_failed_roll_is_consumed_but_point_stays_pending_and_player_can_roll_again():
    app = make_game_app([make_point("rzut", 12)], {"tura": 2, "ostatni_rzut": 5, "rzut_wykonany": True})

    app._extract_and_complete_turning_points("GM opisuje porażkę.")

    assert app.turning_points[0].status == "oczekujacy"
    assert app.game_state["ostatni_rzut"] is None
    assert app.game_state["rzut_wykonany"] is False
    assert app.is_roll_allowed() is True


def test_gm_tag_cannot_complete_roll_point_without_a_roll():
    app = make_game_app([make_point("rzut", 12)], {"tura": 5, "ostatni_rzut": None})

    cleaned = app._extract_and_complete_turning_points("Za wcześnie. [PUNKT_ZALICZONY: 1]")

    assert cleaned == "Za wcześnie."
    assert app.turning_points[0].status == "oczekujacy"


def test_successful_turn_clears_roll_flag_so_next_turn_can_roll(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "SAVE_DIR", tmp_path)
    app = make_game_app([make_point("rzut", 12)], {"tura": 0, "ostatni_rzut": 3, "rzut_wykonany": True})
    app.current_save_path = tmp_path / "autosave.json"
    app.clean_chat_history = [{"sender": "Me", "text": "Skaczę."}]

    ok = app.safe_stream_and_parse(iter(["GM: ", "Spadasz."]), "Skaczę.")

    assert ok is True
    assert app.game_state["tura"] == 1
    assert app.game_state["rzut_wykonany"] is False
    assert app.game_state["ostatni_rzut"] is None  # nieudany rzut zużyty
    assert app.is_roll_allowed() is True
    saved = json.loads(app.current_save_path.read_text(encoding="utf-8"))
    assert saved["game_state"]["tura"] == 1


# ---------------------------------------------------------------------------
# Rzut trafia do pliku zapisu i wraca po wczytaniu
# ---------------------------------------------------------------------------

def test_rolled_value_survives_save_and_load(tmp_path, monkeypatch):
    save_file = tmp_path / "savegame" / "rzut.json"
    monkeypatch.setattr(save_manager, "SAVE_DIR", tmp_path / "savegame")
    monkeypatch.setattr("save_manager.filedialog.asksaveasfilename", lambda **kw: str(save_file))
    monkeypatch.setattr("save_manager.filedialog.askopenfilename", lambda **kw: str(save_file))
    monkeypatch.setattr(main.random, "randint", lambda a, b: 17)

    writer = _app_waiting_for_roll()
    writer.handle_roll()
    writer.handle_save()

    raw = json.loads(save_file.read_text(encoding="utf-8"))
    assert raw["game_state"]["ostatni_rzut"] == 17
    assert raw["game_state"]["rzut_wykonany"] is True

    reader = make_game_app([], {"tura": 0, "ostatni_rzut": None})
    reader.restore_loaded_session = MagicMock()
    reader.handle_load_in_game()

    assert reader.game_state["ostatni_rzut"] == 17
    assert reader.game_state["rzut_wykonany"] is True
