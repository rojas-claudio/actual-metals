#!/usr/bin/env python3
"""Sync the melt value of a physical precious metals stack into an Actual Budget off-budget account.

Each run:
  1. Reads your holdings from holdings.yml and totals the fine troy ounces of each metal.
  2. Fetches live spot prices from gold-api.com (free, no API key).
  3. Opens the Actual budget and finds (or creates) an off-budget tracking account.
  4. Posts one "market value adjustment" transaction for the difference between
     the stack's current value and the account's balance in Actual.

Run it on a schedule (cron/launchd) to build up a net worth history in Actual.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import socket
import sys
import urllib.request
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import urlparse

import yaml
from actual import Actual
from actual.queries import create_account, create_transaction, get_account
from dotenv import load_dotenv

log = logging.getLogger("actual-metals")
CENT = Decimal("0.01")

PRICE_API_HOST = "api.gold-api.com"
PRICE_API_URL = f"https://{PRICE_API_HOST}/price/{{symbol}}"

METALS = {  # metal name -> gold-api.com symbol
    "gold": "XAU",
    "silver": "XAG",
    "platinum": "XPT",
    "palladium": "XPD",
}
GRAMS_PER_TROY_OZ = Decimal("31.1034768")
UNIT_TO_OZT = {
    "ozt": Decimal(1),
    "oz": Decimal(1),  # bullion "oz" always means troy ounces
    "g": 1 / GRAMS_PER_TROY_OZ,
    "kg": 1000 / GRAMS_PER_TROY_OZ,
}

# ------------------------------------------------------------------ network allowlist
#
# Same guard as actual-robinhood: every outbound connection resolves its hostname through
# socket.getaddrinfo, so wrapping it means only allowlisted hosts can be reached.
#   - Price phase:  only api.gold-api.com (before any Actual credentials are used)
#   - Actual phase: only the ACTUAL_URL host

_allowed_hosts: tuple[str, ...] = ()
_real_getaddrinfo = socket.getaddrinfo


class BlockedHostError(PermissionError):
    pass


def _guarded_getaddrinfo(host, *args, **kwargs):
    name = (host.decode() if isinstance(host, bytes) else str(host)).rstrip(".").lower()
    if name not in _allowed_hosts:
        raise BlockedHostError(f"Blocked connection to {name!r}; allowed hosts: {_allowed_hosts}")
    return _real_getaddrinfo(host, *args, **kwargs)


def allow_only(*hosts: str) -> None:
    global _allowed_hosts
    _allowed_hosts = tuple(h.lower() for h in hosts)
    log.debug("Network allowlist: %s", _allowed_hosts)


socket.getaddrinfo = _guarded_getaddrinfo  # active from import time; empty list = no network


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name, default)
    if required and not value:
        sys.exit(f"Missing required environment variable: {name}")
    return value


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------- holdings


@dataclass
class Holding:
    name: str
    metal: str
    quantity: Decimal
    weight: Decimal
    unit: str
    purity: Decimal

    @property
    def fine_ozt(self) -> Decimal:
        return self.quantity * self.weight * UNIT_TO_OZT[self.unit] * self.purity


def load_holdings(path: Path) -> list[Holding]:
    if not path.exists():
        sys.exit(f"Holdings file not found: {path} (copy holdings.example.yml to get started)")
    data = yaml.safe_load(path.read_text()) or {}
    items = data.get("holdings") or []
    if not isinstance(items, list):
        sys.exit(f"{path}: 'holdings' must be a list")

    holdings = []
    for i, item in enumerate(items, 1):
        where = f"{path} holding #{i} ({item.get('name', 'unnamed')!r})"
        metal = str(item.get("metal", "")).lower()
        unit = str(item.get("unit", "ozt")).lower()
        if metal not in METALS:
            sys.exit(f"{where}: metal must be one of {', '.join(METALS)}")
        if unit not in UNIT_TO_OZT:
            sys.exit(f"{where}: unit must be one of {', '.join(UNIT_TO_OZT)}")
        try:
            h = Holding(
                name=str(item.get("name") or f"{metal} #{i}"),
                metal=metal,
                quantity=Decimal(str(item.get("quantity", 1))),
                weight=Decimal(str(item["weight"])),
                unit=unit,
                purity=Decimal(str(item.get("purity", 1))),
            )
        except KeyError:
            sys.exit(f"{where}: 'weight' is required")
        except ArithmeticError:
            sys.exit(f"{where}: quantity, weight and purity must be numbers")
        if h.quantity < 0 or h.weight <= 0 or not (0 < h.purity <= 1):
            sys.exit(f"{where}: need quantity >= 0, weight > 0 and 0 < purity <= 1")
        holdings.append(h)
    return holdings


def total_ozt(holdings: list[Holding]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for h in holdings:
        totals[h.metal] = totals.get(h.metal, Decimal(0)) + h.fine_ozt
    return {m: oz for m, oz in totals.items() if oz > 0}


# ------------------------------------------------------------------------------ prices


def spot_price(metal: str) -> Decimal:
    """Current USD spot price per troy ounce from gold-api.com."""
    url = PRICE_API_URL.format(symbol=METALS[metal])
    req = urllib.request.Request(url, headers={"User-Agent": "actual-metals/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)
    price = Decimal(str(data.get("price") or 0))
    if price <= 0 or data.get("currency", "USD") != "USD":
        raise RuntimeError(f"Unexpected price response for {metal}: {data!r}")
    log.debug("%s spot $%s (updated %s)", metal, price, data.get("updatedAt"))
    return price


def stack_value(ounces: dict[str, Decimal]) -> tuple[Decimal, dict[str, str]]:
    """Return (total, per-metal description) of the stack's melt value in USD."""
    total = Decimal(0)
    detail = {}
    for metal, oz in ounces.items():
        price = spot_price(metal)
        value = to_money(oz * price)
        total += value
        detail[metal] = f"{oz:,.4f} ozt @ ${price:,.2f} = ${value:,.2f}"
    return total, detail


