"""Testy: wybór postaci na starcie, tworzenie postaci, panel postaci w oknie gry,
przyciski Zapisz/Wczytaj oraz prosty interfejs czatu.

Testy z prawdziwym oknem Tk są pomijane automatycznie, gdy brak ekranu (np. CI bez xvfb).
Lokalnie na Linuksie: `xvfb-run -a pytest`."""
import json
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

import character_manager
import generate_character as generate_character_module
import interface
import llm_client
import main
from character import Character, validate_character_response
from config import CHARACTERS_DIR, Config
from llm_client import LLMConfigError
from helpers import (
    COMPANION,
    PLAYER,
    FakeLLM,
    all_label_texts,
    find_by_text,
    make_point,
    walk_widgets,
)


def _character(name="Lyra", **overrides):
    data = dict(COMPANION, name=name)
    data.update(overrides)
    return data


@pytest.fixture
def tk_root():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Brak ekranu – test z prawdziwym oknem Tk pominięty")
    root.withdraw()
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass  # okno zostało już zamknięte przez testowany kod


@pytest.fixture
def characters_dir(tmp_path, monkeypatch):
    path = tmp_path / "characters"
    monkeypatch.setattr(character_manager, "CHARACTERS_DIR", path)
    return path


@pytest.fixture
def no_dialogs(monkeypatch):
    """Podmienia wszystkie okna dialogowe messagebox (inaczej testy by się zawiesiły)."""
    mocks = SimpleNamespace(
        showwarning=MagicMock(),
        showerror=MagicMock(),
        showinfo=MagicMock(),
        askyesno=MagicMock(return_value=False),
    )
    for name, mock in vars(mocks).items():
        monkeypatch.setattr(interface.messagebox, name, mock)
    return mocks


# ===========================================================================
# 1. Model Character i generowanie postaci (ekran tworzenia postaci – logika)
# ===========================================================================

@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("personality"),
        lambda d: d.update(name=""),
        lambda d: d.update(name="   "),
        lambda d: d.update(example_dialogue=123),
        lambda d: d.update(bonus="pole spoza szablonu"),
    ],
    ids=["brak_pola", "puste_imie", "same_spacje", "liczba_zamiast_tekstu", "dodatkowe_pole"],
)
def test_character_model_rejects_invalid_data(mutate):
    data = _character()
    mutate(data)
    with pytest.raises(ValidationError):
        Character.model_validate(data)


def test_character_model_strips_whitespace():
    assert Character.model_validate(_character(name="  Lyra  ")).name == "Lyra"


@pytest.mark.parametrize("text", ["", "nie json", "[]", '{"name": "Lyra"}'])
def test_validate_character_response_rejects_bad_json(text):
    with pytest.raises(ValidationError):
        validate_character_response(text)


def test_generate_character_returns_validated_character():
    provider = FakeLLM([json.dumps(_character())])

    result = generate_character_module.generate_character("  twardy zwiadowca  ", provider)

    assert isinstance(result, Character) and result.name == "Lyra"
    contents, kwargs = provider.calls[0]
    assert json.loads(contents) == {"player_description": "twardy zwiadowca"}
    assert kwargs["json_schema"] == Character.model_json_schema()
    assert kwargs["system_instruction"]


def test_generate_character_retries_with_validation_feedback():
    provider = FakeLLM(["to nie jest json", json.dumps(_character())])

    result = generate_character_module.generate_character("zwiadowca", provider)

    assert result.name == "Lyra"
    retry = json.loads(provider.calls[1][0])
    assert retry["previous_response"] == "to nie jest json"
    assert retry["validation_errors"]


def test_generate_character_gives_up_after_max_attempts():
    provider = FakeLLM(["zły", "zły"])

    with pytest.raises(Exception, match="Brak poprawnej postaci po 2 próbach") as exc_info:
        generate_character_module.generate_character("zwiadowca", provider)

    assert isinstance(exc_info.value.__cause__, ValidationError)
    assert len(provider.calls) == 2


def test_generate_character_respects_custom_attempt_limit():
    provider = FakeLLM(["zły"])
    with pytest.raises(Exception, match="po 1 próbach"):
        generate_character_module.generate_character("zwiadowca", provider, max_attempts=1)
    assert len(provider.calls) == 1


@pytest.mark.parametrize("description", ["", "   ", "\n\t"])
def test_generate_character_rejects_empty_description_without_calling_llm(description):
    provider = FakeLLM([])
    with pytest.raises(ValueError):
        generate_character_module.generate_character(description, provider)
    assert provider.calls == []


