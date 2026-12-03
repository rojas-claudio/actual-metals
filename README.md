# actual-metals

Tracks the value of a physical precious metals stack (gold, silver, platinum, palladium)
in Actual Budget using live spot prices, with one **off-budget** account per metal.

Each run totals the fine troy ounces in `holdings.yml` and multiplies them by the live spot price
from [gold-api.com](https://gold-api.com), which is free and needs no API key.
For each metal, it compares that value with the metal's account balance in Actual and posts one
cleared "Market value adjustment" transaction for the difference. Over time, Actual's net worth report
builds up a history from these adjustments.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env                    # then fill it in
cp holdings.example.yml holdings.yml    # then list what you own
chmod 600 .env
```

```sh
.venv/bin/python sync.py --value-only   # value the stack; doesn't touch Actual
.venv/bin/python sync.py --dry-run      # read both sides, write nothing
.venv/bin/python sync.py                # create the account / post the adjustment
```

The first real run creates an off-budget account for each metal you hold (`Gold`, `Silver`,
`Platinum`, `Palladium`), each with its starting balance. If an account with that name already
exists, the script uses it instead. To rename the accounts, set `ACTUAL_ACCOUNT_FORMAT` (for example
`{Metal} Bullion`) or a per-metal override such as `ACTUAL_ACCOUNT_GOLD` in `.env`.

If you sell all of a metal, its account is adjusted down to $0 rather than left at the old value.
This only applies to off-budget accounts, so an unrelated on-budget account with the same name
(such as a "Platinum" credit card) is never touched.

## Holdings

`holdings.yml` (git-ignored) lists each item: `metal`, `quantity`, the `weight` of one piece,
its `unit` (`ozt`, `g` or `kg`), and optionally its `purity`. See `holdings.example.yml`.

- When the stamped weight is already the fine content ("1 OZ .999 FINE SILVER"), leave
  `purity` at its default of 1.
- When `weight` is the gross weight (for example 90% junk silver), set `purity`.

When you buy or sell, edit the file. The next run moves the account balance to match.

## Schedule

cron (every 4 hours):

```cron
0 */4 * * *  cd /path/to/actual-metals && .venv/bin/python sync.py >> sync.log 2>&1
```

## Notes

- Prices are **spot (melt) value** in USD. They don't include dealer premiums, and they
  aren't what a dealer such as APMEX would pay you. apmex.com blocks automated requests and
  has no public API, so the script uses gold-api.com instead.
- The network is limited to an allowlist: first only `api.gold-api.com`, then only your
  `ACTUAL_URL` host.
- Each run posts at most one transaction per account, and posts none when the balances already match.
  Running it often is safe, but every price change produces its own adjustment.
- If you edit the account by hand in Actual, the next run fixes the difference.