# ------------------------------------------------------------------------------ Actual


def sync_to_actual(value: Decimal, detail: dict[str, str], dry_run: bool) -> None:
    account_name = env("ACTUAL_ACCOUNT", "Precious Metals")
    payee = env("ACTUAL_PAYEE", "Precious Metals")
    summary = "; ".join(f"{metal} {text}" for metal, text in detail.items())

    with Actual(
        base_url=env("ACTUAL_URL", required=True),
        password=env("ACTUAL_PASSWORD", required=True),
        file=env("ACTUAL_BUDGET", required=True),  # budget name or sync ID
        encryption_password=env("ACTUAL_ENCRYPTION_PASSWORD") or None,
        data_dir=env("ACTUAL_DATA_DIR") or None,
    ) as actual:
        account = get_account(actual.session, account_name)

        if account is None:
            log.info("Creating off-budget account %r with balance $%s", account_name, f"{value:,.2f}")
            if dry_run:
                return
            create_account(actual.session, account_name, initial_balance=value, off_budget=True)
            actual.commit()
            return

        if not account.offbudget:
            log.warning("Account %r is ON budget; adjustments will affect your budget.", account_name)

        current = to_money(account.balance)
        diff = value - current
        log.info("Actual balance $%s -> stack value $%s (diff %+.2f)",
                 f"{current:,.2f}", f"{value:,.2f}", diff)

        if abs(diff) < CENT:
            log.info("Already in sync; nothing to do.")
            return
        if dry_run:
            log.info("Dry run: not writing adjustment.")
            return

        create_transaction(
            actual.session,
            date=dt.date.today(),
            account=account,
            payee=payee,
            notes=f"Market value adjustment ({summary})",
            amount=diff,
            cleared=True,
        )
        actual.commit()
        log.info("Posted adjustment of %+.2f", diff)


# -------------------------------------------------------------------------------- main


def main() -> None:
    here = Path(__file__).parent
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="read both sides but write nothing")
    parser.add_argument("--value-only", action="store_true",
                        help="print the stack's value and exit without contacting Actual")
    parser.add_argument("--env-file", default=str(here / ".env"))
    args = parser.parse_args()

    load_dotenv(args.env_file)
    logging.basicConfig(
        level=env("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    holdings = load_holdings(Path(env("HOLDINGS_FILE", str(here / "holdings.yml"))))
    ounces = total_ozt(holdings)
    if not ounces:
        sys.exit("No holdings with a positive quantity; nothing to value.")

    actual_host = None
    if not args.value_only:
        actual_host = urlparse(env("ACTUAL_URL", required=True)).hostname
        if not actual_host or actual_host.lower() == PRICE_API_HOST:
            sys.exit(f"ACTUAL_URL host {actual_host!r} is invalid")

    # Phase 1: price API only.
    allow_only(PRICE_API_HOST)
    value, detail = stack_value(ounces)
    for metal, text in detail.items():
        log.info("%s: %s", metal.capitalize(), text)
    log.info("Stack total: $%s", f"{value:,.2f}")
    if args.value_only:
        return

    # Phase 2: Actual only.
    allow_only(actual_host)
    sync_to_actual(value, detail, args.dry_run)


if __name__ == "__main__":
    main()