# ===========================================================================
# 2. character_manager: zapis i wczytywanie plików postaci
# ===========================================================================

@pytest.mark.parametrize(
    "name, expected",
    [
        ("Adela Kruk", "Adela_Kruk.json"),
        ("  Żółć Gęślą  ", "Żółć_Gęślą.json"),
        ("Jan-Paweł II", "Jan-Paweł_II.json"),
        ("a/b\\c", "a_b_c.json"),
        ("../../etc/passwd", "etc_passwd.json"),
        ("", "character.json"),
        ("***", "character.json"),
    ],
)
def test_character_filename_is_safe(name, expected):
    assert character_manager.character_filename(name) == expected


def test_save_character_creates_folder_and_writes_utf8_json(characters_dir):
    assert not characters_dir.exists()

    path = character_manager.save_character(Character.model_validate(_character("Żaneta")))

    assert path == characters_dir / "Żaneta.json"
    raw = path.read_text(encoding="utf-8")
    assert "Zwiadowczyni z Północy" in raw  # polskie znaki nie są zamieniane na \uXXXX
    assert raw.endswith("\n")
    assert json.loads(raw)["name"] == "Żaneta"


def test_save_character_accepts_dict_and_overwrites_same_name(characters_dir):
    character_manager.save_character(_character("Lyra"))
    character_manager.save_character(_character("Lyra", personality="Zmieniona"))

    files = list(characters_dir.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8"))["personality"] == "Zmieniona"


def test_save_character_rejects_invalid_data_and_writes_nothing(characters_dir):
    bad = _character()
    del bad["personality"]

    with pytest.raises(ValidationError):
        character_manager.save_character(bad)

    assert not list(characters_dir.glob("*.json")) if characters_dir.exists() else True


def test_load_characters_empty_folder_returns_empty_list(characters_dir):
    assert character_manager.load_characters() == []
    assert characters_dir.exists()


def test_load_characters_returns_valid_files_sorted_and_skips_broken_ones(characters_dir):
    character_manager.save_character(_character("Bartek"))
    character_manager.save_character(_character("Adam"))
    (characters_dir / "uszkodzony.json").write_text("{ nie json", encoding="utf-8")
    (characters_dir / "brak_pol.json").write_text(json.dumps({"name": "X"}), encoding="utf-8")
    (characters_dir / "lista.json").write_text("[]", encoding="utf-8")
    (characters_dir / "notatki.txt").write_text("to nie postać", encoding="utf-8")

    loaded = character_manager.load_characters()

    assert [c["name"] for c in loaded] == ["Adam", "Bartek"]
    assert all(set(c) == set(COMPANION) for c in loaded)


def test_every_bundled_character_file_is_valid():
    files = sorted(CHARACTERS_DIR.glob("*.json"))
    if not files:
        pytest.skip("Brak plików postaci w repozytorium")
    for path in files:
        Character.model_validate(json.loads(path.read_text(encoding="utf-8")))


# ===========================================================================
# 3. Ekran wyboru postaci na starcie (CharacterSelectWindow)
# ===========================================================================

def _tile_names(window):
    return [
        str(child.cget("text")).strip()
        for child in window.tiles_frame.winfo_children()
        if isinstance(child, ttk.LabelFrame)
    ]


def test_select_screen_shows_one_tile_per_valid_character(tk_root, no_dialogs, characters_dir):
    for name in ("Adam", "Bartek", "Celina"):
        character_manager.save_character(_character(name))
    (characters_dir / "uszkodzony.json").write_text("{ nie json", encoding="utf-8")

    window = interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())

    assert _tile_names(window) == ["Adam", "Bartek", "Celina"]
    assert len(find_by_text(window.tiles_frame, "Wybierz tę postać")) == 3
    no_dialogs.showwarning.assert_not_called()


def test_select_screen_tile_shows_all_template_fields_read_only(tk_root, no_dialogs, characters_dir):
    character_manager.save_character(_character("Adam"))

    window = interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())

    text_widgets = [w for w in walk_widgets(window.tiles_frame) if isinstance(w, tk.Text)]
    assert len(text_widgets) == 1
    content = text_widgets[0].get("1.0", tk.END)
    for field in ("role_and_background", "personality", "conversation_style", "knowledge_and_limits", "example_dialogue"):
        assert COMPANION[field].splitlines()[0] in content
    assert str(text_widgets[0].cget("state")) == "disabled"


