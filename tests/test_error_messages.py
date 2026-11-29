"""Testy komunikatów o błędach pokazywanych graczowi w oknie gry:
zły JSON z LLM, przekroczony limit API, brak odpowiedzi modelu (timeout), błędy zapisu/wczytania."""
import json
import sys
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

import generate_plot as generate_plot_module
import llm_client
import main
import config
from character import Character
from config import Config
from error_handler import build_user_error_message, classify_api_error, format_retry_time
from llm_client import LLMConfigError, LLMError
from helpers import FakeLLM, FakeText, failing_stream, make_game_app, make_point


def _validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        Character.model_validate_json("to nie jest json")
    return exc_info.value


def _json_decode_error() -> json.JSONDecodeError:
    return json.JSONDecodeError("Expecting value", "", 0)


# ===========================================================================
# 1. error_handler: rozpoznawanie rodzaju błędu i treść komunikatu
# ===========================================================================

@pytest.mark.parametrize(
    "text, expected",
    [
        ("429 RESOURCE_EXHAUSTED. Please retry in 17.3s.", "18s"),
        ("Quota exceeded, retry in 2s", "2s"),
        ("retry in 16h56m40s", "16h56m40s"),
        ("retry in 5m3s.", "5m3s"),
        ("{'retryDelay': '34s'}", "34s"),
        ("429 bez informacji o czasie", "nieznany czas"),
        ("", "nieznany czas"),
    ],
)
def test_format_retry_time(text, expected):
    assert format_retry_time(text) == expected


@pytest.mark.parametrize(
    "error, expected",
    [
        # limit zapytań
        (RuntimeError("429 Too Many Requests"), "limit"),
        (RuntimeError("RESOURCE_EXHAUSTED: quota"), "limit"),
        (LLMError("HTTP 429 temporary issue"), "limit"),
        # zły JSON / niepoprawny format odpowiedzi
        (_json_decode_error(), "json"),
        (_validation_error(), "json"),
        (RuntimeError("Model returned invalid JSON"), "json"),
        (Exception("Brak poprawnego zarysu fabuły po 3 próbach."), "json"),
        # klucz API
        (RuntimeError("401 Unauthorized"), "klucz"),
        (RuntimeError("400 INVALID_ARGUMENT: API key not valid"), "klucz"),
        (RuntimeError("API_KEY_INVALID"), "klucz"),
        # przeciążenie
        (RuntimeError("503 UNAVAILABLE: The model is overloaded"), "przeciazenie"),
        # brak odpowiedzi modelu (timeout)
        (RuntimeError("504 DEADLINE_EXCEEDED"), "timeout"),
        (RuntimeError("Request timed out."), "timeout"),
        (RuntimeError("Connection timeout after 60s"), "timeout"),
        (TimeoutError("timed out"), "timeout"),
        # inne
        (RuntimeError("Coś zupełnie innego"), "inny"),
        (Exception(""), "inny"),
    ],
)
def test_classify_api_error(error, expected):
    assert classify_api_error(error) == expected


def test_limit_has_priority_over_other_keywords():
    assert classify_api_error(RuntimeError("429 RESOURCE_EXHAUSTED while parsing JSON")) == "limit"


