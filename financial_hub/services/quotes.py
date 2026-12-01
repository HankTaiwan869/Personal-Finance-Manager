from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, sessionmaker

from ..exceptions import ProviderError
from ..models import Portfolio, Quote, Security, Transaction
from ..providers.base import SecuritiesProvider


@dataclass(frozen=True, slots=True)
class RefreshResult:
    refreshed: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]


def _decimal_close(value: object) -> Decimal:
    try:
        close = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError) as error:
        raise ProviderError(
            "The quote provider returned a malformed closing price."
        ) from error
    if not close.is_finite() or close <= 0:
        raise ProviderError("The quote provider returned a non-positive closing price.")
    return close


def sync_security_master(session: Session, provider: SecuritiesProvider) -> int:
    records = provider.security_master()
    for item in records:
        statement = (
            insert(Security)
            .values(
                symbol=item.symbol,
                name_zh=item.name_zh,
                exchange=item.exchange,
                security_type=item.security_type,
                active=True,
            )
            .on_conflict_do_update(
                index_elements=[Security.symbol],
                set_={
                    "name_zh": item.name_zh,
                    "exchange": item.exchange,
                    "security_type": item.security_type,
                    "active": True,
                },
            )
        )
        session.execute(statement)
    return len(records)


def refresh_prices(
    factory: sessionmaker[Session],
    provider: SecuritiesProvider,
    cycle_date: date,
    portfolio_id: int | None = None,
) -> RefreshResult:
    with factory() as session:
        query = select(Security).join(
            Transaction, Transaction.security_id == Security.id
        )
        if portfolio_id is None:
            query = query.join(
                Portfolio, Transaction.portfolio_id == Portfolio.id
            ).where(Portfolio.archived_at.is_(None))
        else:
            query = query.where(Transaction.portfolio_id == portfolio_id)
        securities = [
            (security.id, security.symbol)
            for security in session.scalars(query.distinct().order_by(Security.symbol))
        ]
    return refresh_security_quotes(factory, provider, cycle_date, securities)


def refresh_security_quotes(
    factory: sessionmaker[Session],
    provider: SecuritiesProvider,
    cycle_date: date,
    securities: list[tuple[int, str]],
    *,
    end_date: date | None = None,
) -> RefreshResult:
    refreshed: list[str] = []
    failed: list[tuple[str, str]] = []
    for security_id, symbol in securities:
        try:
            if end_date is None:
                quote = provider.latest_quote(symbol, cycle_date - timedelta(days=10))
            else:
                start_date = end_date - timedelta(days=30)
                quote = provider.latest_quote(symbol, start_date, end_date=end_date)
                if not start_date <= quote.market_date <= end_date:
                    raise ProviderError(
                        "The close is outside the requested date range."
                    )
            close = _decimal_close(quote.close)
            with factory.begin() as session:
                statement = (
                    insert(Quote)
                    .values(
                        security_id=security_id,
                        market_date=quote.market_date,
                        refresh_cycle_date=cycle_date,
                        close=close,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            Quote.security_id,
                            Quote.market_date,
                        ],
                        set_={
                            "close": close,
                            "refresh_cycle_date": cycle_date,
                            "fetched_at": func.now(),
                        },
                    )
                )
                session.execute(statement)
            refreshed.append(symbol)
        except Exception as error:  # noqa: BLE001 - isolate provider failures per symbol
            failed.append((symbol, str(error)))
    return RefreshResult(tuple(refreshed), tuple(failed))