def test_select_screen_without_characters_warns_player(tk_root, no_dialogs, characters_dir):
    window = interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())

    assert "Brak postaci w folderze characters/." in all_label_texts(window.tiles_frame)
    no_dialogs.showwarning.assert_called_once()
    assert no_dialogs.showwarning.call_args.args[0] == "Brak postaci"


def test_select_screen_has_title_buttons_and_f8_binding(tk_root, no_dialogs, characters_dir):
    character_manager.save_character(_character("Adam"))

    interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())

    assert tk_root.title() == "Wybierz postać do roli"
    assert find_by_text(tk_root, "✨ Generuj")
    assert find_by_text(tk_root, "📁 Wczytaj grę")
    assert tk_root.bind("<F8>")


def test_select_screen_load_button_calls_menu_load_handler(tk_root, no_dialogs, characters_dir, monkeypatch):
    character_manager.save_character(_character("Adam"))
    handler = MagicMock()
    monkeypatch.setattr(interface.CharacterSelectWindow, "handle_load_game_from_menu", handler)

    interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())
    find_by_text(tk_root, "📁 Wczytaj grę")[0].invoke()

    handler.assert_called_once()


def test_description_placeholder_behaviour(tk_root, no_dialogs, characters_dir):
    character_manager.save_character(_character("Adam"))
    window = interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())
    entry = window.description_entry
    text = lambda: entry.get("1.0", tk.END).strip()

    assert text() == window.placeholder_text

    window._on_placeholder_focus_in(None)  # kliknięcie w pole czyści podpowiedź
    assert text() == ""

    window._on_placeholder_focus_out(None)  # puste pole po wyjściu wraca do podpowiedzi
    assert text() == window.placeholder_text

    window._on_placeholder_focus_in(None)
    entry.insert("1.0", "Mój opis")
    window._on_placeholder_focus_out(None)  # wpisany tekst nie jest nadpisywany
    window._on_placeholder_focus_in(None)
    assert text() == "Mój opis"


# --- wybór postaci -> dialog "Twoja postać (Gracz)" ------------------------

def _open_player_dialog(tk_root, monkeypatch, characters_dir):
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)  # okno wycofane = brak możliwości grab
    character_manager.save_character(_character("Adam"))
    callback = MagicMock()
    window = interface.CharacterSelectWindow(tk_root, on_character_selected=callback)
    window.select_character(_character("Adam"))
    dialog = next(w for w in tk_root.winfo_children() if isinstance(w, tk.Toplevel))
    entries = [w for w in walk_widgets(dialog) if isinstance(w, ttk.Entry)]
    texts = [w for w in walk_widgets(dialog) if isinstance(w, tk.Text)]
    button = find_by_text(dialog, "Rozpocznij przygodę")[0]
    return callback, dialog, entries, texts[0], button


def test_player_dialog_defaults_are_passed_to_game(tk_root, no_dialogs, characters_dir, monkeypatch):
    callback, dialog, (name_entry, personality_entry), background, button = _open_player_dialog(
        tk_root, monkeypatch, characters_dir
    )
    assert name_entry.get() == "Bohater"

    button.invoke()

    callback.assert_called_once()
    companion, player = callback.call_args.args
    assert companion["name"] == "Adam"
    assert player["name"] == "Bohater"
    assert player["role_and_background"] and player["personality"]


def test_player_dialog_passes_custom_player_data_trimmed(tk_root, no_dialogs, characters_dir, monkeypatch):
    callback, dialog, (name_entry, personality_entry), background, button = _open_player_dialog(
        tk_root, monkeypatch, characters_dir
    )
    name_entry.delete(0, tk.END)
    name_entry.insert(0, "  Kael  ")
    background.delete("1.0", tk.END)
    background.insert("1.0", "Wędrowny alchemik\n")
    personality_entry.delete(0, tk.END)
    personality_entry.insert(0, " Ciekawski ")

    button.invoke()

    assert callback.call_args.args[1] == {
        "name": "Kael",
        "role_and_background": "Wędrowny alchemik",
        "personality": "Ciekawski",
    }


def test_player_dialog_blank_name_falls_back_to_default(tk_root, no_dialogs, characters_dir, monkeypatch):
    callback, dialog, (name_entry, *_), background, button = _open_player_dialog(tk_root, monkeypatch, characters_dir)
    name_entry.delete(0, tk.END)
    name_entry.insert(0, "    ")

    button.invoke()

    assert callback.call_args.args[1]["name"] == "Bohater"