def test_limit_message_shows_retry_time_and_reassures_player():
    msg = build_user_error_message(RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 17s."))
    assert "429" in msg
    assert "Limit odnowi się za: 17s" in msg
    assert "Gra nie została przerwana" in msg


def test_limit_message_without_retry_hint_still_readable():
    msg = build_user_error_message(RuntimeError("429 Too Many Requests"))
    assert "nieznany czas" in msg


@pytest.mark.parametrize("error", [_json_decode_error(), _validation_error()], ids=["JSONDecodeError", "ValidationError"])
def test_bad_json_message(error):
    msg = build_user_error_message(error)
    assert "błąd JSON" in msg
    assert "Gra nie została przerwana" in msg


def test_bad_json_message_truncates_long_details_and_flattens_newlines():
    msg = build_user_error_message(RuntimeError("JSON error\n" + "x" * 500))
    details_line = next(line for line in msg.splitlines() if line.startswith("• Szczegóły:"))
    assert "…" in details_line
    assert len(details_line) < 260
    assert "\n" not in details_line


def test_invalid_key_message_explains_how_to_fix():
    msg = build_user_error_message(RuntimeError("401 UNAUTHENTICATED"))
    assert "klucz API" in msg and "GEMINI_API_KEY" in msg


def test_overload_message():
    assert "503" in build_user_error_message(RuntimeError("503 UNAVAILABLE"))


@pytest.mark.parametrize("text", ["504 DEADLINE_EXCEEDED", "Request timed out."])
def test_timeout_message_says_model_did_not_answer(text):
    msg = build_user_error_message(RuntimeError(text))
    assert "nie odpowiedział" in msg
    assert "spróbuj wysłać wiadomość ponownie" in msg


def test_unknown_error_message_contains_original_error():
    msg = build_user_error_message(RuntimeError("dziwny błąd 123"))
    assert "dziwny błąd 123" in msg


def test_user_message_from_exception_has_priority_and_is_stripped():
    err = LLMError("szczegóły techniczne 429", user_message="  ❌ Własny komunikat  ")
    assert build_user_error_message(err) == "❌ Własny komunikat"


def test_blank_user_message_falls_back_to_classification():
    err = LLMError("429 RESOURCE_EXHAUSTED", user_message="   ")
    assert "Wyczerpano limit" in build_user_error_message(err)


# ===========================================================================
# 2. Timeout / brak odpowiedzi na poziomie klienta LLM i konfiguracji
# ===========================================================================

def _fake_openai_module():
    """Atrapa modułu openai z tą samą hierarchią wyjątków co prawdziwy (Timeout dziedziczy po Connection)."""
    class APIConnectionError(Exception):
        pass

    class APITimeoutError(APIConnectionError):
        def __init__(self, message="Request timed out."):
            super().__init__(message)

    class BadRequestError(Exception):
        pass

    return SimpleNamespace(
        APIConnectionError=APIConnectionError,
        APITimeoutError=APITimeoutError,
        BadRequestError=BadRequestError,
    )


@pytest.fixture
def fake_openai(monkeypatch):
    module = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", module)
    return module


def _openai_provider(client, name="Ollama", base_url="http://localhost:11434/v1"):
    return llm_client.OpenAICompatibleProvider(name, "llama3.2", base_url, "ollama", client=client)


def test_timeout_during_stream_is_reported_as_model_not_responding(fake_openai):
    client = MagicMock()
    client.chat.completions.create.side_effect = fake_openai.APITimeoutError()
    session = _openai_provider(client).start_chat("Jesteś MG.")

    with pytest.raises(Exception) as exc_info:
        list(session.send_message_stream("Rozglądam się."))

    assert classify_api_error(exc_info.value) == "timeout"
    assert "nie odpowiedział" in build_user_error_message(exc_info.value)
    # nieudana tura nie może zostać zapisana w historii rozmowy
    assert session._history == []


def test_connection_error_gets_ready_made_player_message(fake_openai):
    client = MagicMock()
    client.chat.completions.create.side_effect = fake_openai.APIConnectionError("connection refused")
    session = _openai_provider(client).start_chat("Jesteś MG.")

    with pytest.raises(LLMError) as exc_info:
        list(session.send_message_stream("Hej"))

    message = build_user_error_message(exc_info.value)
    assert "Nie można połączyć się z Ollama" in message
    assert "http://localhost:11434/v1" in message


def test_generate_text_passes_timeout_in_seconds(fake_openai):
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
    )
    provider = _openai_provider(client)

    provider.generate_text("ping", timeout_ms=45_000)
    assert client.chat.completions.create.call_args.kwargs["timeout"] == 45.0

    provider.generate_text("ping")
    assert "timeout" not in client.chat.completions.create.call_args.kwargs


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: False)
    for name in ("LLM_PROVIDER", "LLM_TIMEOUT_MS", "GEMINI_API_KEY", "OLLAMA_MODEL", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_timeout_config_defaults_and_overrides(clean_env):
    assert config.load_config().timeout_ms is None

    clean_env.setenv("LLM_PROVIDER", "ollama")
    assert config.load_config().timeout_ms == config.DEFAULT_OLLAMA_TIMEOUT_MS  # lokalny model dostaje dłuższy timeout

    clean_env.setenv("LLM_TIMEOUT_MS", "12345")
    assert config.load_config().timeout_ms == 12345

    clean_env.setenv("LLM_TIMEOUT_MS", "nie-liczba")
    assert config.load_config().timeout_ms == config.DEFAULT_OLLAMA_TIMEOUT_MS


@pytest.mark.parametrize("configured, expected", [(None, 60_000), (1234, 1234)])
def test_plot_request_uses_configured_timeout(monkeypatch, configured, expected):
    monkeypatch.setattr(generate_plot_module, "load_config", lambda: Config(timeout_ms=configured))
    provider = FakeLLM([_valid_plot_json()])

    generate_plot_module.generate_plot("Średniowieczne miasto", [{"name": "Lyra"}], provider=provider)

    assert provider.calls[0][1]["timeout_ms"] == expected


def test_timeout_from_provider_is_not_swallowed_by_plot_generation(monkeypatch):
    monkeypatch.setattr(generate_plot_module, "load_config", lambda: Config())
    provider = FakeLLM([RuntimeError("Request timed out.")])

    with pytest.raises(RuntimeError, match="timed out"):
        generate_plot_module.generate_plot("Miasto", [{"name": "Lyra"}], provider=provider)


def test_verify_credentials_reports_timeout(monkeypatch):
    fake = FakeLLM([TimeoutError("Request timed out.")], model="llama3.2")
    monkeypatch.setattr(llm_client, "create_provider", lambda cfg: fake)

    ok, msg = main.verify_llm_credentials("", "llama3.2", provider_name="ollama")

    assert ok is False
    assert "timed out" in msg


def test_verify_credentials_uses_user_message_of_config_error(monkeypatch):
    def _raise(cfg):
        raise LLMConfigError("brak klucza", user_message="❌ Brak OPENROUTER_API_KEY")

    monkeypatch.setattr(llm_client, "create_provider", _raise)

    ok, msg = main.verify_llm_credentials("sk-test", "openrouter/auto", provider_name="openrouter")

    assert (ok, msg) == (False, "❌ Brak OPENROUTER_API_KEY")


# ===========================================================================
# 3. Zły JSON od LLM przy generowaniu fabuły (retry + komunikat końcowy)
# ===========================================================================

def _plot_points(**overrides):
    points = [
        {
            "id": i,
            "title": f"Punkt {i}",
            "description": "Opis",
            "condition": {"type": "tura", "value": i},
            "effect": "Skutek",
            "status": "oczekujacy",
        }
        for i in range(1, 6)
    ]
    for key, value in overrides.items():
        index = int(key.removeprefix("p")) - 1
        points[index].update(value)
    return points


def _valid_plot_json(**overrides) -> str:
    return json.dumps(_plot_points(**overrides), ensure_ascii=False)


@pytest.fixture
def plot_env(monkeypatch):
    monkeypatch.setattr(generate_plot_module, "load_config", lambda: Config())


BAD_PLOT_RESPONSES = {
    "pusty_tekst": "",
    "nie_json": "oto fabuła: (...)",
    "blok_markdown": "```json\n" + json.dumps(_plot_points()) + "\n```",
    "pusta_lista": "[]",
    "obiekt_zamiast_listy": '{"points": []}',
    "cztery_punkty": json.dumps(_plot_points()[:4]),
    "zdublowane_id": _valid_plot_json(p5={"id": 1}),
    "float_w_warunku": _valid_plot_json(p2={"condition": {"type": "rzut", "value": 3.5}}),
    "zly_status": _valid_plot_json(p1={"status": "w_trakcie"}),
    "dodatkowe_pole": _valid_plot_json(p1={"bonus": "x"}),
}


@pytest.mark.parametrize("bad", BAD_PLOT_RESPONSES.values(), ids=BAD_PLOT_RESPONSES.keys())
def test_plot_generation_fails_after_three_bad_json_attempts(plot_env, bad):
    provider = FakeLLM([bad, bad, bad])

    with pytest.raises(Exception) as exc_info:
        generate_plot_module.generate_plot("Miasto", [{"name": "Lyra"}], provider=provider)

    assert "Brak poprawnego zarysu fabuły po 3 próbach" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, ValidationError)
    assert len(provider.calls) == 3
    # ten wyjątek ma zostać pokazany graczowi jako błąd JSON
    assert classify_api_error(exc_info.value) == "json"
    assert "błąd JSON" in build_user_error_message(exc_info.value)


