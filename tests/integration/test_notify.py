"""`tipster notify`: texto de picks, liquidaciones y estado; envío simulado (sin red)."""

import json
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from tests.integration.test_close_settle import NOW, FakeScores, _open, _settle
from tests.integration.test_tracking import _make_pick
from tipster.cli import app as cli
from tipster.config import Settings
from tipster.providers.base import MatchScore
from tipster.services.notify import (
    MAX_REJECTED_LISTED,
    alerts,
    alerts_text,
    discards_text,
    mark_sent,
    open_text,
    picks_text,
    scan_overview,
    settled_text,
    unsent,
)
from tipster.services.scan import ALREADY_OPEN, NO_LONGSHOT_ROOM, NO_ROOM, ONE_PER_EVENT
from tipster.storage.db import connect

TZ = ZoneInfo("Europe/Madrid")


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # sin .env a la vista
    path = tmp_path / "t.sqlite"
    conn = connect(path)
    _open(conn, "e2", minutes_to_kickoff=600, stake=0.0)
    # cada _open crea su propio scan: el último es el del pick con stake
    _open(conn, "e1", minutes_to_kickoff=600, stake=1.0, price=11.0)
    conn.commit()
    conn.close()
    return path


def _sent(monkeypatch: pytest.MonkeyPatch, ok: bool = True) -> list[tuple[str, str, str]]:
    sent: list[tuple[str, str, str]] = []

    def fake(text: str, *, token: str, chat_id: str) -> bool:
        sent.append((text, token, chat_id))
        return ok

    monkeypatch.setattr(cli, "send_message", fake)
    return sent


def test_picks_text_lista_solo_los_picks_con_stake(db: Path) -> None:
    conn = connect(db)
    text = picks_text(conn, TZ)
    head = text.partition("\nRechazados")[0]
    assert head.startswith("Scan ") and "partidos en" in head.splitlines()[0]
    assert head.splitlines()[1] == "Último scan: 1 picks con stake"
    assert "@ 11" in head and "stake 1.00 €" in head and "verifica la cuota" in head
    assert head.count("–") == 1  # un solo partido con stake
    conn.close()


def test_picks_text_sin_scan_o_sin_stake() -> None:
    conn = connect(":memory:")
    assert picks_text(conn, TZ) == "Último scan: sin picks con stake."
    conn.close()


def test_settled_text_resume_los_liquidados_de_hoy(db: Path) -> None:
    conn = connect(db)
    _open(conn, "e3", minutes_to_kickoff=-180, stake=1.0, price=2.0)
    _settle(conn, FakeScores([MatchScore("xe3", True, 2, 1)]))
    bank = conn.execute("SELECT balance_after FROM bankroll_entries ORDER BY id DESC").fetchone()[0]
    text = settled_text(conn, TZ, NOW, bank)
    assert text is not None
    assert "Liquidados hoy: 1" in text and "GANADO" in text and "+1.00 €" in text
    assert "bankroll 1001.00" in text
    assert settled_text(conn, TZ, NOW.replace(day=NOW.day + 2), bank) is None
    conn.close()


