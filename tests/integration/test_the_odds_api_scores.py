"""Resultados de The Odds API (`/scores`): estructura de la documentación, NO VERIFICADA con una
respuesta real (ADR 012). Datos inventados para tests."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tipster.errors import ProviderResponseError
from tipster.providers.budget import CreditBudget
from tipster.providers.http import HttpClient, HttpPolicy
from tipster.providers.the_odds_api.client import TheOddsApiProvider

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)
PAYLOAD = [
    {
        "id": "a1", "sport_key": "soccer_epl", "completed": True,
        "home_team": "Local Prueba FC", "away_team": "Visitante Prueba CF",
        "scores": [
            {"name": "Local Prueba FC", "score": "2"},
            {"name": "Visitante Prueba CF", "score": "1"},
        ],
    },
    {
        "id": "a2", "sport_key": "soccer_epl", "completed": False,
        "home_team": "Ciudad Ficticia CF", "away_team": "Atlético Inventado", "scores": None,
    },
    {
        "id": "a3", "sport_key": "soccer_epl", "completed": True,
        "home_team": "Equipo Uno", "away_team": "Equipo Dos",
        "scores": [{"name": "Equipo Dos", "score": "0"}, {"name": "Equipo Uno", "score": "0"}],
    },
]  # fmt: skip


def _provider(payload: object, calls: list[httpx.Request]) -> TheOddsApiProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        headers = {"x-requests-last": "2", "x-requests-remaining": "480", "x-requests-used": "20"}
        return httpx.Response(200, content=json.dumps(payload).encode(), headers=headers)

    http = HttpClient(
        provider="the_odds_api",
        base_url="https://api.the-odds-api.com",
        secret_params={"apiKey": "clave-de-prueba"},  # gitleaks:allow (clave falsa de test)
        policy=HttpPolicy(min_interval_s=0),
        budget=CreditBudget(30),
        cache=None,
        cache_ttl=timedelta(0),
        raw_dir=None,
        clock=lambda: NOW,
        transport=httpx.MockTransport(handler),
    )
    return TheOddsApiProvider(http)


def test_parsea_resultados_completados_y_pendientes() -> None:
    calls: list[httpx.Request] = []
    batch = _provider(PAYLOAD, calls).fetch_scores("premier", days_from=1)
    by_id = {s.external_id: s for s in batch.scores}
    assert (by_id["a1"].completed, by_id["a1"].home_goals, by_id["a1"].away_goals) == (True, 2, 1)
    assert (by_id["a2"].completed, by_id["a2"].home_goals) == (False, None)
    # los marcadores se asignan por nombre de equipo, no por el orden de la lista
    assert (by_id["a3"].home_goals, by_id["a3"].away_goals) == (0, 0)
    assert calls[0].url.path == "/v4/sports/soccer_epl/scores"
    assert calls[0].url.params["daysFrom"] == "1"
    assert batch.request.cost == 2


def test_un_partido_completado_sin_marcador_valido_es_un_error() -> None:
    bad = [{**PAYLOAD[0], "scores": [{"name": "Local Prueba FC", "score": "2"}]}]
    with pytest.raises(ProviderResponseError, match="marcador"):
        _provider(bad, []).fetch_scores("premier", days_from=1)


def test_lineas_alternativas_de_un_partido() -> None:
    """Forma real del 23/12/2026: un solo evento con muchas líneas; solo interesa la de 2.5."""
    outcomes = [
        {"name": side, "price": price, "point": point}
        for point, over, under in ((2.25, 1.54, 2.49), (2.5, 1.75, 2.11), (2.75, 1.94, 1.89))
        for side, price in (("Over", over), ("Under", under))
    ]
    body = {
        "id": "abc",
        "sport_key": "soccer_spain_la_liga",
        "commence_time": "2027-01-02T13:00:00Z",
        "home_team": "Rayo Vallecano",
        "away_team": "Atlético Madrid",
        "bookmakers": [
            {
                "key": "pinnacle",
                "title": "Pinnacle",
                "markets": [
                    {
                        "key": "alternate_totals",
                        "last_update": "2026-12-23T08:12:58Z",
                        "outcomes": outcomes,
                    }
                ],
            }
        ],
    }
    calls: list[httpx.Request] = []
    provider = _provider(body, calls)
    batch = provider.fetch_alternate_odds("laliga", "abc", "ou_2.5", "pinnacle")
    assert batch is not None
    assert {q.selection: q.price for q in batch.quotes} == {"mas": 1.75, "menos": 2.11}
    assert batch.warnings == []
    assert batch.request.endpoint == "/v4/sports/soccer_spain_la_liga/events/abc/odds"
    # el 1X2 no tiene líneas: ni se pide
    assert provider.fetch_alternate_odds("laliga", "abc", "1x2", "pinnacle") is None
    assert len(calls) == 1 and calls[0].url.params["markets"] == "alternate_totals"