def test_plot_generation_recovers_after_bad_json_and_sends_feedback(plot_env):
    provider = FakeLLM(["nie json", _valid_plot_json()])

    outline = generate_plot_module.generate_plot("Miasto", [{"name": "Lyra"}], provider=provider)

    assert len(outline.root) == 5
    assert len(provider.calls) == 2
    retry_request = json.loads(provider.calls[1][0])
    assert retry_request["previous_response"] == "nie json"
    assert retry_request["validation_errors"]
    assert {"field", "error"} <= set(retry_request["validation_errors"][0])


def test_plot_points_are_forced_to_pending_even_if_model_returns_executed(plot_env):
    provider = FakeLLM([_valid_plot_json(p1={"status": "wykonany"})])

    outline = generate_plot_module.generate_plot("Miasto", [{"name": "Lyra"}], provider=provider)

    assert all(point.status == "oczekujacy" for point in outline.root)


@pytest.mark.parametrize("setting, characters", [("", [{"name": "x"}]), ("   ", [{"name": "x"}]), ("Miasto", []), ("Miasto", [{}])])
def test_plot_generation_rejects_empty_input_before_calling_llm(plot_env, setting, characters):
    provider = FakeLLM([])
    with pytest.raises(ValueError):
        generate_plot_module.generate_plot(setting, characters, provider=provider)
    assert provider.calls == []


