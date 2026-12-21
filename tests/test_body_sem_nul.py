"""A NUL byte in a request body never reaches the store (PostgreSQL text rejects it with a 500)."""
from logica_mind.web.server import _sem_nul


def test_nul_is_dropped_from_every_string_in_the_body():
    body = {"content": "lembrar\x00 isto", "tags": ["a\x00", "b"], "meta": {"origem\x00": "voz\x00"}, "n": 3, "ok": True, "nada": None}
    assert _sem_nul(body) == {"content": "lembrar isto", "tags": ["a", "b"], "meta": {"origem": "voz"}, "n": 3, "ok": True, "nada": None}


def test_text_without_nul_is_kept_as_written():
    body = {"content": "Reunião às 15h — sala 2", "lista": [1, 2.5, "três"]}
    assert _sem_nul(body) == body
