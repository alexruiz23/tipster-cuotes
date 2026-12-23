"""CLI de tipster-cuotes (Typer): `scan` (Fase 1) e `ingest` (Fase 2)."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import numpy as np
import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from tipster import DISCLAIMER
from tipster.cli.render import disclaimer, offline_banner, render_scan
from tipster.cli.render_evaluation import render_evaluation
from tipster.config import Settings
from tipster.domain.competitions import COMPETITIONS
from tipster.errors import ConfigError, IngestError, TipsterError
from tipster.history.hf_dataset import ATTRIBUTION, DATASET_REVISION, fetch_tables
from tipster.history.ingest import DEFAULT_ALIASES, ingest, load_aliases
from tipster.history.matches import load_market_probs, load_matches
from tipster.models.dixon_coles import fit
from tipster.models.evaluation import brier, log_loss, outcome_index, paired_difference
from tipster.models.report import build_validation, evaluate_league
from tipster.models.selection import select_blend
from tipster.models.tuning import grid_search, predict_matches
from tipster.notifications.telegram import send_message
from tipster.providers.base import OddsProvider
from tipster.providers.budget import CreditBudget
from tipster.providers.http import HttpClient, HttpPolicy
from tipster.providers.the_odds_api.client import BASE_URL, TheOddsApiProvider
from tipster.providers.the_odds_api.offline import OfflineFetcher
from tipster.services.backup import BackupError, backup_database
from tipster.services.close import CloseService
from tipster.services.notify import (
    Alert,
    alerts,
    alerts_text,
    mark_sent,
    open_text,
    picks_text,
    settled_text,
    unsent,
)
from tipster.services.scan import ScanService
from tipster.services.settle import SettleService
from tipster.services.status import paper_status, status_lines
from tipster.services.versions import shadow_lines, version_lines
from tipster.storage.db import MEMORY, connect, from_iso
from tipster.storage.sqlite import (
    SqliteEventRepository,
    SqliteOddsRepository,
    SqlitePickRepository,
    SqliteResponseCache,
    SqliteRunRepository,
)
from tipster.storage.tracking import (
    SqliteBankrollRepository,
    SqliteBlendConfigRepository,
    SqliteTrackingRepository,
)
from tipster.tracking.clv import summarize_clv

EXIT_RUN_ERROR = 1
EXIT_CONFIG = 2

app = typer.Typer(
    help=f"Tipster de fútbol que solo recomienda apuestas.\n\n{DISCLAIMER}",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root() -> None:
    """Tipster de fútbol que solo recomienda apuestas."""


def _settings(
    console: Console, max_creditos: int | None, competicion: list[str] | None
) -> Settings:
    overrides: dict[str, object] = {}
    if max_creditos is not None:
        overrides["max_credits_per_run"] = max_creditos
    if competicion:
        overrides["competitions"] = tuple(competicion)
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        console.print("[bold red]Configuración inválida:[/]")
        for error in exc.errors():
            console.print(f"  - {error['msg']}", markup=False)
        raise typer.Exit(EXIT_CONFIG) from exc


@app.command()
def scan(
    offline: Annotated[
        Path | None,
        typer.Option(
            "--offline",
            help="Directorio con respuestas grabadas: no llama a la red ni gasta créditos.",
            file_okay=False,
        ),
    ] = None,
    db: Annotated[
        Path | None,
        typer.Option("--db", help="Base de datos. Con --offline, por defecto en memoria."),
    ] = None,
    max_creditos: Annotated[
        int | None, typer.Option("--max-creditos", min=0, help="Presupuesto de esta ejecución.")
    ] = None,
    competicion: Annotated[
        list[str] | None, typer.Option("--competicion", help="Repetible; por defecto, todas.")
    ] = None,
) -> None:
    """Lee cuotas, calcula la probabilidad justa y muestra las oportunidades."""
    console = Console()
    disclaimer(console)
    settings = _settings(console, max_creditos, competicion)

    if offline is not None:
        try:
            fetcher = OfflineFetcher(offline)
        except ConfigError as exc:
            console.print(f"[bold red]{exc}[/]")
            raise typer.Exit(EXIT_CONFIG) from exc
        offline_banner(console, fetcher.origin, fetcher.captured_at, fetcher.notice)
        captured_at = fetcher.captured_at

        def clock() -> datetime:
            return captured_at

        conn = connect(db or MEMORY)
        provider: OddsProvider = TheOddsApiProvider(fetcher)
    else:
        if settings.odds_api_key is None:
            console.print(
                "[bold red]Falta ODDS_API_KEY.[/] Defínela en .env o en el entorno (ver "
                ".env.example), o usa --offline DIR para trabajar con datos grabados."
            )
            raise typer.Exit(EXIT_CONFIG)

        def clock() -> datetime:
            return datetime.now(UTC)

        conn = connect(db or settings.db_path)
        http = HttpClient(
            provider=TheOddsApiProvider.name,
            base_url=BASE_URL,
            secret_params={"apiKey": settings.odds_api_key.get_secret_value()},
            policy=HttpPolicy(min_interval_s=settings.min_request_interval_s),
            budget=CreditBudget(settings.max_credits_per_run),
            cache=SqliteResponseCache(conn),
            cache_ttl=timedelta(seconds=settings.cache_ttl_seconds),
            raw_dir=settings.raw_dir,
            clock=clock,
        )
        provider = TheOddsApiProvider(http)

    blend = SqliteBlendConfigRepository(conn, clock).latest()
    if blend is not None and float(str(blend[1]["w_market"])) < 1.0:
        conn.close()
        console.print(
            "[bold red]La configuración de mezcla pide usar el modelo (w < 1) y el proveedor del "
            "modelo aún no está implementado.[/]"
        )
        raise typer.Exit(EXIT_CONFIG)
    try:
        result = ScanService(
            provider=provider,
            events=SqliteEventRepository(conn, clock),
            odds=SqliteOddsRepository(conn),
            picks=SqlitePickRepository(conn),
            runs=SqliteRunRepository(conn, clock),
            bankroll=SqliteBankrollRepository(conn, clock),
            tracking=SqliteTrackingRepository(conn),
            settings=settings,
            clock=clock,
            blend_version=None if blend is None else str(blend[0]),
        ).run()
    finally:
        conn.close()
    render_scan(console, result, settings.timezone)
    if result.status == "error":
        raise typer.Exit(EXIT_RUN_ERROR)


def main() -> None:
    app()


@app.command("ingest")
def ingest_command(
    from_year: Annotated[
        int, typer.Option("--from", help="Primer año de temporada (desde el 1 de agosto).")
    ] = 2016,
    to_year: Annotated[
        int, typer.Option("--to", help="Último año de temporada (hasta el 31 de julio siguiente).")
    ] = 2025,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Descarga el histórico de Hugging Face y lo guarda en SQLite (idempotente)."""
    console = Console()
    settings = _settings(console, None, None)
    conn = connect(db or settings.db_path)
    try:
        fetched = fetch_tables(settings.raw_dir / "huggingface")
        for name, file in fetched.items():
            state = "descargado" if file.downloaded else "ya estaba"
            console.print(f"{name}.parquet {state} · sha256 {file.sha256[:16]}…", markup=False)
        result = ingest(
            conn,
            next(iter(fetched.values())).path.parent,
            date(from_year, 8, 1),
            date(to_year + 1, 7, 31),
            aliases=load_aliases(DEFAULT_ALIASES),
            clock=lambda: datetime.now(UTC),
        )
    except IngestError as exc:
        console.print(f"[bold red]{exc}[/]")
        raise typer.Exit(EXIT_RUN_ERROR) from exc
    finally:
        conn.close()
    pct = 100 * result.with_pinnacle / result.matches_loaded if result.matches_loaded else 0
    console.print(f"Partidos leídos: {result.matches_read}", markup=False)
    console.print(f"Duplicados eliminados: {result.duplicates_removed}", markup=False)
    console.print(f"Partidos cargados: {result.matches_loaded}", markup=False)
    console.print(
        f"Partidos con cuota de Pinnacle completa: {result.with_pinnacle} ({pct:.1f} %)",
        markup=False,
    )
    console.print(f"Años cubiertos: {result.first_date} a {result.last_date}", markup=False)
    for competition, count in result.per_competition.items():
        console.print(f"  {competition}: {count}", markup=False)
    console.print(f"Revisión del dataset: {DATASET_REVISION}", markup=False)
    console.print(ATTRIBUTION, markup=False)