# ===========================================================================
# 4. Wyświetlanie błędów w oknie gry (czat)
# ===========================================================================

def test_error_message_is_written_with_error_tag_and_chat_stays_readonly():
    app = make_game_app()

    app.append_message("System", "⚠️ Coś poszło nie tak", "error_tag")

    assert app.chat_display.segments == [("System: ⚠️ Coś poszło nie tak\n\n", ("error_tag",))]
    assert app.chat_display.state == tk.DISABLED


def test_regular_message_uses_sender_tag_only_for_the_name():
    app = make_game_app()

    app.append_message("System", "Witaj", "system_tag")

    assert app.chat_display.segments == [("System: ", ("system_tag",)), ("Witaj\n\n", ())]
    assert app.chat_display.state == tk.DISABLED


def test_show_system_error_starts_on_new_line_after_interrupted_text():
    app = make_game_app()
    app.chat_display.content = "Mistrz Gry & Świat: Wiatr wy"  # strumień przerwany w pół zdania

    app.show_system_error("Błąd")

    assert app.chat_display.content == "Mistrz Gry & Świat: Wiatr wy\n\nSystem: Błąd\n\n"


@pytest.mark.parametrize("existing", ["", "Poprzednia wiadomość\n\n"])
def test_show_system_error_adds_no_extra_blank_lines(existing):
    app = make_game_app()
    app.chat_display.content = existing

    app.show_system_error("Błąd")

    assert app.chat_display.content == existing + "System: Błąd\n\n"


@pytest.mark.parametrize(
    "error, expected_snippet",
    [
        (_validation_error(), "błąd JSON"),
        (_json_decode_error(), "błąd JSON"),
        (RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 17s"), "Limit odnowi się za: 17s"),
        (RuntimeError("504 DEADLINE_EXCEEDED"), "nie odpowiedział"),
        (RuntimeError("Request timed out."), "nie odpowiedział"),
        (LLMError("x", user_message="❌ Komunikat gotowy dla gracza"), "❌ Komunikat gotowy dla gracza"),
    ],
)
def test_handle_llm_error_shows_readable_message_in_red(error, expected_snippet):
    app = make_game_app()

    app.handle_llm_error(error)

    assert expected_snippet in app.chat_display.content
    assert app.chat_display.content.startswith("System: ")
    assert all(tags == ("error_tag",) for _, tags in app.chat_display.segments)
    assert "Traceback" not in app.chat_display.content


# ---------------------------------------------------------------------------
# Błędy podczas tury gracza (simulate_llm_response)
# ---------------------------------------------------------------------------

@pytest.fixture
def no_resend(monkeypatch):
    """Okno 'czy wysłać ponownie?' – odpowiedź 'Nie'."""
    ask = MagicMock(return_value=False)
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)
    return ask