def test_notify_envia_picks_y_estado_con_las_credenciales_del_entorno(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    result = CliRunner().invoke(cli.app, ["notify", "--picks", "--status", "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert [(s[1], s[2]) for s in sent] == [("tok", "-100")] * 2
    assert sent[0][0].startswith("Scan ") and "Último scan" in sent[0][0]
    assert sent[1][0].startswith("PAPER TRADING")


def test_notify_settle_sin_liquidados_no_envia_nada(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    result = CliRunner().invoke(cli.app, ["notify", "--settle", "--db", str(db)])
    assert result.exit_code == 0 and sent == []
    assert "Nada que enviar" in result.output


def test_notify_sin_token_falla_con_mensaje_claro(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(monkeypatch)
    result = CliRunner().invoke(cli.app, ["notify", "--status", "--db", str(db)])
    assert result.exit_code == 2
    assert "TELEGRAM_BOT_TOKEN" in result.output and sent == []


def test_notify_sin_opciones_pide_que_enviar(db: Path) -> None:
    result = CliRunner().invoke(cli.app, ["notify", "--db", str(db)])
    assert result.exit_code == 2 and "--picks" in result.output


def test_notify_devuelve_error_si_el_envio_falla(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sent(monkeypatch, ok=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    result = CliRunner().invoke(cli.app, ["notify", "--status", "--db", str(db)])
    assert result.exit_code == 1


def test_el_token_no_se_guarda_en_la_configuracion_de_las_ejecuciones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRETO")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    snap = Settings(_env_file=None).snapshot()
    assert "SECRETO" not in str(snap) and "123" not in str(snap)


def _insert_request(conn, remaining: int) -> None:  # type: ignore[no-untyped-def]
    run = conn.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    conn.execute(
        "INSERT INTO provider_requests (run_id, provider, endpoint, params_key, from_cache,"
        " credits_remaining, requested_at) VALUES (?, 'the_odds_api', '/x', '', 0, ?, ?)",
        (run, remaining, NOW.isoformat()),
    )


def test_alerta_de_cierre_perdido_solo_con_stake_y_partido_ya_empezado(db: Path) -> None:
    conn = connect(db)
    lost = _open(conn, "pasado", minutes_to_kickoff=-30, stake=2.0)
    _open(conn, "sin-stake", minutes_to_kickoff=-30, stake=0.0)
    _open(conn, "futuro", minutes_to_kickoff=600, stake=2.0)
    _open(conn, "recien", minutes_to_kickoff=-2, stake=2.0)  # aún dentro de la gracia
    _open(conn, "viejo", minutes_to_kickoff=-60 * 24 * 5, stake=2.0)  # fuera de los 3 días
    found = [a for a in alerts(conn, TZ, NOW, low_credits=0) if a[0].startswith("sin-clv")]
    assert [k for k, _ in found] == [f"sin-clv:{lost}"]
    assert "sin cierre" in found[0][1]
    ok = _open(conn, "con-cierre", minutes_to_kickoff=-30, stake=2.0)
    conn.execute("UPDATE picks SET closing_reliable = 1, clv = 0.01 WHERE id = ?", (ok,))
    again = [k for k, _ in alerts(conn, TZ, NOW, low_credits=0) if k.startswith("sin-clv")]
    assert again == [f"sin-clv:{lost}"]
    conn.close()


def test_alerta_de_errores_scan_parado_y_creditos(db: Path) -> None:
    conn = connect(db)
    conn.execute(
        "INSERT INTO runs (command, started_at, status, settings_json)"
        " VALUES ('close', ?, 'error', '{}')",
        ((NOW - timedelta(hours=3)).isoformat(),),
    )
    conn.execute(
        "UPDATE runs SET started_at = ? WHERE command = 'scan'",
        ((NOW - timedelta(days=9)).isoformat(),),
    )
    _insert_request(conn, remaining=12)
    keys = [k for k, _ in alerts(conn, TZ, NOW, low_credits=60)]
    assert any(k.startswith("run:") for k in keys)
    assert any(k.startswith("scan-parado:") for k in keys)
    assert "creditos:2026-11" in keys
    assert [k for k, _ in alerts(conn, TZ, NOW, low_credits=5)].count("creditos:2026-11") == 0
    conn.close()


def test_un_aviso_se_envia_una_sola_vez(db: Path) -> None:
    conn = connect(db)
    _open(conn, "pasado", minutes_to_kickoff=-30, stake=2.0)
    found = alerts(conn, TZ, NOW, low_credits=0)
    assert unsent(conn, found) == found
    mark_sent(conn, found, NOW)
    assert unsent(conn, alerts(conn, TZ, NOW, low_credits=0)) == []
    assert alerts_text(found).startswith("⚠️ Avisos del tipster")
    conn.close()


def test_notify_alerts_envia_y_marca_solo_si_el_envio_sale_bien(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(db)
    _open(conn, "pasado", minutes_to_kickoff=-30, stake=2.0)
    conn.close()
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    fail = _sent(monkeypatch, ok=False)
    assert CliRunner().invoke(cli.app, ["notify", "--alerts", "--db", str(db)]).exit_code == 1
    assert len(fail) == 1
    sent = _sent(monkeypatch)
    assert CliRunner().invoke(cli.app, ["notify", "--alerts", "--db", str(db)]).exit_code == 0
    assert len(sent) == 1 and "Sin CLV" in sent[0][0]
    again = CliRunner().invoke(cli.app, ["notify", "--alerts", "--db", str(db)])
    assert again.exit_code == 0 and len(sent) == 1 and "Nada que enviar" in again.output


def test_open_text_lista_todos_los_abiertos_con_stake_por_fecha(db: Path) -> None:
    conn = connect(db)
    _open(conn, "tarde", minutes_to_kickoff=900, stake=2.0)
    _open(conn, "pronto", minutes_to_kickoff=30, stake=1.5)
    text = open_text(conn, TZ)
    # e1 (stake 1) viene del fixture; e2 no tiene stake
    assert text.startswith("Picks abiertos: 3 · 4.50 € en juego")
    lines = [line for line in text.splitlines() if line.startswith("#")]
    assert len(lines) == 3 and "07/11" in lines[0]  # el más cercano primero
    conn.close()


def test_open_text_sin_picks() -> None:
    conn = connect(":memory:")
    assert open_text(conn, TZ) == "No hay picks abiertos con stake."
    conn.close()


def test_notify_open_envia_la_lista(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _sent(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    result = CliRunner().invoke(cli.app, ["notify", "--open", "--db", str(db)])
    assert result.exit_code == 0 and sent[0][0].startswith("Picks abiertos: 1")


def _scan_con_descartes(conn, reasons: list[tuple[str, float | None]]) -> int:  # type: ignore[no-untyped-def]
    """Un scan con un VALUE por cada (último motivo, stake). Devuelve el id de la ejecución."""
    run = 0
    for i, (reason, stake) in enumerate(reasons):
        _, quote_id, run = _make_pick(conn, f"d{i}")  # cada _make_pick abre su propio scan
        conn.execute(
            "UPDATE picks SET stake = ?, reasons_json = ? WHERE quote_id = ?",
            (stake, json.dumps(["EV +5 %", reason]), quote_id),
        )
    conn.execute("UPDATE picks SET run_id = ?", (run,))  # todos en el último scan
    return run


def test_el_resumen_agrupa_los_valor_sin_stake_por_motivo(db: Path) -> None:
    conn = connect(":memory:")
    run = _scan_con_descartes(
        conn,
        [
            ("el partido empieza a más de 4 días (se evaluará en un scan posterior)", 0.0),
            ("el partido empieza a más de 4 días (se evaluará en un scan posterior)", 0.0),
            (NO_LONGSHOT_ROOM, 0.0),
            ("cuota 5 improbable (> 4): exige EV de 6% y tiene 4.5%", 0.0),
            ("cuota 12 por encima de max_odds 8 (sesgo favorito-longshot)", None),
            ("stake 0.96 (flat, 5.0% del bankroll diario)", 0.96),  # con stake: no cuenta
        ],
    )
    text = discards_text(conn, run)
    assert text.startswith("5 con valor sin stake: 2 a más de 4 días")
    for part in (
        "1 sin hueco de improbables",
        "1 improbables sin el EV exigido",
        "1 cuota demasiado alta",
    ):
        assert part in text
    conn.close()


def test_picks_text_sin_stake_explica_por_que(db: Path) -> None:
    conn = connect(":memory:")
    _scan_con_descartes(conn, [(NO_ROOM, 0.0), (NO_ROOM, 0.0), (ALREADY_OPEN, 0.0)])
    text = picks_text(conn, TZ)
    assert (
        "Último scan: sin picks con stake.\n3 con valor sin stake: 2 tope diario de exposición"
        " · 1 partido con pick ya abierto"
    ) in text
    # y el detalle de cada rechazado, con su cuota y su motivo
    assert "Rechazados (3):" in text
    assert text.count("tope diario de exposición") == 3  # 1 en el resumen + 2 en el detalle
    assert "@ 2.2 en" in text and "EV " in text
    conn.close()


def test_picks_text_con_stake_tambien_resume_los_descartes() -> None:
    conn = connect(":memory:")
    _scan_con_descartes(conn, [("stake 0.96 (flat)", 0.96), (ONE_PER_EVENT, 0.0)])
    text = picks_text(conn, TZ)
    assert text.splitlines()[1] == "Último scan: 1 picks con stake"
    assert "1 con valor sin stake: 1 otro pick del partido con más EV" in text
    assert "Rechazados (1):" in text
    conn.close()


def test_sin_oportunidades_no_se_anade_resumen() -> None:
    conn = connect(":memory:")
    assert discards_text(conn, None) == ""
    run = conn.execute(
        "INSERT INTO runs (command, started_at, status, settings_json)"
        " VALUES ('scan', '2026-11-17T10:00:00+00:00', 'ok', '{}')"
    ).lastrowid
    assert discards_text(conn, run) == ""
    assert picks_text(conn, TZ) == (
        "Scan 17/11 11:00: sin partidos con cuotas.\nÚltimo scan: sin picks con stake."
    )
    conn.close()


def test_el_aviso_dice_que_miro_el_scan_y_limita_la_lista() -> None:
    conn = connect(":memory:")
    reasons: list[tuple[str, float | None]] = [("a más de 4 días", 0.0)] * (MAX_REJECTED_LISTED + 3)
    run = _scan_con_descartes(conn, reasons)
    conn.execute("UPDATE provider_requests SET run_id = ?", (run,))  # todas las cuotas, un scan
    conn.execute("UPDATE events SET competition_id = 'eredivisie' WHERE id = 'd0'")
    overview = scan_overview(conn, run, TZ)
    assert "partidos en 2 competiciones" in overview
    assert "eredivisie 1" in overview
    text = picks_text(conn, TZ)
    assert f"Rechazados ({MAX_REJECTED_LISTED + 3}):" in text
    assert "… y 3 más" in text
    conn.close()
