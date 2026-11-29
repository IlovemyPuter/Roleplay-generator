"""Wspólne pomocnicze klasy dla testów okna gry, rzutu kością i komunikatów o błędach."""
import sys
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

PROJECT_DIR = Path(__file__).resolve().parent.parent / "Projekt RPG"
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import main
from turning_point import Condition, TurningPoint


COMPANION = {
    "name": "Lyra",
    "role_and_background": "Zwiadowczyni z Północy",
    "personality": "Ostrożna i lojalna",
    "conversation_style": "Zwięzły, konkretny",
    "knowledge_and_limits": "Zna szlaki górskie",
    "example_dialogue": "Gracz: Cześć\nLyra: Cicho.",
}

PLAYER = {
    "name": "Kael",
    "role_and_background": "Wędrowny alchemik",
    "personality": "Ciekawski",
}


class FakeText:
    """Minimalna atrapa widgetu Text/ScrolledText – pozwala testować czat bez okna (bez DISPLAY)."""

    def __init__(self):
        self.content = ""
        self.segments: list[tuple[str, tuple]] = []  # (tekst, tagi)
        self.state = tk.NORMAL
        self.deleted: list[tuple] = []

    def config(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]

    configure = config

    def insert(self, index, text, *tags):
        # prawdziwy Text w stanie DISABLED ignoruje insert – atrapa to wymusza
        assert self.state == tk.NORMAL, "insert na widgecie w stanie DISABLED"
        self.content += text
        self.segments.append((text, tags))

    def get(self, start, end=None):
        if (start, end) == ("end-2c", "end-1c"):
            return self.content[-1:]
        return self.content

    def delete(self, start, end=None):
        self.deleted.append((start, end))

    def index(self, idx):
        return "1.0"

    def see(self, idx):
        pass

    def tag_config(self, *args, **kwargs):
        pass

    def tags_for(self, fragment: str) -> list[tuple]:
        """Zwraca tagi wszystkich fragmentów zawierających podany tekst."""
        return [tags for text, tags in self.segments if fragment in text]


def make_point(cond_type="rzut", value=12, status="oczekujacy", point_id=1, title="Test"):
    return TurningPoint(
        id=point_id,
        title=title,
        description="Opis",
        condition=Condition(type=cond_type, value=value),
        effect="Skutek",
        status=status,
    )


def make_game_app(turning_points=None, game_state=None):
    """Lekka instancja HybridGMRoleplayChatApp: prawdziwe metody, atrapy GUI (bez Tk i bez API)."""
    app = main.HybridGMRoleplayChatApp.__new__(main.HybridGMRoleplayChatApp)
    app.root = MagicMock()
    app.chat_display = FakeText()
    app.character = dict(COMPANION)
    app.player_character = dict(PLAYER)
    app.system_instruction = "Instrukcja systemowa GM"
    app.clean_chat_history = []
    app.turning_points = list(turning_points or [])
    app.game_state = dict(game_state) if game_state is not None else {"tura": 0, "ostatni_rzut": None}
    app.npcs = []
    app.has_unsaved_changes = False
    app.llm_chat = None
    app.update_turning_points_ui = MagicMock()
    app.render_character_cards = MagicMock()
    return app


class FakeLLM:
    """Atrapa dostawcy LLM używana przez funkcje z main/generate_*."""

    name = "FakeLLM"

    def __init__(self, responses=None, chat=None, model="fake-model"):
        self.model = model
        self._responses = list(responses or [])
        self.chat = chat if chat is not None else MagicMock()
        self.calls: list[tuple] = []
        self.start_chat_calls: list[tuple] = []

    def generate_text(self, contents, **kwargs):
        self.calls.append((contents, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def start_chat(self, system_instruction, **kwargs):
        self.start_chat_calls.append((system_instruction, kwargs))
        return self.chat


def failing_stream(*chunks, error):
    """Generator, który oddaje fragmenty tekstu, a potem zgłasza błąd (przerwany strumień)."""
    def _gen():
        for chunk in chunks:
            yield chunk
        raise error
    return _gen()


def walk_widgets(widget):
    """Iteruje po całym drzewie widgetów Tk (łącznie z podanym korzeniem)."""
    yield widget
    for child in widget.winfo_children():
        yield from walk_widgets(child)


def find_by_text(root, text):
    """Zwraca widgety, których opcja 'text' jest równa podanemu napisowi."""
    found = []
    for w in walk_widgets(root):
        try:
            if str(w.cget("text")) == text:
                found.append(w)
        except tk.TclError:
            continue
    return found


def all_label_texts(root) -> list[str]:
    texts = []
    for w in walk_widgets(root):
        try:
            value = str(w.cget("text"))
        except tk.TclError:
            continue
        if value:
            texts.append(value)
    return texts