def _turn_app(send_effect, game_state=None):
    app = make_game_app([make_point("rzut", 12)], game_state or {"tura": 2, "ostatni_rzut": 9, "rzut_wykonany": True})
    app.clean_chat_history = [{"sender": "Mistrz Gry & Świat", "text": "Stoisz przed bramą."}]
    app.llm_chat = MagicMock()
    app.llm_chat.send_message_stream.side_effect = send_effect
    app._stream_start_index = "1.0"
    return app


@pytest.mark.parametrize(
    "error, expected_snippet",
    [
        (_validation_error(), "błąd JSON"),
        (_json_decode_error(), "błąd JSON"),
        (RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 30s"), "Limit odnowi się za: 30s"),
        (RuntimeError("504 DEADLINE_EXCEEDED"), "nie odpowiedział"),
        (RuntimeError("Request timed out."), "nie odpowiedział"),
        (RuntimeError("503 UNAVAILABLE"), "503"),
    ],
)
def test_turn_error_is_shown_history_rolled_back_and_resend_offered(no_resend, error, expected_snippet):
    app = _turn_app(error)

    app.simulate_llm_response("Otwieram bramę.")

    assert expected_snippet in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for(expected_snippet)
    # wiadomość gracza nie zostaje w historii, historia GM-a bez zmian
    assert app.clean_chat_history == [{"sender": "Mistrz Gry & Świat", "text": "Stoisz przed bramą."}]
    no_resend.assert_called_once()
    assert no_resend.call_args.args[0] == "Błąd komunikacji z AI"


def test_turn_error_keeps_dice_roll_so_resend_uses_same_result(no_resend):
    app = _turn_app(RuntimeError("504 DEADLINE_EXCEEDED"))

    app.simulate_llm_response("Otwieram bramę.")

    assert app.game_state["ostatni_rzut"] == 9
    assert app.game_state["rzut_wykonany"] is True
    assert app.game_state["tura"] == 2  # tura nie rośnie po nieudanej odpowiedzi


def test_error_in_the_middle_of_stream_discards_partial_answer(no_resend):
    stream = failing_stream("Wiatr wy", error=RuntimeError("Request timed out."))
    app = _turn_app([stream])

    app.simulate_llm_response("Idę dalej.")

    assert "nie odpowiedział" in app.chat_display.content
    assert app.chat_display.deleted, "niedokończony nagłówek/tekst odpowiedzi powinien zostać usunięty z okna"
    assert [m["text"] for m in app.clean_chat_history] == ["Stoisz przed bramą."]
    assert app.game_state["tura"] == 2


def test_player_can_resend_after_error_and_it_succeeds(monkeypatch):
    ask = MagicMock(return_value=True)
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)
    app = _turn_app([RuntimeError("503 UNAVAILABLE"), iter(["OK"])])
    app.safe_stream_and_parse = MagicMock(return_value=True)

    app.simulate_llm_response("Otwieram bramę.")

    assert app.llm_chat.send_message_stream.call_count == 2
    ask.assert_called_once()
    app.safe_stream_and_parse.assert_called_once()


def test_resend_prompt_repeats_until_player_declines(monkeypatch):
    ask = MagicMock(side_effect=[True, False])
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)
    app = _turn_app(RuntimeError("429 RESOURCE_EXHAUSTED"))

    app.simulate_llm_response("Otwieram bramę.")

    assert app.llm_chat.send_message_stream.call_count == 2
    assert ask.call_count == 2
    assert app.chat_display.content.count("Wyczerpano limit zapytań") == 2
    assert [m["sender"] for m in app.clean_chat_history] == ["Mistrz Gry & Świat"]