# --- wczytanie gry z menu głównego ----------------------------------------

def _menu_stub():
    window = interface.CharacterSelectWindow.__new__(interface.CharacterSelectWindow)
    window.root = MagicMock()
    return window


def test_menu_load_success_closes_menu_and_starts_game_with_save_data(monkeypatch):
    data = {"character": _character(), "system_instruction": "x", "chat_history": []}
    monkeypatch.setattr(interface, "load_game", lambda parent_window=None: (True, data))
    game_window = MagicMock()
    monkeypatch.setattr(interface.tk, "Tk", lambda: game_window)
    game_cls = MagicMock()
    monkeypatch.setattr(main, "HybridGMRoleplayChatApp", game_cls)
    window = _menu_stub()

    window.handle_load_game_from_menu()

    window.root.destroy.assert_called_once()
    game_cls.assert_called_once_with(game_window, character=data["character"], save_data=data)
    game_window.mainloop.assert_called_once()


def test_menu_load_cancelled_keeps_menu_open(monkeypatch):
    monkeypatch.setattr(interface, "load_game", lambda parent_window=None: (False, "Anulowano wybór pliku."))
    window = _menu_stub()

    window.handle_load_game_from_menu()

    window.root.destroy.assert_not_called()


def test_menu_load_failure_keeps_menu_open(monkeypatch):
    monkeypatch.setattr(interface, "load_game", lambda parent_window=None: (False, "Błąd podczas odczytu pliku: x"))
    monkeypatch.setattr(interface.messagebox, "showerror", MagicMock())
    window = _menu_stub()

    window.handle_load_game_from_menu()

    window.root.destroy.assert_not_called()


def test_menu_load_failure_is_shown_to_player(monkeypatch):
    monkeypatch.setattr(interface, "load_game", lambda parent_window=None: (False, "Błąd podczas odczytu pliku: x"))
    showerror = MagicMock()
    monkeypatch.setattr(interface.messagebox, "showerror", showerror)
    window = _menu_stub()

    window.handle_load_game_from_menu()

    showerror.assert_called_once()


# ===========================================================================
# 4. Ekran tworzenia postaci (przycisk „Generuj")
# ===========================================================================

@pytest.fixture
def select_window(tk_root, no_dialogs, characters_dir, monkeypatch):
    character_manager.save_character(_character("Adam"))
    monkeypatch.setattr(interface, "load_config", lambda: Config())
    window = interface.CharacterSelectWindow(tk_root, on_character_selected=MagicMock())
    no_dialogs.showinfo.reset_mock()
    return window


def _type_description(window, text):
    window._on_placeholder_focus_in(None)
    window.description_entry.delete("1.0", tk.END)
    window.description_entry.insert("1.0", text)


@pytest.mark.parametrize("text", ["", "   "], ids=["puste", "spacje"])
def test_generate_without_description_only_warns(select_window, no_dialogs, monkeypatch, text):
    create_provider = MagicMock()
    monkeypatch.setattr(llm_client, "create_provider", create_provider)
    _type_description(select_window, text)

    select_window.trigger_character_generation()

    no_dialogs.showwarning.assert_called_once()
    assert "opis" in no_dialogs.showwarning.call_args.args[1]
    create_provider.assert_not_called()


def test_generate_with_untouched_placeholder_only_warns(select_window, no_dialogs, monkeypatch):
    create_provider = MagicMock()
    monkeypatch.setattr(llm_client, "create_provider", create_provider)

    select_window.trigger_character_generation()  # pole nadal zawiera szarą podpowiedź

    no_dialogs.showwarning.assert_called_once()
    create_provider.assert_not_called()


def test_generate_with_missing_llm_configuration_shows_user_message(select_window, no_dialogs, monkeypatch):
    def _raise(cfg):
        raise LLMConfigError("brak klucza", user_message="❌ Brak GEMINI_API_KEY")

    monkeypatch.setattr(llm_client, "create_provider", _raise)
    _type_description(select_window, "twardy zwiadowca")

    select_window.trigger_character_generation()

    no_dialogs.showerror.assert_called_once()
    assert no_dialogs.showerror.call_args.args[1] == "❌ Brak GEMINI_API_KEY"
    no_dialogs.showinfo.assert_not_called()


