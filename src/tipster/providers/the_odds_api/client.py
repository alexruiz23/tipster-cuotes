"""Proveedor The Odds API v4 detrás del protocolo OddsProvider (ADR 001)."""

import math

from pydantic import ValidationError

from tipster.domain.bookmakers import get_bookmaker
from tipster.domain.competitions import THE_ODDS_API, get_competition
from tipster.errors import ProviderResponseError
from tipster.providers.base import (
    CompetitionListing,
    MatchScore,
    OddsBatch,
    OddsRequest,
    ProviderCompetition,
    ScoreBatch,
)
from tipster.providers.http import JsonFetcher
from tipster.providers.the_odds_api.mapping import MARKETS, MappedBatch, map_events
from tipster.providers.the_odds_api.schemas import EVENTS, SCORES, SPORTS

BASE_URL = "https://api.the-odds-api.com"  # documentación v4 [B]
SPORTS_ENDPOINT = "/v4/sports"  # gratis, no gasta créditos [B]


def estimate_odds_cost(markets: int, bookmakers: int) -> int:
    """Coste de /odds: mercados × grupos de 10 casas (documentación, nivel B)."""
    return markets * math.ceil(bookmakers / 10)


class TheOddsApiProvider:
    name = THE_ODDS_API

    def __init__(self, fetcher: JsonFetcher) -> None:
        self._fetcher = fetcher

    def list_competitions(self) -> CompetitionListing:
        result = self._fetcher.get_json(SPORTS_ENDPOINT, {}, estimated_cost=0)
        try:
            sports = SPORTS.validate_python(result.data)
        except ValidationError as exc:
            raise ProviderResponseError(
                f"{self.name}: respuesta de /v4/sports con formato inesperado", result.record
            ) from exc
        return CompetitionListing(
            competitions=[
                ProviderCompetition(provider_key=s.key, title=s.title, active=s.active)
                for s in sports
            ],
            request=result.record,
        )

    def fetch_odds(self, request: OddsRequest) -> OddsBatch:
        sport_key = get_competition(request.competition_id).provider_keys[self.name]
        bookmaker_keys = sorted(
            get_bookmaker(b).provider_keys[self.name] for b in request.bookmaker_ids
        )
        market_keys = [MARKETS[m].provider_key for m in request.market_ids]
        params = {
            "bookmakers": ",".join(bookmaker_keys),  # tiene prioridad sobre regions [B]
            "markets": ",".join(dict.fromkeys(market_keys)),
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        result = self._fetcher.get_json(
            f"/v4/sports/{sport_key}/odds",
            params,
            estimated_cost=estimate_odds_cost(len(set(market_keys)), len(bookmaker_keys)),
        )
        try:
            events = EVENTS.validate_python(result.data)
        except ValidationError as exc:
            raise ProviderResponseError(
                f"{self.name}: respuesta de cuotas con formato inesperado", result.record
            ) from exc
        mapped: MappedBatch = map_events(
            events,
            competition_id=request.competition_id,
            market_ids=request.market_ids,
            captured_at=result.captured_at,
            source=self._fetcher.source,
        )
        return OddsBatch(
            competition_id=request.competition_id,
            events=mapped.events,
            external_ids=mapped.external_ids,
            quotes=mapped.quotes,
            request=result.record,
            warnings=mapped.warnings,
        )

    def fetch_alternate_odds(
        self, competition_id: str, external_event_id: str, market_id: str, bookmaker_id: str
    ) -> OddsBatch | None:
        """Líneas alternativas de un partido; None si el mercado no las tiene (p. ej. 1X2).

        `/odds` solo trae la línea principal de cada casa: si Pinnacle la mueve de 2.5 a 2.75, la
        de 2.5 solo está aquí. 1 crédito por partido (comprobado el 23/12/2026)."""
        alternate_key = MARKETS[market_id].alternate_key
        if alternate_key is None:
            return None
        sport_key = get_competition(competition_id).provider_keys[self.name]
        result = self._fetcher.get_json(
            f"/v4/sports/{sport_key}/events/{external_event_id}/odds",
            {
                "bookmakers": get_bookmaker(bookmaker_id).provider_keys[self.name],
                "markets": alternate_key,
                "oddsFormat": "decimal",
                "dateFormat": "iso",
            },
            estimated_cost=1,
        )
        try:
            events = EVENTS.validate_python([result.data])  # este endpoint devuelve un solo evento
        except ValidationError as exc:
            raise ProviderResponseError(
                f"{self.name}: respuesta de líneas alternativas con formato inesperado",
                result.record,
            ) from exc
        mapped = map_events(
            events,
            competition_id=competition_id,
            market_ids=(market_id,),
            captured_at=result.captured_at,
            source=self._fetcher.source,
            alternate=True,
        )
        return OddsBatch(
            competition_id=competition_id,
            events=mapped.events,
            external_ids=mapped.external_ids,
            quotes=mapped.quotes,
            request=result.record,
            warnings=mapped.warnings,
        )

    def fetch_scores(self, competition_id: str, days_from: int = 1) -> ScoreBatch:
        """Resultados de los últimos `days_from` días. Coste según la documentación: 2 con
        `daysFrom` (nivel C, NO VERIFICADO con una llamada real)."""
        sport_key = get_competition(competition_id).provider_keys[self.name]
        result = self._fetcher.get_json(
            f"/v4/sports/{sport_key}/scores", {"daysFrom": str(days_from)}, estimated_cost=2
        )
        try:
            events = SCORES.validate_python(result.data)
        except ValidationError as exc:
            raise ProviderResponseError(
                f"{self.name}: respuesta de resultados con formato inesperado", result.record
            ) from exc
        scores = []
        for event in events:
            goals = {s.name: s.score for s in event.scores or []}
            home, away = goals.get(event.home_team), goals.get(event.away_team)
            valid = home is not None and away is not None and home.isdigit() and away.isdigit()
            if event.completed and not valid:
                raise ProviderResponseError(
                    f"{self.name}: partido {event.id} completado sin marcador válido", result.record
                )
            scores.append(
                MatchScore(
                    event.id,
                    event.completed,
                    int(home) if valid and home else None,
                    int(away) if valid and away else None,
                )
            )
        return ScoreBatch(scores, result.record)