@pytest.mark.parametrize("chunks", [[], [""], ["", ""]], ids=["brak_fragmentow", "pusty_fragment", "puste_fragmenty"])
def test_empty_model_answer_shows_error_and_does_not_advance_turn(no_resend, chunks):
    app = _turn_app([iter(chunks)])

    app.simulate_llm_response("Otwieram bramę.")

    assert "Model nie zwrócił żadnej odpowiedzi" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("Model nie zwrócił żadnej odpowiedzi")
    assert app.game_state["tura"] == 2
    assert app.game_state["ostatni_rzut"] == 9
    assert [m["text"] for m in app.clean_chat_history] == ["Stoisz przed bramą."]
    no_resend.assert_called_once()


def test_missing_chat_session_shows_error_without_calling_api():
    app = make_game_app()
    app.llm_chat = None

    app.simulate_llm_response("Cześć")

    assert "Brak aktywnego połączenia" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("Brak aktywnego połączenia")
    assert app.clean_chat_history == []


# ---------------------------------------------------------------------------
# Start nowej przygody: zły JSON fabuły i nieudane wprowadzenie
# ---------------------------------------------------------------------------

def _init_app(monkeypatch, llm):
    monkeypatch.setattr(main, "llm", llm)
    app = make_game_app()
    app.start_adventure = MagicMock()
    app.return_to_menu = MagicMock()
    return app


def test_init_without_provider_shows_configuration_error(monkeypatch):
    app = _init_app(monkeypatch, None)

    app.init_llm_chat()

    assert "Dostawca LLM nie został zainicjalizowany" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("Dostawca LLM")
    assert app.llm_chat is None
    app.start_adventure.assert_not_called()


def test_bad_json_plot_shows_error_and_player_can_continue_without_turning_points(monkeypatch):
    llm = FakeLLM()
    app = _init_app(monkeypatch, llm)
    monkeypatch.setattr(main, "generate_plot", MagicMock(side_effect=Exception("Brak poprawnego zarysu fabuły po 3 próbach.")))
    ask = MagicMock(return_value=True)
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)

    app.init_llm_chat()

    assert "błąd JSON" in app.chat_display.content
    assert "Przygoda rusza bez punktów zwrotnych" in app.chat_display.content
    assert app.turning_points == []
    assert ask.call_args.args[0] == "Błąd generowania fabuły"
    app.return_to_menu.assert_not_called()
    assert len(llm.start_chat_calls) == 1
    app.start_adventure.assert_called_once()


def test_bad_json_plot_player_can_return_to_menu(monkeypatch):
    llm = FakeLLM()
    app = _init_app(monkeypatch, llm)
    monkeypatch.setattr(main, "generate_plot", MagicMock(side_effect=_validation_error()))
    monkeypatch.setattr("tkinter.messagebox.askyesno", MagicMock(return_value=False))

    app.init_llm_chat()

    app.return_to_menu.assert_called_once()
    assert llm.start_chat_calls == []
    app.start_adventure.assert_not_called()


def test_api_limit_while_generating_plot_shows_limit_message(monkeypatch):
    app = _init_app(monkeypatch, FakeLLM())
    monkeypatch.setattr(main, "generate_plot", MagicMock(side_effect=RuntimeError("429 RESOURCE_EXHAUSTED. retry in 20s")))
    monkeypatch.setattr("tkinter.messagebox.askyesno", MagicMock(return_value=False))

    app.init_llm_chat()

    assert "Limit odnowi się za: 20s" in app.chat_display.content


def test_start_adventure_retries_three_times_then_asks_player(monkeypatch):
    chat = MagicMock()
    chat.send_message_stream.side_effect = RuntimeError("503 UNAVAILABLE: temporary overload")
    llm = FakeLLM(chat=chat)
    app = _init_app(monkeypatch, llm)
    app.start_adventure = main.HybridGMRoleplayChatApp.start_adventure.__get__(app)
    app.llm_chat = chat
    ask = MagicMock(return_value=False)
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)

    app.start_adventure()

    assert chat.send_message_stream.call_count == 3
    ask.assert_called_once()
    assert ask.call_args.args[0] == "Błąd inicjalizacji przygody"
    assert "503 UNAVAILABLE" in ask.call_args.args[1]
    assert "przerwana przez użytkownika" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("przerwana przez użytkownika")
    assert app.clean_chat_history == []


