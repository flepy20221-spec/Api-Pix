"""Diário de Pix. Cada transação SQLite termina antes da próxima chamada de rede."""
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from app.models.schemas import HistoryResponse, TransactionRecord


class DuplicatePayment(Exception):
    """A tentativa ou o saque já foi reservado."""


def _path() -> Path:
    configured = os.getenv("CASHPIX_REVIEW_JOURNAL_PATH", "").strip()
    volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    railway = bool(os.getenv("RAILWAY_ENVIRONMENT_ID"))
    if railway and (not volume or not Path(volume).is_dir()):
        raise OSError("Configure o volume persistente do diário de Pix.")
    if configured:
        path = Path(configured)
    elif volume:
        path = Path(volume) / "cashpix-review.sqlite3"
    else:
        path = Path.home() / ".api-pix" / "cashpix-review.sqlite3"
    if str(path) == ":memory:":
        raise OSError("O diário precisa de um arquivo persistente.")
    if railway and not path.resolve().is_relative_to(Path(volume).resolve()):
        raise OSError("O diário precisa ficar no volume persistente.")
    return path


@contextmanager
def _connection():
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS pix_payments (
            client TEXT NOT NULL, id TEXT NOT NULL, withdrawal_id TEXT,
            type TEXT NOT NULL, amount TEXT NOT NULL, payment_method TEXT NOT NULL,
            key_type TEXT, key_value TEXT, person_id TEXT, account_id TEXT,
            receiver_name TEXT, receiver_bank TEXT, timestamp TEXT NOT NULL,
            status TEXT NOT NULL, pix_id TEXT NOT NULL DEFAULT '',
            cart_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (client, id)
        )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS pix_open_withdrawal
                      ON pix_payments(client, withdrawal_id)
                      WHERE withdrawal_id IS NOT NULL AND status <> 'failed'""")
        db.execute("""CREATE INDEX IF NOT EXISTS pix_history
                      ON pix_payments(client, timestamp DESC)""")
        with db:
            yield db


def _has_legacy(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cashpix_purchases'"
    ).fetchone() is not None


def reserve(client: str, withdrawal: str | None, record: TransactionRecord):
    """As restrições também protegem contra concorrência entre processos."""
    with _connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if client == "cashpix" and _has_legacy(db) and db.execute(
            "SELECT 1 FROM cashpix_purchases WHERE attempt_id=? OR withdrawal_id=?",
            (record.id, withdrawal)
        ).fetchone():
            raise DuplicatePayment
        added = db.execute("""
            INSERT INTO pix_payments
            (client, id, withdrawal_id, type, amount, payment_method, key_type,
             key_value, person_id, account_id, timestamp, status)
            VALUES (:client, :id, :withdrawal, :type, :amount, :payment_method, :key_type,
                    :key_value, :person_id, :account_id, :timestamp, 'preparing')
            ON CONFLICT DO NOTHING
        """, dict(record.model_dump(), client=client, withdrawal=withdrawal))
        if added.rowcount != 1:
            raise DuplicatePayment


def release_preparation(client: str, attempt: str):
    with _connection() as db:
        db.execute("DELETE FROM pix_payments WHERE client=? AND id=? AND status='preparing'",
                   (client, attempt))


def submitting(client: str, attempt: str, cart: str, pix: str):
    with _connection() as db:
        change = db.execute("""
            UPDATE pix_payments SET status='processing', cart_id=?, pix_id=?
            WHERE client=? AND id=? AND status='preparing'
        """, (cart, pix, client, attempt))
        if change.rowcount != 1:
            raise sqlite3.IntegrityError("Reserva indisponível.")


def save_run(client: str, attempt: str, run: str):
    with _connection() as db:
        change = db.execute("""
            UPDATE pix_payments SET run_id=?
            WHERE client=? AND id=? AND status='processing' AND run_id=''
        """, (run, client, attempt))
        if change.rowcount != 1:
            raise sqlite3.IntegrityError("Tentativa indisponível.")


def finish(client: str, attempt: str, status: str, name=None, bank=None) -> str:
    """Uma consulta atrasada não pode desfazer uma conclusão já registrada."""
    stored = "aprovado" if status == "completed" else status
    with _connection() as db:
        db.execute("""
            UPDATE pix_payments SET
                status=CASE WHEN status IN ('aprovado', 'failed') THEN status ELSE ? END,
                receiver_name=COALESCE(?, receiver_name), receiver_bank=COALESCE(?, receiver_bank)
            WHERE client=? AND id=? AND run_id<>''
        """, (stored, name, bank, client, attempt))
        row = db.execute("SELECT status FROM pix_payments WHERE client=? AND id=?",
                         (client, attempt)).fetchone()
        if not row:
            raise sqlite3.IntegrityError("Tentativa indisponível.")
        return "completed" if row["status"] == "aprovado" else row["status"]


def review_refs(attempt: str, withdrawal: str, amount: str):
    with _connection() as db:
        row = db.execute("""
            SELECT cart_id, run_id, pix_id, 0 AS legacy FROM pix_payments
            WHERE client='cashpix' AND id=? AND withdrawal_id=? AND amount=?
        """, (attempt, withdrawal, amount)).fetchone()
        if not row and _has_legacy(db):
            row = db.execute("""
                SELECT cart_id, run_id, pix_id, 1 AS legacy FROM cashpix_purchases
                WHERE attempt_id=? AND withdrawal_id=? AND amount=?
            """, (attempt, withdrawal, amount)).fetchone()
        return row


def history(client: str, limit: int, offset: int) -> HistoryResponse:
    with _connection() as db:
        db.execute("BEGIN")
        total = db.execute("SELECT COUNT(*) FROM pix_payments WHERE client=?", (client,)).fetchone()[0]
        rows = db.execute("""
            SELECT * FROM pix_payments WHERE client=?
            ORDER BY timestamp DESC, rowid DESC LIMIT ? OFFSET ?
        """, (client, limit, offset))
        return HistoryResponse(total=total, transactions=[TransactionRecord(**dict(r)) for r in rows])
