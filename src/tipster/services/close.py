"""Captura del cierre de Pinnacle de los picks abiertos y cálculo del CLV (ADR 012).

Mientras la última captura esté a más de `closing_refresh_minutes` del inicio se vuelve a
capturar (el cierre guardado es el más cercano al inicio); si la repetición no encuentra cuota, se
conserva la anterior. Nunca se inventa una cuota: sin cuota de Pinnacle no hay cierre, y un cierre
dudoso se guarda como no fiable y no entra en el CLV. Un cierre es fiable si se capturó dentro de
la ventana previa al inicio; el `last_update` se guarda pero no decide (es una marca de la
captura, ADR 012). Si Pinnacle ha movido su línea principal de goles (de 2.5 a 2.75, p. ej.), la de
2.5 se pide aparte en las líneas alternativas de ese partido (BACKLOG 64). Si el precio de
Pinnacle no se mueve en la ventana, esa es su cuota de cierre.
"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from tipster.config import Settings
from tipster.domain.markets import get_market
from tipster.domain.models import OddsQuote
from tipster.errors import (
    BudgetExceededError,
    ProviderAuthError,
    ProviderError,
    QuotaExhaustedError,
)
from tipster.pricing.devig import DevigMethod
from tipster.providers.base import ClosingOddsProvider, OddsBatch, OddsRequest, RequestRecord
from tipster.storage.repositories import RunRepository
from tipster.storage.tracking import OpenPick, SqliteTrackingRepository
from tipster.tracking.clv import closing_fair_odds, clv

PINNACLE = "pinnacle"
_FATAL = (ProviderAuthError, QuotaExhaustedError)


@dataclass
class CloseResult:
    run_id: int
    captured: list[int] = field(default_factory=list)  # picks con cierre fiable y CLV
    unreliable: list[int] = field(default_factory=list)  # cierre guardado sin CLV
    missing: list[str] = field(default_factory=list)  # picks sin cuota de cierre de Pinnacle
    warnings: list[str] = field(default_factory=list)
    records: list[RequestRecord] = field(default_factory=list)
    recovered: list[int] = field(default_factory=list)  # cierre sacado de líneas alternativas
    aborted: str | None = None


class CloseService:
    def __init__(
        self,
        *,
        provider: ClosingOddsProvider,
        tracking: SqliteTrackingRepository,
        runs: RunRepository,
        settings: Settings,
        clock: Callable[[], datetime],
    ) -> None:
        self._provider = provider
        self._tracking = tracking
        self._runs = runs
        self._settings = settings
        self._clock = clock

    def run(self) -> CloseResult:
        now = self._clock()
        s = self._settings
        result = CloseResult(run_id=self._runs.start("close", s.snapshot()))
        window = timedelta(minutes=s.closing_window_minutes)
        refresh = timedelta(minutes=s.closing_refresh_minutes)
        due = [
            p
            for p in self._tracking.open_picks()
            # con stake, o VALUE sin stake si la sombra está activa (BACKLOG 60): misma petición
            # por competición, así que solo cuesta créditos cuando no había ya un pick con stake
            if (p.stake or (s.shadow_closing and p.label == "VALUE"))
            and timedelta(0) <= p.kickoff - now <= window
            # sin cierre aún, o cierre guardado a más de `refresh` del inicio: se repite para
            # quedarse con el más cercano al inicio
            and (p.closing_captured_at is None or p.kickoff - p.closing_captured_at > refresh)
        ]
        by_competition: dict[str, list[OpenPick]] = defaultdict(list)
        for pick in due:
            by_competition[pick.competition_id].append(pick)
        for competition_id, picks in by_competition.items():
            markets = tuple(sorted({p.market_id for p in picks}))
            try:
                batch = self._provider.fetch_odds(OddsRequest(competition_id, markets, (PINNACLE,)))
            except BudgetExceededError as exc:
                result.aborted = f"presupuesto de créditos agotado: {exc}"
                break
            except _FATAL as exc:
                result.aborted = str(exc)
                break
            except ProviderError as exc:
                result.warnings.append(f"{competition_id}: {exc}")
                continue
            result.records.append(batch.request)
            self._runs.record_request(result.run_id, batch.request)
            # p. ej. «pinnacle totals: línea 2.75 ignorada (solo 2.5)»: explica un cierre perdido
            result.warnings.extend(f"{competition_id}: {w}" for w in batch.warnings)
            pending = [p for p in picks if not self._close_pick(p, batch.quotes, result)]
            # después de guardar los que sí tenían cuota: un fallo aquí no los pierde
            self._recover(pending, batch, result)
            if result.aborted:
                break
        self._runs.finish(result.run_id, "error" if result.aborted else "ok")
        return result

    def _recover(self, pending: list[OpenPick], batch: OddsBatch, result: CloseResult) -> None:
        """Busca en las líneas alternativas el cierre de los picks sin cuota en la principal.

        Una petición por partido y mercado, aunque haya varios picks."""
        groups: dict[tuple[str, str], list[OpenPick]] = defaultdict(list)
        for pick in pending:
            groups[(pick.event_id, pick.market_id)].append(pick)
        for (event_id, market_id), picks in groups.items():
            quotes: list[OddsQuote] = []
            external_id = batch.external_ids.get(event_id)
            if external_id is not None and not result.aborted:
                quotes = self._alternate_quotes(picks[0], external_id, market_id, result)
            for pick in picks:
                if self._close_pick(pick, quotes, result):
                    result.recovered.append(pick.id)
                else:
                    result.missing.append(
                        f"{pick.home_team} – {pick.away_team} ({pick.market_id}): "
                        "sin cuota de Pinnacle"
                    )

    def _alternate_quotes(
        self, pick: OpenPick, external_id: str, market_id: str, result: CloseResult
    ) -> list[OddsQuote]:
        try:
            batch = self._provider.fetch_alternate_odds(
                pick.competition_id, external_id, market_id, PINNACLE
            )
        except BudgetExceededError as exc:
            result.aborted = f"presupuesto de créditos agotado: {exc}"
        except _FATAL as exc:
            result.aborted = str(exc)
        except ProviderError as exc:
            result.warnings.append(f"{pick.competition_id}, líneas alternativas: {exc}")
        else:
            if batch is not None:
                result.records.append(batch.request)
                self._runs.record_request(result.run_id, batch.request)
                return batch.quotes
        return []

    def _close_pick(self, pick: OpenPick, quotes: list[OddsQuote], result: CloseResult) -> bool:
        """Guarda el cierre si están todas las selecciones de Pinnacle; False si falta alguna."""
        s = self._settings
        selections = get_market(pick.market_id).selections
        prices = {
            q.selection: q
            for q in quotes
            if q.event_id == pick.event_id
            and q.market_id == pick.market_id
            and q.bookmaker_id == PINNACLE
        }
        if set(prices) != set(selections):
            return False
        raw = tuple(prices[name].price for name in selections)
        index = selections.index(pick.selection)
        quote = prices[pick.selection]
        # El mismo método con el que se eligió el pick (guardado en la base), no el vigente: si
        # algún día cambia la configuración, los picks viejos no se miden con otra vara.
        method = DevigMethod(pick.devig_method) if pick.devig_method else s.devig_method
        fair = closing_fair_odds(raw, index, method)
        # El `last_update` de The Odds API es una marca de la captura, no del cambio de precio (ADR
        # 012), así que la fiabilidad solo mira que se capturó en la ventana previa al inicio.
        before_kickoff = pick.kickoff - quote.captured_at
        reliable = timedelta(0) <= before_kickoff <= timedelta(minutes=s.closing_window_minutes)
        self._tracking.set_closing(
            pick.id,
            closing_odds=raw[index],
            closing_fair_odds=fair,
            captured_at=quote.captured_at,
            last_update=quote.provider_last_update,
            reliable=reliable,
            clv=clv(pick.price, fair) if reliable else None,
            clv_taken=(
                clv(pick.taken_price, fair) if reliable and pick.taken_price is not None else None
            ),
        )
        (result.captured if reliable else result.unreliable).append(pick.id)
        return True