def test_start_adventure_succeeds_on_third_attempt_without_bothering_player(monkeypatch):
    chat = MagicMock()
    chat.send_message_stream.side_effect = [
        RuntimeError("503 UNAVAILABLE"),
        RuntimeError("504 DEADLINE_EXCEEDED"),
        iter(["Witaj, wędrowcze."]),
    ]
    llm = FakeLLM(chat=chat)
    app = _init_app(monkeypatch, llm)
    app.start_adventure = main.HybridGMRoleplayChatApp.start_adventure.__get__(app)
    app.llm_chat = chat
    ask = MagicMock()
    monkeypatch.setattr("tkinter.messagebox.askyesno", ask)

    app.start_adventure()

    assert chat.send_message_stream.call_count == 3
    ask.assert_not_called()
    assert [m["text"] for m in app.clean_chat_history] == ["Witaj, wędrowcze."]
    assert "error_tag" not in [t for _, tags in app.chat_display.segments for t in tags]
    # po każdej nieudanej próbie sesja czatu jest tworzona od nowa (bez „zatrutej" historii)
    assert len(llm.start_chat_calls) == 2


# ===========================================================================
# 5. Błędy zapisu i wczytania gry pokazywane graczowi
# ===========================================================================

def test_save_failure_is_shown_as_error_and_changes_stay_unsaved(monkeypatch):
    monkeypatch.setattr(main, "save_game", lambda **kwargs: (False, "Dysk pełny lub brak uprawnień"))
    app = make_game_app()
    app.has_unsaved_changes = True

    app.handle_save()

    assert "Błąd podczas zapisu gry: Dysk pełny lub brak uprawnień" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("Błąd podczas zapisu gry")
    assert app.has_unsaved_changes is True


def test_back_with_failed_save_keeps_player_in_game_and_explains_why(monkeypatch):
    monkeypatch.setattr(main, "save_game", lambda **kwargs: (False, "Brak uprawnień"))
    monkeypatch.setattr("tkinter.messagebox.askyesnocancel", lambda *a, **k: True)
    app = make_game_app()
    app.has_unsaved_changes = True
    app.return_to_menu = MagicMock()

    app.handle_back()

    app.return_to_menu.assert_not_called()
    assert "Brak uprawnień" in app.chat_display.content



def test_back_save_includes_player_character(monkeypatch):
    captured = {}

    def fake_save(**kwargs):
        captured.update(kwargs)
        return True, "plik.json"

    monkeypatch.setattr(main, "save_game", fake_save)
    monkeypatch.setattr("tkinter.messagebox.askyesnocancel", lambda *a, **k: True)
    app = make_game_app()
    app.has_unsaved_changes = True
    app.return_to_menu = MagicMock()

    app.handle_back()

    assert captured.get("player_character") == app.player_character
    app.return_to_menu.assert_called_once()



def test_load_failure_is_shown_to_player_in_game_window(monkeypatch):
    monkeypatch.setattr(main, "load_game", lambda parent_window=None: (False, "Błąd podczas odczytu pliku: zepsuty JSON"))
    app = make_game_app()

    app.handle_load_in_game()

    assert "zepsuty JSON" in app.chat_display.content
    assert ("error_tag",) in app.chat_display.tags_for("zepsuty JSON")


def test_cancelled_load_shows_nothing_and_keeps_state(monkeypatch):
    monkeypatch.setattr(main, "load_game", lambda parent_window=None: (False, "Anulowano wybór pliku."))
    app = make_game_app(game_state={"tura": 4, "ostatni_rzut": 11})

    app.handle_load_in_game()

    assert app.chat_display.content == ""
    assert app.game_state == {"tura": 4, "ostatni_rzut": 11}