@app.command("tune")
def tune_command(
    *,
    competition: Annotated[str, typer.Option("--competition", help="Competición.")] = "premier",
    train_from: Annotated[str, typer.Option(help="Primer día de entrenamiento.")] = "2016-08-01",
    train_to: Annotated[str, typer.Option(help="Último día de entrenamiento.")] = "2023-07-31",
    test_to: Annotated[
        str, typer.Option(help="Último día de prueba (empieza al día siguiente).")
    ] = "2024-07-31",
    half_life: Annotated[
        list[float] | None, typer.Option("--half-life", help="Vidas medias en días (repetible).")
    ] = None,
    l2: Annotated[
        list[float] | None, typer.Option("--l2", help="Valores de λ₂ (repetible).")
    ] = None,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Prueba una malla de vida media y λ₂ de Dixon-Coles: entrena hasta `train-to` y puntúa."""
    console = Console()
    settings = _settings(console, None, None)
    start, end, last = (date.fromisoformat(d) for d in (train_from, train_to, test_to))
    first_test = end + timedelta(days=1)
    half_lives: list[float | None] = [*(half_life or [90, 180, 365, 730]), None]
    conn = connect(db or settings.db_path)
    try:
        train = load_matches(conn, competition, start, end)
        test = load_matches(conn, competition, first_test, last)
        market = load_market_probs(conn, competition, first_test, last)
    finally:
        conn.close()
    results = grid_search(train, test, half_lives=half_lives, l2s=l2 or [0.0, 0.1, 1.0, 5.0, 10.0])
    outcomes = np.array([outcome_index(m.home_goals, m.away_goals) for m in test])
    console.print(
        f"{competition}: {len(train)} partidos de entrenamiento ({start} a {end}), "
        f"{len(test)} de prueba ({first_test} a {last}).",
        markup=False,
    )
    table = Table("vida media (días)", "λ₂", "log-loss", "Brier", "equipos desconocidos")
    for r in results:
        label = "sin decaimiento" if r.half_life_days is None else f"{r.half_life_days:g}"
        table.add_row(
            label, f"{r.l2:g}", f"{r.log_loss:.4f}", f"{r.brier:.4f}", r.error or str(r.unseen)
        )
    console.print(table)
    has_market = np.array([p is not None for p in market])
    if has_market.any():
        probs = np.array([p for p in market if p is not None])
        console.print(
            f"Cierre de Pinnacle sin margen ({int(has_market.sum())} partidos con cuota): "
            f"log-loss {log_loss(probs, outcomes[has_market]):.4f}, "
            f"Brier {brier(probs, outcomes[has_market]):.4f}.",
            markup=False,
        )
    ok = [r for r in results if r.error is None]
    if ok:
        best = ok[0]
        base = next((r for r in ok if r.half_life_days is None and r.l2 == 0), None)
        console.print(
            f"Mejor combinación: vida media {best.half_life_days}, λ₂ {best.l2:g} "
            f"(log-loss {best.log_loss:.4f}, Brier {best.brier:.4f}).",
            markup=False,
        )
        if base is not None:
            console.print(
                f"Modelo base (sin decaimiento, λ₂ = 0): log-loss {base.log_loss:.4f}.",
                markup=False,
            )
        best_probs = predict_matches(
            fit(train, half_life_days=best.half_life_days, l2=best.l2), test
        )[0]
        if base is not None and best is not base:
            base_probs = predict_matches(fit(train), test)[0]
            mean, se = paired_difference(best_probs, base_probs, outcomes)
            console.print(
                f"Diferencia pareada de log-loss mejor − base: {mean:+.4f} ± {se:.4f}.",
                markup=False,
            )
        if has_market.any():
            mean, se = paired_difference(
                best_probs[has_market],
                np.array([p for p in market if p is not None]),
                outcomes[has_market],
            )
            console.print(
                f"Diferencia pareada de log-loss mejor − mercado: {mean:+.4f} ± {se:.4f}.",
                markup=False,
            )


DEFAULT_LEAGUES = ["premier", "laliga", "serie_a", "bundesliga", "ligue_1", "segunda"]


@app.command("evaluate")
def evaluate_command(
    *,
    league: Annotated[
        list[str] | None, typer.Option("--league", help="Repetible; por defecto, las 6 ligas.")
    ] = None,
    train_from: Annotated[str, typer.Option(help="Primer día del historial.")] = "2016-08-01",
    test_from: Annotated[str, typer.Option(help="Primer día de la prueba.")] = "2023-08-01",
    test_to: Annotated[str, typer.Option(help="Último día de la prueba.")] = "2024-07-31",
    scored_after: Annotated[
        str, typer.Option(help="Los partidos anteriores solo calientan el Elo.")
    ] = "2018-07-31",
    half_life: Annotated[float, typer.Option(help="Vida media de Dixon-Coles, en días.")] = 730.0,
    block_days: Annotated[int, typer.Option(min=1, help="Días por bloque de reajuste.")] = 1,
    l2: Annotated[float, typer.Option(min=0.0, help="λ₂ de Dixon-Coles (ADR 011).")] = 0.01,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Walk-forward estricto: Dixon-Coles por bloques, Elo partido a partido y Pinnacle."""
    console = Console()
    settings = _settings(console, None, None)
    leagues = league or DEFAULT_LEAGUES
    unknown = [name for name in leagues if name not in COMPETITIONS]
    if unknown:
        console.print(f"[bold red]Competición desconocida:[/] {', '.join(unknown)}")
        raise typer.Exit(EXIT_CONFIG)
    first, last, tr_from, scored = (
        date.fromisoformat(d) for d in (test_from, test_to, train_from, scored_after)
    )
    conn = connect(db or settings.db_path)
    try:
        reports = [
            evaluate_league(
                conn,
                name,
                train_from=tr_from,
                test_from=first,
                test_to=last,
                scored_after=scored,
                half_life_days=half_life,
                block_days=block_days,
                l2=l2,
            )
            for name in leagues
        ]
    except TipsterError as exc:
        console.print(f"[bold red]{exc}[/]")
        raise typer.Exit(EXIT_RUN_ERROR) from exc
    finally:
        conn.close()
    render_evaluation(console, reports, block_days, l2)


def _http(settings: Settings, clock: Callable[[], datetime]) -> HttpClient:
    """Cliente sin caché: el cierre y los resultados deben ser siempre de la hora de la llamada."""
    assert settings.odds_api_key is not None
    return HttpClient(
        provider=TheOddsApiProvider.name,
        base_url=BASE_URL,
        secret_params={"apiKey": settings.odds_api_key.get_secret_value()},
        policy=HttpPolicy(min_interval_s=settings.min_request_interval_s),
        budget=CreditBudget(settings.max_credits_per_run),
        cache=None,
        cache_ttl=timedelta(0),
        raw_dir=settings.raw_dir,
        clock=clock,
    )


def _now() -> datetime:
    return datetime.now(UTC)


@app.command("close")
def close_command(
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Captura el cierre de Pinnacle de los picks con stake que empiezan en unos minutos."""
    console = Console()
    settings = _settings(console, None, None)
    if settings.odds_api_key is None:
        console.print("[bold red]Falta ODDS_API_KEY.[/] Defínela en .env o en el entorno.")
        raise typer.Exit(EXIT_CONFIG)
    conn = connect(db or settings.db_path)
    try:
        result = CloseService(
            provider=TheOddsApiProvider(_http(settings, _now)),
            tracking=SqliteTrackingRepository(conn),
            runs=SqliteRunRepository(conn, _now),
            settings=settings,
            clock=_now,
        ).run()
    finally:
        conn.close()
    console.print(
        f"Cierres fiables: {len(result.captured)} · no fiables: {len(result.unreliable)}"
        f" · recuperados con líneas alternativas: {len(result.recovered)}",
        markup=False,
    )
    for line in [*result.missing, *result.warnings]:
        console.print(f"  - {line}", markup=False)
    if result.aborted:
        console.print(f"[bold red]Abortado:[/] {result.aborted}")
        raise typer.Exit(EXIT_RUN_ERROR)


def _parse_results(values: list[str] | None) -> dict[str, tuple[int, int]]:
    parsed: dict[str, tuple[int, int]] = {}
    for value in values or []:
        event, _, score = value.partition("=")
        home, _, away = score.partition("-")
        if not (event and home.isdigit() and away.isdigit()):
            raise ValueError(value)
        parsed[event] = (int(home), int(away))
    return parsed


@app.command("settle")
def settle_command(
    result: Annotated[
        list[str] | None,
        typer.Option("--result", help="Resultado a mano: EVENTO=GL-GV (repetible)."),
    ] = None,
    void: Annotated[
        list[str] | None,
        typer.Option("--void", help="Anula el pick de un partido aplazado: EVENTO (repetible)."),
    ] = None,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Liquida los picks abiertos con los resultados del proveedor y/o los dados a mano."""
    console = Console()
    settings = _settings(console, None, None)
    try:
        manual = _parse_results(result)
    except ValueError as exc:
        console.print(f"[bold red]Resultado mal escrito:[/] {exc}. Formato: EVENTO=GL-GV")
        raise typer.Exit(EXIT_CONFIG) from exc
    provider = (
        TheOddsApiProvider(_http(settings, _now)) if settings.odds_api_key is not None else None
    )
    conn = connect(db or settings.db_path)
    try:
        bankroll = SqliteBankrollRepository(conn, _now)
        bankroll.ensure_initial(settings.bankroll_initial)
        outcome = SettleService(
            provider=provider,
            tracking=SqliteTrackingRepository(conn),
            bankroll=bankroll,
            runs=SqliteRunRepository(conn, _now),
            clock=_now,
        ).run(manual, void=set(void or ()))
        balance = bankroll.balance()
    finally:
        conn.close()
    n = len(outcome.settled)
    plural = "s" if n != 1 else ""
    console.print(f"{n} pick{plural} liquidado{plural} · bankroll {balance:.2f}", markup=False)
    for line in [*outcome.pending, *outcome.warnings]:
        console.print(f"  - {line}", markup=False)


bankroll_app = typer.Typer(
    help="Saldo, ingresos y retiros del bankroll de papel.", no_args_is_help=True
)
app.add_typer(bankroll_app, name="bankroll")


def _bankroll_move(action: str, amount: float, db: Path | None) -> None:
    console = Console()
    settings = _settings(console, None, None)
    conn = connect(db or settings.db_path)
    try:
        bankroll = SqliteBankrollRepository(conn, _now)
        bankroll.ensure_initial(settings.bankroll_initial)
        try:
            balance = getattr(bankroll, action)(amount)
        except ValueError as exc:
            console.print(f"[bold red]{exc}[/]")
            raise typer.Exit(EXIT_CONFIG) from exc
    finally:
        conn.close()
    console.print(f"bankroll {balance:.2f}", markup=False)


_AMOUNT = typer.Argument(min=0.01, help="Cantidad en €.")
_DB = typer.Option("--db", help="Base de datos.")


@bankroll_app.command("deposit")
def bankroll_deposit(
    amount: Annotated[float, _AMOUNT], db: Annotated[Path | None, _DB] = None
) -> None:
    """Ingresa `amount` en el bankroll."""
    _bankroll_move("deposit", amount, db)


@bankroll_app.command("withdraw")
def bankroll_withdraw(
    amount: Annotated[float, _AMOUNT], db: Annotated[Path | None, _DB] = None
) -> None:
    """Retira `amount` del bankroll (no puede superar el saldo)."""
    _bankroll_move("withdraw", amount, db)


@bankroll_app.command("show")
def bankroll_show(db: Annotated[Path | None, _DB] = None) -> None:
    """Muestra el saldo y los movimientos."""
    console = Console()
    settings = _settings(console, None, None)
    conn = connect(db or settings.db_path)
    try:
        bankroll = SqliteBankrollRepository(conn, _now)
        bankroll.ensure_initial(settings.bankroll_initial)
        rows = conn.execute(
            "SELECT at, kind, amount, balance_after FROM bankroll_entries"
        ).fetchall()
        balance = bankroll.balance()
    finally:
        conn.close()
    for at, kind, amount, after in rows:
        console.print(f"{at[:16]}  {kind:<11} {amount:+9.2f}  {after:9.2f}", markup=False)
    console.print(f"bankroll {balance:.2f}", markup=False)


@app.command("status")
def status_command(
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Estado del paper trading: bankroll, picks abiertos, resultados, ROI y CLV."""
    console = Console()
    settings = _settings(console, None, None)
    conn = connect(db or settings.db_path)
    try:
        SqliteBankrollRepository(conn, _now).ensure_initial(settings.bankroll_initial)
        st = paper_status(conn, _now(), settings.longshot_odds)
        versions = [
            *version_lines(conn, settings.snapshot()),
            *shadow_lines(conn, settings.snapshot()),
        ]
    finally:
        conn.close()
    for line in [*status_lines(st, ZoneInfo(settings.timezone)), *versions]:
        console.print(line, markup=False)


@app.command("backtest")
def backtest_command(
    data_dir: Annotated[Path, typer.Option("--data-dir", help="CSV de football-data.")] = Path(
        "data/football-data"
    ),
    download: Annotated[bool, typer.Option("--download", help="Baja los CSV que falten.")] = False,
    first_year: Annotated[int, typer.Option(help="Primera temporada (año de inicio).")] = 2012,
) -> None:
    """Simula la estrategia con football-data.co.uk y barre umbrales (sin gastar créditos)."""
    import httpx  # noqa: PLC0415

    from tipster.backtest.football_data import download as fetch_csvs  # noqa: PLC0415
    from tipster.backtest.football_data import load_dir  # noqa: PLC0415
    from tipster.backtest.simulate import Strategy  # noqa: PLC0415
    from tipster.backtest.sweep import report  # noqa: PLC0415

    console = Console()
    settings = _settings(console, None, None)
    if download:

        def fetch(url: str) -> bytes | None:
            reply = httpx.get(url, timeout=30, follow_redirects=True)
            return reply.content if reply.status_code == httpx.codes.OK else None

        now = _now()
        last = now.year if now.month >= 7 else now.year - 1
        got, cached = fetch_csvs(data_dir, first_year, last, fetch)
        console.print(f"CSV descargados: {got} · ya en caché: {cached}", markup=False)
    if not data_dir.is_dir():
        console.print("No hay datos: usa --download.", markup=False)
        raise typer.Exit(1)
    matches, loaded = load_dir(data_dir)
    current = Strategy(
        longshot_odds=settings.longshot_odds,
        ev_min=settings.ev_min,
        longshot_ev_min=settings.longshot_ev_min,
        max_odds=settings.max_odds,
        max_open_longshots=settings.max_open_longshots,
    )
    console.print(report(matches, loaded, current), markup=False)


@app.command("notify")
def notify_command(  # noqa: PLR0912, PLR0917 (una opción por tipo de aviso)
    picks: Annotated[bool, typer.Option("--picks", help="Picks del último scan.")] = False,
    settle: Annotated[bool, typer.Option("--settle", help="Liquidados hoy.")] = False,
    status: Annotated[bool, typer.Option("--status", help="Resumen del bankroll.")] = False,
    open_: Annotated[
        bool, typer.Option("--open", help="Todos los picks abiertos con stake, por fecha.")
    ] = False,
    alert: Annotated[
        bool,
        typer.Option(
            "--alerts", help="Fallos nuevos: cierres perdidos, errores, scan parado, créditos."
        ),
    ] = False,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Envía por Telegram los picks, las liquidaciones o el estado (solo notificaciones)."""
    console = Console()
    if not (picks or settle or status or alert or open_):
        console.print(
            "[bold red]Indica qué enviar:[/] --picks, --open, --settle, --status o --alerts."
        )
        raise typer.Exit(EXIT_CONFIG)
    settings = _settings(console, None, None)
    if settings.telegram_bot_token is None or settings.telegram_chat_id is None:
        console.print(
            "[bold red]Telegram sin configurar:[/] define TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID "
            "en .env (ver .env.example)."
        )
        raise typer.Exit(EXIT_CONFIG)
    tz = ZoneInfo(settings.timezone)
    conn = connect(db or settings.db_path)
    try:
        bankroll = SqliteBankrollRepository(conn, _now)
        bankroll.ensure_initial(settings.bankroll_initial)
        # (texto, avisos que se marcan como enviados si el mensaje sale bien)
        texts: list[tuple[str | None, list[Alert]]] = []
        if picks:
            texts.append((picks_text(conn, tz), []))
        if open_:
            texts.append((open_text(conn, tz), []))
        if settle:
            texts.append((settled_text(conn, tz, _now(), bankroll.balance()), []))
        if status:
            texts.append(
                (
                    "\n".join(
                        [
                            *status_lines(paper_status(conn, _now(), settings.longshot_odds), tz),
                            *version_lines(conn, settings.snapshot()),
                            *shadow_lines(conn, settings.snapshot()),
                        ]
                    ),
                    [],
                )
            )
        if alert:
            fresh = unsent(conn, alerts(conn, tz, _now(), low_credits=settings.low_credits_alert))
            texts.append((alerts_text(fresh) if fresh else None, fresh))
    finally:
        conn.close()
    failed = False
    for text, sent_alerts in texts:
        if text is None:
            console.print("Nada que enviar.", markup=False)
        elif send_message(
            text,
            token=settings.telegram_bot_token.get_secret_value(),
            chat_id=settings.telegram_chat_id,
        ):
            console.print("Mensaje enviado.", markup=False)
            _mark_alerts(db or settings.db_path, sent_alerts)
        else:
            failed = True
            console.print("No se pudo enviar el mensaje a Telegram (ver aviso).", markup=False)
    if failed:
        raise typer.Exit(EXIT_RUN_ERROR)


def _mark_alerts(path: Path, sent: list[Alert]) -> None:
    if not sent:
        return
    conn = connect(path)
    try:
        mark_sent(conn, sent, _now())
    finally:
        conn.close()


@app.command("backup")
def backup_command(
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
    dest: Annotated[Path | None, typer.Option("--dest", help="Carpeta de las copias.")] = None,
    keep: Annotated[int | None, typer.Option("--keep", min=1, help="Copias a conservar.")] = None,
) -> None:
    """Copia la base de datos a una carpeta (una copia por día, con rotación)."""
    console = Console()
    settings = _settings(console, None, None)
    try:
        out = backup_database(
            db or settings.db_path,
            dest or settings.backup_dir,
            now=_now(),
            tz=ZoneInfo(settings.timezone),
            keep=keep or settings.backup_keep,
        )
    except BackupError as exc:
        console.print(f"[bold red]Copia fallida:[/] {exc}")
        raise typer.Exit(EXIT_RUN_ERROR) from exc
    console.print(f"Copia guardada: {out}", markup=False)


@app.command("take")
def take_command(
    pick_id: Annotated[
        int | None, typer.Argument(help="Id del pick (sale en `notify --picks`).")
    ] = None,
    price: Annotated[
        float | None, typer.Option("--price", help="Cuota real que ves y tomas en la web .es.")
    ] = None,
    bookmaker: Annotated[
        str | None, typer.Option("--bookmaker", help="Casa donde la tomas (texto libre).")
    ] = None,
    list_: Annotated[
        bool, typer.Option("--list", help="Lista los picks abiertos con stake.")
    ] = False,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Registra la cuota real de un pick abierto: manda sobre la del feed en la liquidación y
    en el CLV real (el CLV del feed se conserva para compararlos)."""
    console = Console()
    settings = _settings(console, None, None)
    if not list_ and (pick_id is None or price is None):
        console.print(
            "[bold red]Indica el pick y la cuota:[/] tipster take ID --price X (o --list)."
        )
        raise typer.Exit(EXIT_CONFIG)
    conn = connect(db or settings.db_path)
    try:
        repo = SqliteTrackingRepository(conn)
        if list_:
            tz = ZoneInfo(settings.timezone)
            for r in repo.stake_picks():
                when = from_iso(r["kickoff_utc"]).astimezone(tz).strftime("%d/%m %H:%M")
                real = "" if r["taken_price"] is None else f" · real {r['taken_price']:g}"
                console.print(
                    f"#{r['id']} {r['home_team']} – {r['away_team']} ({when}) {r['market_id']} "
                    f"{r['selection']} @ {r['price']:g} ({r['bookmaker_id']}) · "
                    f"stake {r['stake']:.2f} €{real}",
                    markup=False,
                )
            return
        assert pick_id is not None and price is not None
        if price <= 1:
            console.print("[bold red]La cuota debe ser mayor que 1.[/]")
            raise typer.Exit(EXIT_CONFIG)
        if not repo.set_taken(pick_id, price=price, bookmaker=bookmaker, at=_now()):
            console.print(
                f"[bold red]El pick {pick_id} no existe, no está abierto o no tiene stake.[/]"
            )
            raise typer.Exit(EXIT_CONFIG)
        row = conn.execute(
            "SELECT q.price, p.clv_taken FROM picks p JOIN odds_quotes q ON q.id = p.quote_id"
            " WHERE p.id = ?",
            (pick_id,),
        ).fetchone()
    finally:
        conn.close()
    drift = price / row["price"] - 1
    console.print(
        f"Pick {pick_id}: cuota real {price:g} (feed {row['price']:g}, {drift:+.1%}).", markup=False
    )
    if drift < -0.05:
        console.print(
            "  Aviso: la cuota real es mucho peor que la del feed; ¿sigue habiendo valor?",
            markup=False,
        )


@app.command("clv")
def clv_command(
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """CLV de los picks con stake y cierre fiable (cuota tomada frente a la justa de cierre)."""
    console = Console()
    settings = _settings(console, None, None)
    conn = connect(db or settings.db_path)
    try:
        repo = SqliteTrackingRepository(conn)
        summary = summarize_clv(repo.clv_values())
        taken = repo.clv_taken_values()
    finally:
        conn.close()
    console.print(f"Picks con CLV: {summary.n}", markup=False)
    if summary.n == 0:
        return

    def pct(value: float | None) -> str:
        return "-" if value is None else f"{value * 100:+.2f} %"

    console.print(
        f"CLV medio: {pct(summary.mean)} (error típico {pct(summary.stderr)})", markup=False
    )
    console.print(f"CLV medio ponderado por stake: {pct(summary.weighted_mean)}", markup=False)
    console.print(
        f"Mediana: {pct(summary.median)} · picks con CLV > 0: {summary.share_positive:.0%}",
        markup=False,
    )
    if taken:
        real = summarize_clv([(c, s) for c, _, s in taken])
        feed_mean = sum(f for _, f, _ in taken) / len(taken)
        console.print(
            f"CLV con cuota real: {pct(real.mean)} (error típico {pct(real.stderr)}) en "
            f"{real.n} picks · el feed daba {pct(feed_mean)} en esos mismos picks",
            markup=False,
        )


@app.command("select-blend")
def select_blend_command(
    *,
    league: Annotated[
        list[str] | None, typer.Option("--league", help="Repetible; por defecto, las 6 ligas.")
    ] = None,
    train_from: Annotated[str, typer.Option(help="Primer día del historial.")] = "2016-08-01",
    val_from: Annotated[str, typer.Option(help="Primer día de la validación.")] = "2021-08-01",
    val_to: Annotated[str, typer.Option(help="Último día de la validación.")] = "2023-07-31",
    half_life: Annotated[float, typer.Option(help="Vida media de Dixon-Coles, en días.")] = 730.0,
    l2: Annotated[float, typer.Option(min=0.0, help="λ₂ de Dixon-Coles.")] = 0.01,
    block_days: Annotated[int, typer.Option(min=1, help="Días por bloque de reajuste.")] = 1,
    db: Annotated[Path | None, typer.Option("--db", help="Base de datos.")] = None,
) -> None:
    """Elige devig, calibrador y mezcla con la validación (nunca 2024/25) y guarda la elección."""
    console = Console()
    settings = _settings(console, None, None)
    leagues = league or DEFAULT_LEAGUES
    unknown = [name for name in leagues if name not in COMPETITIONS]
    if unknown:
        console.print(f"[bold red]Competición desconocida:[/] {', '.join(unknown)}")
        raise typer.Exit(EXIT_CONFIG)
    conn = connect(db or settings.db_path)
    try:
        data = build_validation(
            conn,
            leagues,
            train_from=date.fromisoformat(train_from),
            val_from=date.fromisoformat(val_from),
            val_to=date.fromisoformat(val_to),
            half_life_days=half_life,
            l2=l2,
            block_days=block_days,
        )
        decision = select_blend(data.raw_odds, data.p_model, data.outcomes, data.folds)
        config_id = SqliteBlendConfigRepository(conn, _now).save(
            {
                **decision.to_json(),
                "validation": {"from": val_from, "to": val_to, "leagues": leagues},
                "dixon_coles": {"half_life_days": half_life, "l2": l2},
            }
        )
    except TipsterError as exc:
        console.print(f"[bold red]{exc}[/]")
        raise typer.Exit(EXIT_RUN_ERROR) from exc
    finally:
        conn.close()
    console.print(
        f"Validación {val_from} a {val_to}: {decision.n_matches} partidos con cuota "
        f"({data.without_odds} sin cuota descartados), {data.seconds:.0f} s.",
        markup=False,
    )
    devigs = Table("devig de p_mercado", "log-loss del cierre", title="1. devig")
    for name, loss in decision.devig_losses.items():
        devigs.add_row(name, "falla en alguna cuota" if loss is None else f"{loss:.5f}")
    console.print(devigs)
    console.print(f"Elegido: {decision.devig.value}", markup=False)
    gain = decision.calibrator_gain
    console.print(
        "2. calibrador (validación cruzada por temporada): "
        + ("sin datos" if gain is None else f"calibrado − bruto = {gain[0]:+.5f} ± {gain[1]:.5f}")
        + f" → {'ACTIVO' if decision.calibrator_active else 'no se usa'}"
        + (
            f" (β={decision.calibrator.beta:.3f}, b_empate={decision.calibrator.b_draw:+.3f}, "
            f"b_visitante={decision.calibrator.b_away:+.3f})"
            if decision.calibrator_active
            else ""
        ),
        markup=False,
    )
    mix = Table("probabilidad", "log-loss", title="3. mezcla")
    for name, loss in decision.losses.items():
        mix.add_row(name, f"{loss:.5f}")
    console.print(mix)
    console.print(
        f"Forma: {'logarítmica' if decision.logarithmic else 'lineal'} · peso del mercado "
        f"w = {decision.w_market:.3f}"
        + (" (el modelo no aporta: p_final = p_mercado)" if decision.w_market == 1.0 else "")
        + f" · mezcla − mercado = {decision.gain_vs_market[0]:+.5f} "
        f"± {decision.gain_vs_market[1]:.5f}",
        markup=False,
    )
    console.print(
        f"Umbral de REVISIÓN MANUAL (percentil 98): {decision.max_model_gap:.4f}", markup=False
    )
    console.print(f"Configuración guardada con id {config_id}", markup=False)