def test_generate_success_saves_character_refreshes_tiles_and_resets_field(
    select_window, no_dialogs, characters_dir, monkeypatch
):
    monkeypatch.setattr(llm_client, "create_provider", lambda cfg: FakeLLM())
    monkeypatch.setattr(
        interface, "generate_character", lambda description, provider: Character.model_validate(_character("Nowa"))
    )
    _type_description(select_window, "twardy zwiadowca")

    select_window.trigger_character_generation()

    assert (characters_dir / "Nowa.json").exists()
    assert _tile_names(select_window) == ["Adam", "Nowa"]
    assert select_window.description_entry.get("1.0", tk.END).strip() == select_window.placeholder_text
    assert [call.args[0] for call in no_dialogs.showinfo.call_args_list] == ["Generowanie", "Sukces"]
    no_dialogs.showerror.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [Exception("Brak poprawnej postaci po 2 próbach."), RuntimeError("429 RESOURCE_EXHAUSTED"), RuntimeError("Request timed out.")],
    ids=["zly_json", "limit_api", "timeout"],
)
def test_generate_failure_shows_error_keeps_description_and_saves_nothing(
    select_window, no_dialogs, characters_dir, monkeypatch, error
):
    monkeypatch.setattr(llm_client, "create_provider", lambda cfg: FakeLLM())

    def _fail(description, provider):
        raise error

    monkeypatch.setattr(interface, "generate_character", _fail)
    _type_description(select_window, "twardy zwiadowca")

    select_window.trigger_character_generation()

    no_dialogs.showerror.assert_called_once()
    assert str(error) in no_dialogs.showerror.call_args.args[1]
    assert select_window.description_entry.get("1.0", tk.END).strip() == "twardy zwiadowca"
    assert [p.name for p in characters_dir.glob("*.json")] == ["Adam.json"]
    assert _tile_names(select_window) == ["Adam"]


# ===========================================================================
# 5. Okno gry: panel postaci, czat, przyciski Zapisz / Wczytaj / Rzut
# ===========================================================================

@pytest.fixture
def game(tk_root, monkeypatch):
    """Prawdziwe okno gry bez LLM (init_llm_chat/handlery podmienione, żeby nic nie szło do API)."""
    monkeypatch.setattr(main.HybridGMRoleplayChatApp, "init_llm_chat", MagicMock())
    monkeypatch.setattr(main.HybridGMRoleplayChatApp, "handle_save", MagicMock())
    monkeypatch.setattr(main.HybridGMRoleplayChatApp, "handle_load_in_game", MagicMock())
    monkeypatch.setattr(main.HybridGMRoleplayChatApp, "handle_back", MagicMock())
    return main.HybridGMRoleplayChatApp(tk_root, _character(), player_character=dict(PLAYER))


def _chat_text(app):
    return app.chat_display.get("1.0", tk.END)


def test_game_window_title_and_greeting_name_the_companion(game, tk_root):
    assert "Lyra" in tk_root.title()
    assert "Załadowano profil postaci" in _chat_text(game)
    assert COMPANION["role_and_background"] in _chat_text(game)


def test_character_panel_shows_player_and_companion_cards(game):
    texts = all_label_texts(game.chars_container)

    assert any("Twoja postać" in t for t in texts)
    assert any("Towarzysz" in t for t in texts)
    assert PLAYER["name"] in texts and COMPANION["name"] in texts
    assert f"Tło: {PLAYER['role_and_background']}" in texts
    assert f"Rola: {COMPANION['role_and_background']}" in texts
    assert not any("Napotkane postacie" in t for t in texts)


def test_character_panel_lists_encountered_npcs(game):
    game.npcs = [
        {"name": "Borin", "description": "Krasnoludzki kowal"},
        {"name": "Mirella", "description": "Zielarka z doliny"},
    ]

    game.render_character_cards()
    texts = all_label_texts(game.chars_container)

    assert any("Napotkane postacie" in t for t in texts)
    assert {"• Borin", "Krasnoludzki kowal", "• Mirella", "Zielarka z doliny"} <= set(texts)


def test_character_panel_refreshes_after_character_swap(game):
    game.character = _character("Nowa")
    game.player_character = {"name": "Inny Gracz", "role_and_background": "Kupiec"}

    game.render_character_cards()
    texts = all_label_texts(game.chars_container)

    assert "Nowa" in texts and "Inny Gracz" in texts
    assert "Lyra" not in texts and PLAYER["name"] not in texts


def test_default_player_card_used_when_no_player_given(tk_root, monkeypatch):
    monkeypatch.setattr(main.HybridGMRoleplayChatApp, "init_llm_chat", MagicMock())

    app = main.HybridGMRoleplayChatApp(tk_root, _character())

    assert "Gracz (Ty)" in all_label_texts(app.chars_container)


def test_game_window_has_save_load_back_roll_and_send_buttons(game):
    for label in ("💾 Zapisz grę", "📂 Wczytaj grę", "Powrót", "🎲 Rzut k20", "Wyślij"):
        assert find_by_text(game.root, label), f"brak przycisku {label}"


def test_save_button_calls_handle_save(game):
    find_by_text(game.root, "💾 Zapisz grę")[0].invoke()
    main.HybridGMRoleplayChatApp.handle_save.assert_called_once()


def test_load_button_calls_handle_load_in_game(game):
    find_by_text(game.root, "📂 Wczytaj grę")[0].invoke()
    main.HybridGMRoleplayChatApp.handle_load_in_game.assert_called_once()


def test_back_button_calls_handle_back(game):
    find_by_text(game.root, "Powrót")[0].invoke()
    main.HybridGMRoleplayChatApp.handle_back.assert_called_once()


def test_f5_and_f8_shortcuts_are_bound(game, tk_root):
    assert tk_root.bind("<F5>")
    assert tk_root.bind("<F8>")


def test_roll_button_rolls_stores_result_and_locks_itself(game):
    game.turning_points = [make_point("rzut", 12)]
    game.game_state = {"tura": 0, "ostatni_rzut": None, "rzut_wykonany": False}
    game.update_turning_points_ui()
    button = find_by_text(game.root, "🎲 Rzut k20")[0]
    assert str(button.cget("state")) == "normal"

    button.invoke()

    assert 1 <= game.game_state["ostatni_rzut"] <= 20
    assert f"Ostatni rzut: {game.game_state['ostatni_rzut']}" in game.state_label.cget("text")
    assert "Wynik" in _chat_text(game)
    assert str(button.cget("state")) == "disabled"  # jeden rzut na turę


def test_roll_button_disabled_when_story_does_not_need_a_roll(game):
    game.turning_points = [make_point("tura", 3)]

    game.update_turning_points_ui()

    assert str(find_by_text(game.root, "🎲 Rzut k20")[0].cget("state")) == "disabled"


# --- prosty czat -----------------------------------------------------------

def test_send_button_shows_player_message_clears_entry_and_schedules_gm_reply(game, tk_root, monkeypatch):
    after = MagicMock()
    monkeypatch.setattr(tk_root, "after", after)
    game.simulate_llm_response = MagicMock()
    game.msg_entry.insert(0, "  Idę na północ.  ")

    find_by_text(game.root, "Wyślij")[0].invoke()

    assert "Me: Idę na północ." in _chat_text(game)
    assert game.msg_entry.get() == ""
    delay, callback = after.call_args.args
    assert delay == 600
    callback()
    game.simulate_llm_response.assert_called_once_with("Idę na północ.")


@pytest.mark.parametrize("text", ["", "     "])
def test_empty_message_is_ignored(game, tk_root, monkeypatch, text):
    after = MagicMock()
    monkeypatch.setattr(tk_root, "after", after)
    before = _chat_text(game)
    game.msg_entry.insert(0, text)

    game.send_message()

    assert _chat_text(game) == before
    after.assert_not_called()


def test_enter_key_is_bound_to_sending(game):
    assert game.msg_entry.bind("<Return>")


def test_streamed_message_replaces_partial_text_instead_of_appending(game):
    game.start_streaming_message("Mistrz Gry & Świat", "bot_tag")
    game.update_streaming_message("Wit")
    game.update_streaming_message("Witaj")
    game.update_streaming_message("Witaj, wędrowcze.")
    game.finish_streaming_message()

    text = _chat_text(game)
    assert "Mistrz Gry & Świat: Witaj, wędrowcze." in text
    assert "WitWit" not in text


def test_chat_window_is_read_only_for_the_player(game):
    game.append_message("Me", "test", "user_tag")
    assert str(game.chat_display.cget("state")) == "disabled"


def test_error_message_is_red_and_starts_on_new_line_after_interrupted_stream(game):
    game.start_streaming_message("Mistrz Gry & Świat", "bot_tag")
    game.update_streaming_message("Wiatr wy")

    game.show_system_error("⚠️ Model nie odpowiedział")

    assert "Wiatr wy\n\nSystem: ⚠️ Model nie odpowiedział" in _chat_text(game)
    assert game.chat_display.tag_ranges("error_tag")
    assert game.chat_display.tag_cget("error_tag", "foreground") == "#dc3545"
