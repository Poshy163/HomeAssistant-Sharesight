# Home Assistant Sharesight Integration

![Project Stage](https://img.shields.io/badge/project%20stage-in%20production-green.svg?style=for-the-badge)
![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)

Monitor your [Sharesight](https://www.sharesight.com/) investment portfolio directly from Home Assistant. Track portfolio value, daily/weekly/financial-year performance, per-market breakdowns, holdings, dividends, trades, contributions, and more.

**Key features:**
- OAuth2 authentication — no API keys stored in YAML
- Automatic portfolio discovery — select your portfolio from a dropdown during setup
- Per-market devices — each exchange in the performance report's market
  sub-totals (ASX, NYSE, LSE, etc.) gets its own HA device
- Cash account tracking — including Xero-linked accounts
- Auto-discovery of new market-allocation groups and cash accounts from refreshed portfolio data
- Dividend calendar — received and announced dividends as a native HA calendar entity
- Capital gains tax (CGT) sensors for Australian portfolios — realised FY + unrealised positions
- Benchmark comparison — track your excess return against the benchmark configured in Sharesight
- Per-holding fundamentals (P/E, EPS, NTA, sector, industry), dividend income, yield-on-cost and average buy price
- Sector & industry allocation breakdown — a diversification lens beyond markets
- Account device — plan tier, member-since, and a subscription-lapse alert (binary sensor)
- Watchlist overview plus per-instrument live price and day-change, where your Sharesight API access exposes it
- Long-term statistics backfill — imports available portfolio value history and recent 7/30-day value changes where the API supplies the required baseline (opt-out in options)
- On-demand holding value history and instrument price history, with bounded date ranges
- Response services — pull a portfolio summary, holdings or income into scripts/templates, generate an on-demand performance report, fetch per-instrument fundamentals, or mint a one-minute single-sign-on login link
- Activity events & device triggers — automate on new trades, dividends, holdings opened/closed, cash transactions and the daily-close rollover
- Portfolio analytics — concentration (HHI), effective number of holdings, weighted yield/PE, foreign-currency exposure, cash drag and stale-price count
- All-time performance & forward income — lifetime value/return including sold positions, plus projected forward dividend income and yield
- Value-trend & label sensors — 7-day / 30-day portfolio value change (with a sparkline series), plus value and portfolio share per Sharesight label
- Supports both standard and Edge (developer) API accounts
- Portfolio balance history with drawdown, high-water mark and annualised volatility, including the effect of deposits and withdrawals
- Allocation by currency and by asset type, alongside the existing market, sector, industry and label breakdowns
- Tax-loss harvesting figures for Australian portfolios — harvestable unrealised loss, loss-parcel count, claimable loss and the CGT concession rate
- Optional longer performance windows — 3 month, 6 month, 1 / 3 / 5 year
- Honest staleness reporting — a **Data Stale** binary sensor and an accurate "Last Successful Update", so you can tell held-over numbers from live ones
- Multiple portfolio support — add the integration once per portfolio

**Compatibility:** Home Assistant 2026.10.0 or later. Device metadata is also ready
for the `DeviceInfo` dataclass introduced in 2026.11. The integration declares the
**Finance** catalog category and includes local Sharesight brand images.

---

## Upgrading to 2.8.2

Home Assistant can show your main portfolio after validating its details,
the portfolio list and the current performance report. Other periods, cash
activity, tax reports and comparison data load in the background. Some
entities may briefly show unknown during startup. Diagnostics report the
time to first setup, normal reports and optional comparisons separately under
`coordinator.startup_seconds` as `setup`, `normal_ready` and `ready`. Dated
opening values may finish independently. Check `opening_values_pending`,
`startup_pending`, `stale_sources` and
`source_age_seconds` before using a partial snapshot in an automation.

Existing options carry over. The two new report options are off by default.
Enable either under **Settings → Devices & services → Sharesight → Configure**.
Broker value and weight appear on the Diversity device. The Benchmark device
compares two indices on a common observation date over the last 30 calendar
days. Both start at 10,000 points. The difference is in index points, distinct
from the existing percentage return sensors. A benchmark must be configured
in Sharesight. Each option adds at most one report to a normal slow refresh.

Cash accounts can expose income after fees, currency gain, total return and
return percentage when supplied by Sharesight. These additional sensors and
the next maturity date and 30/90-day maturity counts are disabled by default.
Enable the ones you need in the entity registry. The maturity sensors also
require the custom investment option. Existing cash devices keep their IDs
when the account match is unambiguous. The registry also offers optional
per-holding unconfirmed transaction counts, a plan-limited holdings count and
price timestamp coverage. Brokerage for closed positions uses each holding ID
to look up the currency in the all-time report. Ambiguous fees stay unknown.

Cached summary, holdings and income actions include a `freshness` object.
An expired snapshot or a failed action now raises a Home Assistant error.
Review scripts that checked a top-level `error` field. Partial report results
can still contain errors for individual sections.

## Upgrading to 2.6

Existing portfolios keep their per-holding and extended-performance settings.
New installations start with both options off. You can enable either under
**Settings → Devices & services → Sharesight → Configure**. Dividend coverage
includes payments still outstanding after their ex-date. The integration merges
forward payment-date and ex-date queries, adding one V2 payouts read every 12 polls.
Foreign dividends use portfolio currency consistently, and metrics without
the necessary cash or exchange-rate data can show as unknown.

Automatic device cleanup counts fresh source responses. Matching existing
holdings retain their Home Assistant identity when the provider supplies a
stable holding ID. A legacy ticker that matches two listings keeps its original
history. Each listing gets its own entity for future readings. For actions
that take a holding, use the exchange-qualified ticker (such as `ASX:ABC`)
when the same symbol trades on more than one market.

The login-link and raw financial export actions require
administrator access. Check any dashboard or script that requests these actions
on behalf of a signed-in user.

## Upgrading to 2.5

**Home Assistant 2026.10.0 or later is required.** Version 2.5 uses the current
device ownership APIs and Home Assistant's translated OAuth setup errors and
shared config-flow messages. A missing or rejected credential now follows
Home Assistant's retry or reauthentication decision, with account-specific
guidance retained in Repairs. Existing device identifiers, entity IDs, history
and portfolio nesting are preserved.

The new `sharesight.get_labels` response action reads label names, colors and
holding/portfolio membership using the newly public V3 label endpoints. It runs
only when called. It does not add background polling or modify your labels.
See the [October API review](docs/api-review-2026-10-22.md) for verified upstream
changes and other existing API capabilities.

## Upgrading to 2.3

- **New weight and identity sensors.** Every market device gains a *Portfolio
  weight* sensor, and every holding device gains *Portfolio weight*, *Name* and
  *Market* sensors. They appear on the next poll; no existing entity, unique
  ID or recorded history changes.
- **More all-time and portfolio data.** The All-Time device gains capital,
  dividend and currency gain (incl. sold), a closed-positions count and the
  realised return of those exits. The portfolio device gains the sale
  allocation method and CGT discount setting. Per-holding sector, industry and
  instrument type now read from the holding row itself, so they stay available
  when the optional instrument feed is unreachable.
- **Translated setup errors.** A deleted or inaccessible portfolio, a rejected
  token and a missing application credential now show Home Assistant's
  translated message on the integrations page instead of raw text.
- **Companion client.** `SharesightAPI` 1.6.0 adds typed models for every
  payload this integration consumes plus typed helpers for the watchlist,
  sharechecker, cost-base, portfolio-value, instrument-price and login-link
  routes. The integration only uses the client's generic request helpers, so
  it keeps requiring the published 1.5.0 until 1.6.0 reaches PyPI; both
  versions behave identically here.

## Upgrading to 2.2

- **Per-holding entities became an explicit option.** The family adds about 35
  entities per live holding (roughly 875 entities for a 25-holding portfolio),
  so it can be switched off under **Configure**. It defaulted on in 2.2, and
  config-entry minor-version migration records the historical enabled setting
  for upgraded entries, keeping every existing entity, entity ID, automation
  and recorder history intact.
- Portfolio, market, cash, income, tax, benchmark, allocation and analytics
  entities remain enabled independently of this option.

## Upgrading to 2.1

**2.1 is a correctness and resilience release. No entity IDs change and no
reconfiguration is needed — but several sensors will start reporting different
(correct) numbers, and a few that were permanently Unknown will come alive.**

### Numbers that change because they were wrong

| Sensor | Was | Now |
|--------|-----|-----|
| Financial Year * | Only correct for a 30 June financial year. A calendar-year (`12-31`) portfolio got a window **entirely in the future** for seven months of every year | The window containing today, for any financial year end |
| Total Sell Value, Average Sell Value | Negative — Sharesight signs a sale's value negatively and it was summed as-is | The magnitude |
| Net Trade Flow | Buys **plus** sells | Buys **minus** sells |
| Largest Trade Value / Symbol | Could never be a sale | Ranks by magnitude, so a sale can win |
| Total Brokerage, per-holding Brokerage Paid | Mixed AUD/USD/GBP/… added together and labelled as one currency | Converted with each trade's own exchange rate |
| Total Dividend Income and every payout total | Same problem: foreign dividends summed unconverted | Converted with each payout's own exchange rate |
| Total Tax Credits | Always Unknown — read a field the API has never returned | Franking credits |
| Total Capital Gains Distributions | Always Unknown — same reason | Discounted + non-discounted distributions |
| Benchmark Capital Gain % | Always Unknown — read the *documented* field name, not the one the API returns | The live field |
| Total / Net Contributions | Silently dropped broker-synced deposits whose type is null | Classified by the sign of the amount when untyped, and trade/dividend settlements excluded |
| Dividends Received (Cash) | Always $0 — matched a transaction type Sharesight does not emit | Rows linked to a payout |
| Forward Annual Income, Income Next 30/90 Days | Projected income from positions **sold years ago**, and an announced payer lost the rest of its year | Only currently-held payers, and an announcement no longer cancels the remaining run rate |
| Weighted Dividend Yield | Non-payers dropped from the denominator, inflating the figure | Non-payers count as 0% |
| Weighted P/E | Arithmetic mean, often over a sliver of the portfolio | Harmonic mean, suppressed below 50% coverage (with a P/E Coverage diagnostic) |
| Foreign Currency Exposure | 0% whenever an optional endpoint was unavailable | Read from the holding rows, which always carry the currency |
| Stale Price Count | A confident 0 when there was no price data at all | Unknown, with a coverage diagnostic |
| Holding price / average buy price | Labelled in the *portfolio* currency | Labelled in the *instrument's* currency |
| Every monetary sensor, on a multi-portfolio account | Took the currency of whichever portfolio the API listed first | This portfolio's currency |
| Top Market 1–5 | Actually reported **industry** groups — the diversity call omitted `grouping`, whose API default is industry | Market groups |
| Last Successful Update | Stamped "now" even on polls that served held-over data | When the data was really fetched |

### New

- **Risk:** Maximum Drawdown, Current Drawdown, High Water Mark, Days Since
  High, Volatility (annualised), plus Benchmark Maximum Drawdown and Benchmark
  Return Over Drawdown — the last two were arriving on every poll and being
  thrown away.
- **Allocation:** Top Currency 1–3 and Top Asset Type 1–3 (name + percent) with
  counts, on the existing Sector Allocation device.
- **Tax (AU):** Harvestable Unrealised Loss, Harvestable Loss Parcels, CGT
  Claimable Loss, CGT Short/Long Term Losses, CGT Concession Rate.
- **Diagnostics:** Dividend Yield Coverage, P/E Coverage, and a **Data Stale**
  binary sensor.
- **Per item:** holding currency, watchlist absolute day change, per-label
  holding count.
- **All-Time (incl. sold)** no longer depends on Sharesight's internal totals
  route. The four sensors use a public performance report with
  `include_sales=true`, preferring V3 and falling back to the equivalent V2
  route only for a route/version mismatch.
- **Options:** *Create per-holding entities* and *Add 3/6 month and 1/3/5 year
  windows*. These options originally defaulted on. Since 2.6 they default off
  for new installations. Upgraded entries keep their previous settings.
- **Portfolio identity is protected:** switching an existing entry to another
  portfolio would mint different device/entity identities and risk duplicate
  history. Add the other portfolio as a separate Sharesight entry.

### Behaviour

- **Failures are now bounded.** The integration still holds the last good
  numbers through a blip, but after roughly 30 minutes (or four poll intervals,
  whichever is longer) it gives up and marks entities unavailable rather than
  presenting hours-old figures as current. The **Data Stale** binary sensor
  says which is happening, and carries `fetched_at` / `age_seconds`.
- **Reauthentication actually fires.** A revoked token was previously mistaken
  for a network blip and retried forever. It now prompts you to re-authenticate
  — and reauthentication refuses a token from a Sharesight account that cannot
  see the portfolio.
- **Logs are bounded and actionable.** A failure is logged once at WARNING with
  `endpoint=…, status=…`; identical repeats drop to DEBUG until it recovers,
  which is then logged once at INFO. Per-row sensor calculation traces are not
  emitted on every refresh.
- **Diagnostics are compact and actually redacted.** The download used to
  reproduce the entire payload, including the account holder's name; it now
  reports bounded summaries instead of copying raw financial records.

Version 2.1 raised the minimum to Home Assistant 2026.7.4, whose `aiohttp`
requirement matched SharesightAPI 1.5.0. Version 2.5 requires 2026.10.0 or later.

---

## Upgrading to 2.0

**Version 2.0 modernises how devices and entities are presented in Home Assistant. Your data, history and automations are preserved — only display names and device layout change.**

- **Entity IDs are unchanged.** Every `sensor.…`, `binary_sensor.…`, `button.…`, `event.…` and `calendar.…` entity keeps the exact ID it had on 1.9.x, so dashboards, automations, templates and long-term statistics keep working with no edits. Only the human-readable *friendly names* change.
- **Names now derive from device + entity.** Entities use Home Assistant's modern naming: the displayed name is the **device name plus the entity name** (e.g. the *Sharesight Portfolio 123* device's value sensor now reads as "Sharesight Portfolio 123 Portfolio value"). This makes names consistent and translatable, and is why friendly names look different after upgrading even though the entity IDs did not move.
- **Nested device tree.** The per-category devices (Daily Performance, Holdings, Income, each market, each holding, Watchlist, Analytics, …) now nest **under the portfolio hub device** using Home Assistant's device-parent link. Open the portfolio device and you'll see the whole fleet as a tree instead of ~25 flat, separately-listed devices.
- **Diagnostics categorisation.** Low-signal metadata sensors (portfolio ID, update interval, access level, price-updated timestamps, "return is annualised", …) are now tagged as **Diagnostic**. They move into the *Diagnostic* section of their device and out of the main sensor list — they remain fully available and recordable.
- **Choose the data you need.** The [options table](#options) lists the defaults for new entries. You can also disable individual entities.

No reconfiguration is required: update, restart Home Assistant, and the devices re-parent and rename themselves on the next load. Because this changes displayed names and device organisation, it ships as a **major** version bump (2.0.0).

### Deleting stale devices

When you sell out of a holding, exit a market, or close a cash account, its per-item device is no longer refreshed. 2.0 lets you **delete such a device from the UI** (its three-dot menu → **Delete**) once it no longer appears in your current portfolio data. The portfolio hub and the fixed report/container devices can't be deleted this way, and a device that is still live (or that can't be confirmed stale because the integration is mid-refresh) is kept — so you can't accidentally remove an active device.

Retired **Market Hours** and **Exchange Rates** devices are the only fixed-device exception: explicitly deleting either in the UI is allowed because their upstream routes are no longer used and the integration will never recreate them. They are never automatically deleted.

Entities of a per-item device go **unavailable** as soon as their item leaves your portfolio — a holding sold, a market exited, a cash account closed, an instrument dropped from your watchlist, a label removed from the last holding carrying it. That is the cue that the device is ready to delete; previously they sat on *Unknown* indefinitely.

Prefer not to do it by hand? Turn on **Automatically delete devices for sold holdings** in the integration's **Options**. Each holding / market / cash-account device is then deleted on its own once its item has been missing from **three consecutive successful updates** — long enough to ride out a short Sharesight payload, and it never acts on an empty list, so a bad response can't wipe out live devices. The load that follows saving the option counts as the first, so expect the device to disappear about **two poll cycles (≈10 minutes)** after you enable it, not instantly. Restarting Home Assistant in the meantime restarts the count. It is off by default because deleting a device also deletes its entities and their recorded history; the portfolio hub and fixed report/container devices are never touched automatically. Buy back in later and the holding's device and entities come back on the next poll.

Sharesight sometimes leaves a sold holding in its performance report when the sale doesn't net to exactly zero (a residue such as `-0.00004` shares, worth nothing, flagged as an invalid position). The integration treats that as sold rather than as a live $0 holding, so the device is deletable and the ghost can't skew the holding count, smallest-holding or label sensors.

---

## Prerequisites

Before installing, you need to create an API application on Sharesight. **Note:** Sharesight API access is only available on paid plans (Standard, Premium or Business) and may need to be enabled for your account — if you can't create an API application or authorization fails, email `api@sharesight.com` to request access.

Once API access is enabled, create the application:

1. Log in to your Sharesight account at [portfolio.sharesight.com](https://portfolio.sharesight.com)
2. Navigate to **[API Settings](https://portfolio.sharesight.com/users/api_token)** (also accessible via your profile menu)
3. Click **Create New Application**
4. Fill in the details:
   - **Application Name:** `Home Assistant` (or anything you like)
   - **Redirect URI:** Your Home Assistant OAuth redirect URL. This is typically:
     ```
     https://my.home-assistant.io/redirect/oauth
     ```
     > If you access HA via a custom domain, use `https://YOUR_HA_DOMAIN:PORT/auth/external/callback` instead.
5. Click **Save** and note down your **Client ID** and **Client Secret** — you'll need these during setup.

---

## Installation

### Home Assistant 2026.11 and later

1. Open **Settings > Marketplace** and search for **Sharesight**.
2. Select **Install**. On a fresh installation, the Marketplace opens the Sharesight setup flow immediately.
3. Choose your account type and follow the prompts to connect your Sharesight application and select a portfolio. Restart Home Assistant after installing an update if prompted.

### Home Assistant 2026.10

1. Open **HACS**, search for **Sharesight**, then select **Download**.
2. Restart Home Assistant and open **Settings > Devices & services > Add integration > Sharesight**.

### Manual installation

1. Download the integration version you want to install.
2. Copy `custom_components/sharesight` into your Home Assistant `custom_components/` directory.
3. Restart Home Assistant and open **Settings > Devices & services > Add integration > Sharesight**.

---

## Setup

If the Marketplace opens the Sharesight setup flow, follow its prompts. To add
the application credentials and start setup manually, use these steps.

1. In Home Assistant, go to **Settings** → **Devices & Services** → **Application Credentials**
2. Click **Add Application Credentials** and select **Sharesight**
3. Enter the **Client ID** and **Client Secret** from the [Prerequisites](#prerequisites) step
4. Go to **Settings** → **Devices & Services** → click **+ Add Integration** → search for **Sharesight**
5. Choose the account type before authorising: **Standard** is correct for most
   users; choose **Developer** only if Sharesight has provisioned a sandbox
   account and you added its separate Edge application credential
6. You'll be redirected to the matching Sharesight host to **authorise** the connection — log in and click **Allow**
7. After returning to Home Assistant, **select your portfolio** from the dropdown list
8. Click **Submit** — the integration will create devices and sensors for your portfolio

> **Adding multiple portfolios:** Repeat steps 4–8 for each portfolio you want to monitor. Each portfolio gets its own set of devices.

---

## Sensors

For a compact source-to-platform view including default enablement and refresh
cadence, see the [entity coverage matrix](docs/entity-matrix.md).

All sensors are organized into separate HA devices by category. Data refreshes every **5 minutes** by default; you can change the poll interval (60–3600 seconds) in the integration's **Options**, along with the long-term-statistics backfill and the automatic removal of [devices for sold holdings](#deleting-stale-devices).

> **Tiered polling:** the headline value plus the day and week windows refresh on **every** poll, but the slower financial-year, year-to-date and one-month performance windows only re-fetch roughly **hourly** (every 12th poll) — so those period sensors update less often by design, keeping well inside the API rate limit. See [Polling, performance & the recorder](#polling-performance--the-recorder).

### Portfolio
| Sensor | Description |
|--------|-------------|
| Portfolio Value | Current total portfolio value |
| Capital Gain / Percent | Total capital gain and percentage |
| Total Gain / Percent | Total return including dividends |
| Currency Gain / Percent | Gain/loss from currency movements |
| Dividend Gain / Percent | Total dividend income gain |
| Cost Basis | Total amount invested |
| Unrealised Gain / Percent | Paper profit/loss on open positions |
| Annualised Return Percent | Annualised total return |
| Portfolio Start Value | Opening value when supplied by Sharesight |
| Value Change 7d / 30d | Portfolio value change over the last 7 / 30 days; the 30-day sensor carries the daily value series as a `series` attribute for ApexCharts / sparkline cards |
| Portfolio ID, User ID, Primary Currency, Portfolio Name, Financial Year End | Diagnostic info |

### Daily Performance
| Sensor | Description |
|--------|-------------|
| Daily Change Amount / Percent | Today's total change |
| Daily Capital / Currency / Dividend Gain (+ Percent) | Breakdown of today's change |
| Daily Start Value / End Value | Reported opening and current value today |

### Weekly Performance
| Sensor | Description |
|--------|-------------|
| Weekly Change Amount / Percent | This week's total change |
| Weekly Capital / Currency / Dividend Gain (+ Percent) | Breakdown of this week's change |
| Weekly Start Value / End Value | Reported opening and current value for the week |

### Financial Year
| Sensor | Description |
|--------|-------------|
| FY Change Amount / Percent | Financial year total change |
| FY Capital / Currency / Dividend Gain (+ Percent) | Breakdown of FY change |
| FY Annualised Return Percent | Annualised return for the FY |
| FY Start Value / End Value | Reported opening and current value for the financial year |

### Per-Market (one device per exchange, e.g. ASX, NYSE, LSE)
| Sensor | Description |
|--------|-------------|
| Value | Total value of holdings on this exchange |
| Capital / Total / Currency / Dividend Gain (+ Percent) | Gain breakdowns per market |
| Cost Basis | Total invested in this market |
| Annualised Return Percent | Annualised return for this market |
| Holding Count | Number of holdings on this exchange |
| Portfolio Weight | This market's share of the total portfolio value (holdings plus cash) |

These devices and the market-allocation figures come from the combined
performance report's market-grouped `sub_totals`; the integration does not call
the separate market-metadata endpoint.

### Holdings
| Sensor | Description |
|--------|-------------|
| Number of Holdings | Total count of holdings |
| Largest Holding (Symbol / Value / Percent) | Your biggest position |
| Smallest Holding (Symbol / Value) | Your smallest position |
| Top Gain (Symbol / Amount / Percent) | Best performing holding |
| Worst Gain (Symbol / Amount / Percent) | Worst performing holding |
| Positive / Negative Holdings Count | How many holdings are green vs red |
| Positive / Negative Holdings Percent | Share of holdings that are green vs red |
| Average / Median Holding Value | Central tendency of holding sizes |
| Total Holdings Value / Gain | Aggregate value and gain across holdings |
| Top 3 / Top 5 Holdings Percent | Concentration of portfolio in largest holdings |
| Unconfirmed Transactions | Trades awaiting confirmation |

### Cash Accounts
| Sensor | Description |
|--------|-------------|
| Cash Balance | Balance per cash account (including Xero) |

### Income / Dividends
| Sensor | Description |
|--------|-------------|
| Total Dividend Income | Total dividends received (accrual basis) |
| Number of Dividends | Count of dividend payments |
| Average / Largest Dividend Amount | Central tendency / record dividend |
| Largest Dividend Symbol | Holding that paid the largest single dividend |
| Last Dividend Date | Date of most recent dividend |
| Dividends Last 30 Days / YTD / Last 12 Months / Previous Year | Period-bucketed dividend totals |
| Dividends Received (Cash) | Actual dividends paid into cash accounts |
| Dividend Yield Percent (current / TTM) | Yield on portfolio value |
| Upcoming Dividends Count | Announced payouts awaiting payment, including those past their ex-date |
| Next Dividend (Date / Amount / Symbol) | Earliest upcoming payment date, using the ex-date when payment date is absent |
| DRP Reinvestment Count | Dividends reinvested via DRP |
| Total Gross Dividend Income | Pre-tax dividend total |
| Total Resident / Non-Resident Withholding Tax | Withholding tax aggregates |
| Total Tax Credits | Imputation / franking credits |
| Total Franked / Unfranked Amount | Franked vs unfranked split |
| Total Foreign Source Income | Income classified as foreign-source |
| Total Capital Gains Distributions | Capital gains distributed via dividends |
| Forward Annual Income | Projected next-12-month dividend income (announced payouts + trailing run-rate) |
| Forward Dividend Yield | Forward annual income as a percent of portfolio value |
| Income Next 30 / 90 Days | Dividends due within the next 30 / 90 days |
| Days Until Next Dividend | Days to the soonest upcoming ex-dividend / pay date |
| Announced Income Unpaid | Declared-but-not-yet-paid dividend total |
| **Dividend Calendar** (calendar entity) | Received + announced dividends as all-day calendar events, **plus a distinct all-day ex-dividend event** on each payout's ex-date (summary `<SYMBOL> ex-dividend`, with the pay date in the description) — use it in calendar cards or calendar-trigger automations |

### Tax (CGT) — Australian portfolios only
| Sensor | Description |
|--------|-------------|
| CGT Taxable Gain FY | Realised capital gains tax position for the current financial year |
| CGT Short / Long Term Gains FY | Realised gains split by holding period (long-term gains are concession-eligible) |
| CGT Losses FY | Realised losses available to offset |
| CGT Concession Amount FY | CGT discount applied to long-term gains |
| CGT Discounted / Non-Discounted Distributions FY | Capital gain distributions from funds/trusts |
| Unrealised CGT Taxable Gain | "If I sold everything today" tax exposure |
| Unrealised CGT Short / Long Term Gains / Losses | Unrealised gains split by holding period |
| Unrealised CGT Concession Amount | CGT discount that would apply today |

### Benchmark (requires a benchmark set on the portfolio in Sharesight)
| Sensor | Description |
|--------|-------------|
| Benchmark Name / Code | The configured benchmark instrument |
| Benchmark Total / Capital / Dividend / Currency Gain Percent | Benchmark performance since portfolio inception |
| Portfolio Excess Return vs Benchmark | Your total return minus the benchmark's (positive = beating it) |

### Sector & Industry Allocation
| Sensor | Description |
|--------|-------------|
| Top Sector 1–5 (Name / Percent / Value) | Your largest sector exposures (value-weighted) |
| Sector Count / Top 3 / Top 5 Sectors Percent | Sector diversification and concentration |
| Top Industry 1–2 (Name / Percent) / Industry Count | Finer industry breakdown |

### Currency & Asset-Type Allocation
| Sensor | Description |
|--------|-------------|
| Top Currency 1–3 Name / Percent | Value-weighted share of the portfolio priced in each currency |
| Currency Count | Distinct currencies held |
| Top Asset Type 1–3 Name / Percent | Share by instrument type (ordinary share, ETF, managed fund, …) |
| Asset Type Count | Distinct instrument types held |

> Both are derived from the holdings rows, so they work regardless of which
> optional endpoints your API access can reach. They live on the **Sector
> Allocation** device.

### Labels (only when your holdings carry Sharesight labels)
| Sensor | Description |
|--------|-------------|
| `<Label>` value | Total portfolio value carrying this label |
| `<Label>` percent | That value as a share of the whole portfolio |

> Labels are **non-exclusive** — a holding can carry several — so these percentages can sum to **more than 100%**. Each figure is the share of portfolio value carrying that label, not a slice of a mutually-exclusive pie. The Labels device (and its sensors) appear only when at least one holding has a label; if none do, nothing is created. The figures are derived in memory from already-fetched holdings.

### Analytics (concentration & quality, derived locally)
| Sensor | Description |
|--------|-------------|
| Concentration (HHI) | Herfindahl-Hirschman index of holding weights (higher = more concentrated) |
| Effective Number of Holdings | 1 / HHI — how many equally-weighted holdings your concentration is equivalent to |
| Weighted Dividend Yield | Value-weighted trailing dividend yield across holdings |
| Weighted P/E | Value-weighted price/earnings ratio (holdings that report a P/E) |
| Foreign Currency Exposure | Share of portfolio value held in non-base currencies |
| Cash Drag | Cash as a percent of total portfolio value |
| Stale Price Count | Holdings with a price timestamp more than three days old. The `price_timestamp_coverage_percent` attribute shows what percentage of holdings had a usable timestamp. |

Opening-value sensors use Sharesight's explicit opening balance when available.
Otherwise, an enabled period starting today uses yesterday's dated portfolio
valuation. An exact chart point can supply a provisional value while the
request runs. Sharesight sometimes revises a close after overseas markets
settle. The integration confirms yesterday's close on the next successful
poll, then checks it again on the first successful poll at least an hour
after the last attempt. A failed check leaves the last verified value in place.

For older dates, an exact chart point avoids a dated request. The day, week,
month, financial-year and calendar-year sensors share a single read per
distinct date. Up to five initial background reads run per portfolio day
or entry reload. Only yesterday's close is rechecked. A correction updates
current sensors and leaves earlier Recorder samples intact. Diagnostics under
`coordinator.previous_close_checks` count requests, verified results and
revisions for the current portfolio day since the entry loaded.

The integration checks the portfolio, date and any currency returned. It
skips pre-inception dates. Missing or ambiguous values stay unknown. Deposits
and withdrawals prevent inferring an opening balance from a gain.

### Portfolio balance history

| Sensor | Description |
|--------|-------------|
| Maximum Balance Drawdown | Largest peak-to-trough fall in balance during the window (%) |
| Current Balance Drawdown | How far the current balance sits below its peak (%) |
| Highest Portfolio Balance | Peak balance in the window |
| Days Since Highest Balance | Days since that peak |
| Balance Volatility (annualised) | Variation in balance changes scaled by the spacing of the observations |

Deposits and withdrawals affect these figures. The source window normally
covers about 45 days. For a comparison of investment performance over a common
period, use the `sharesight.get_performance_index` action.

### All-Time Performance (including sold positions)
| Sensor | Description |
|--------|-------------|
| All-Time Value (incl. sold) | Lifetime portfolio value from a V3 performance report requested from inception with sold positions included |
| All-Time Return (incl. sold) | Lifetime return including realised gains from exited holdings |
| All-Time Return Percent (incl. sold) | Lifetime return as a percentage |
| All-Time Capital / Dividend / Currency Gain (incl. sold) | The three components of that lifetime return, realised and unrealised |
| Closed Positions | How many holdings you have fully exited since inception |
| Closed Positions Realised Return | The lifetime total return (capital, dividends and currency) of those exited holdings |
| Return Is Annualised | Whether Sharesight annualised the above percentage (diagnostic) |

> The headline performance report omits fully-sold positions. This device uses
> a separate inception-to-today public performance window with
> `include_sales=true` to restore lifetime P&L.

### Account (from `my_user.json`)
| Sensor | Description |
|--------|-------------|
| Sharesight Plan / Plan Code | Your subscription tier (explains why plan-gated data may be absent) |
| Sharesight Member Since / Account Name | Profile info |
| Sharesight Subscription Status | Active / Expired / Cancelled |
| Subscription Problem (binary sensor) | **Turns on if your subscription lapses** — data silently goes stale otherwise; alert on this |

### Status Flags (binary sensors)
Derived from already-fetched data, these flags give you something concrete to automate against.

| Binary sensor | On when | Device |
|--------------|---------|--------|
| Has Unconfirmed Transactions | The portfolio has trades awaiting confirmation | Portfolio |
| Dividend Imminent | A held instrument goes ex-dividend within the next 3 days | Income |
| API Degraded | The Sharesight API is in a rate-limit / lockout cooldown (diagnostic — stays available during failures) | Portfolio |

> The **Subscription Problem** flag (on the Account device, above) is the other binary sensor — alert on it so you notice if data silently goes stale.

### Per-Holding (one device per open position)

Created when *Create per-holding entities* is enabled. The device is
named after the instrument's code, and the sensors below are joined by the
extras in the next table.

| Sensor | Description |
|--------|-------------|
| Value | Market value in the portfolio currency |
| Capital / Total / Currency / Dividend Gain (+ Percent) | Gain breakdowns for this holding |
| Cost Base | Value less capital gain, in the portfolio currency |
| Quantity | Units held |
| Price | Last price in the instrument's own currency |
| Annualised Return Percent | Annualised total return for this holding |
| Portfolio Weight | This holding's share of the total portfolio value (holdings plus cash) |
| Name | The instrument's full name (diagnostic) |
| Market | The exchange code the instrument trades on (diagnostic) |

### Per-Holding extras (added to each holding device)
| Sensor | Description |
|--------|-------------|
| PE Ratio / EPS / NTA | Fundamentals from Sharesight's instrument feed (null for many ETFs/funds) |
| Sector / Industry / Instrument Type | Classification metadata, read from the holding row itself so it stays available when the instrument feed is unreachable |
| Price Updated | When Sharesight last refreshed this instrument's price |
| Dividends TTM / Yield on Cost / Franking Credits TTM | Trailing-12-month income per holding |
| Last Dividend Amount / Date / Dividend Count | Per-holding dividend history |
| Average Buy Price / Brokerage Paid / Net Shares Traded | Volume-weighted cost and trade activity |
| Last Trade Date / Trade Count | Per-holding trade activity |

### Watchlist (availability depends on your Sharesight API access)
| Sensor | Description |
|--------|-------------|
| Watchlist Count / Up Today / Down Today / Average Change | Overview of instruments you watch but don't hold |
| Watchlist Top Gainer / Top Loser (+ percent) | Biggest daily movers on your watchlist |
| Watchlist `<CODE>` price / day change percent | Live price and today's percent change for each instrument on your watchlist (up to 50, all on the single Watchlist device; auto-discovered on each poll) |

> The watchlist uses a mobile-tagged Sharesight route. If the loaded account
> cannot reach it, the endpoint is parked without affecting the portfolio's
> public performance data.

### Diversity
| Sensor | Description |
|--------|-------------|
| Top Market 1–5 (Name / Percent / Value) | Your five largest market exposures |
| Diversity Group Count | Number of distinct market groups |
| Top 3 / Top 5 Markets Percent | Concentration of portfolio in largest markets |

These rankings use the same market-grouped performance `sub_totals` as the
per-market devices; they do not depend on the internal market-metadata route.

### Trades
| Sensor | Description |
|--------|-------------|
| Last Trade (Date / Symbol / Type / Value) | Details of your most recent trade |
| Last Buy (Date / Symbol / Value) | Details of your most recent buy trade |
| Last Sell (Date / Symbol / Value) | Details of your most recent sell trade |
| Total Trades / Buy Count / Sell Count | All-time trade counts |
| Trades Last 7 Days / 30 Days / YTD | Period-bucketed trade counts |
| Total Buy Value / Sell Value / Net Trade Flow | Aggregate trade values |
| Average Trade / Buy / Sell Value | Central tendency of trade sizes |
| Largest Trade (Symbol / Value) | Your biggest single trade |
| Total Brokerage | Sum of broker fees across all trades |
| Most Traded Symbol | Symbol with the highest trade count |
| Average Trades Per Month | Trading frequency since portfolio inception |

### Contributions
| Sensor | Description |
|--------|-------------|
| Total Contributions | Total cash deposited |
| Total Withdrawals | Total cash withdrawn |
| Net Contributions | Deposits minus withdrawals |
| Contribution / Withdrawal Count | Number of cash movements |
| Average Contribution Amount | Central tendency of deposit sizes |
| Last Contribution Date / Amount | Most recent cash movement |
| Net Investment Gain / Percent | Portfolio value minus net contributions |

### Diagnostics
| Sensor | Description |
|--------|-------------|
| Last Successful Update | When the data currently being served was actually fetched (not when a poll last returned) |
| Update Interval (s) | Current coordinator polling interval |
| Optional Endpoints On Cooldown | Count of endpoints temporarily parked after a failure |
| Dividend Yield Coverage / P/E Coverage | How much of the portfolio's value backs the weighted yield / P&nbsp;E figure |
| Portfolio Inception Date / Country / Owner / Access Level | Portfolio metadata |
| Portfolio Age (days) | Days since portfolio inception |
| Performance Calculation Method | How returns are calculated |
| Sale Allocation Method / CGT Discount Setting | The parcel-allocation rule (for example FIFO) and CGT discount rule Sharesight applies to this portfolio's tax reports |

---

## Options

**Settings → Devices & Services → Sharesight → Configure.** Defaults suit most
installations; nothing here needs to be understood to use the integration.

| Option | Default | What it does |
|--------|---------|--------------|
| **Poll interval (seconds)** | 300 | How often the portfolio is refreshed. Clamped to 60–3600; the shared request gate coordinates loaded portfolios against Sharesight's documented rate and concurrency limits |
| **Backfill portfolio value history** | On | Imports the source points returned by the inception-to-today value endpoint, which may thin older history. Also imports recent 7/30-day percentage changes from the detailed recent series when a real baseline exists. Preserves existing samples and currency metadata. Does not reconstruct historical drawdown, high-water marks, volatility, holdings, allocation, tax, fundamentals or watchlist values |
| **Automatically delete devices for sold holdings** | Off | See [Deleting stale devices](#deleting-stale-devices) |
| **Create per-holding entities** | Off for new portfolios | Adds about 35 entities per open holding. Existing entries retain their setting. |
| **Add 3/6 month and 1/3/5 year windows** | Off for new portfolios | Adds performance sensors for five additional windows. Existing entries retain their setting. |
| **Show custom investment maturities** | Off | Show all-day maturity events and register optional next-date and 30/90-day count sensors. |
| **Show allocation by broker** | Off | Add value and weight sensors for each broker from the grouped performance report. |
| **Compare 30-day return indices** | Off | Add portfolio index, benchmark index and point difference with an observation date. |

### Extended performance windows

With the option on, the Extended Performance device shows change amount and
percent, capital gain and percent, and dividend gain and percent for five windows.

| Device | Window |
|--------|--------|
| 3 Month / 6 Month | Calendar months back from today, day-clamped |
| 1 / 3 / 5 Year | Calendar years back, clamped to the portfolio's inception date so you never ask for data that cannot exist |

A window that would start on or before the inception date covers the whole
life of the portfolio, which is exactly what the All-Time report already
fetches. Such windows are served from that report instead of spending a second
heavy request on identical numbers.

---

## Which API version is used, and why

The integration deliberately mixes V2 and V3 rather than preferring the newer
one. The apiDoc **surface tag** is a better availability predictor than the
version number: many V3 endpoints are tagged for Sharesight's own web or mobile
apps and may return `403`, `404` or `406` when the route/version is unsupported
or the account lacks capability. The tags are not OAuth scopes or URL prefixes.

| Data | Source | Why |
|------|--------|-----|
| The combined report (value, gains, holdings, market sub-totals, cash) | **V3** `portfolios/{id}/performance` | Public tier; its response combines holdings with quantity, value and the full gain family |
| Period windows (day, week, month, YTD, FY) | **V3** `portfolios/{id}/performance`, with V2 fallback for a route/version mismatch | Keeps one response shape where V3 is available while retaining a public V2 equivalent |
| All-time including sold positions | **V3** `performance` with `include_sales=true`, with V2 fallback for a route/version mismatch | Public User API routes that include realised gains from exited positions |
| Payouts, trades, cash accounts, instruments, user | **V2** | No equivalent public V3 aggregate; similarly named V3 routes are often internal-tagged |
| Benchmark | **V3 internal-tagged** | V2 has none; capability-gated, and this is the only source of the drawdown figures |
| Value series and watchlist | **V3 mobile-tagged** | Each parks quietly when unavailable to the account/token |
| Per-market allocation | Combined performance `sub_totals` | No separate markets or exchange-rates route is polled |

**Fallbacks.** Only where the two sources are genuinely equivalent:

- All-time figures use the public inception-to-today performance window. The
  internal totals route is deliberately not called.
- Per-instrument cost figures prefer the public `holdings/{id}` route and fall
  back to the two mobile-tagged `average_purchase_price.json` /
  `cost_base.json` calls when the combined route is version-unavailable or
  omits the requested cost fields.
- Every optional endpoint falls back to **its own last good payload** while it
  is parked, for up to 12 hours, after which its sensors go unavailable rather
  than reporting something stale as current. A permanent `406` version mismatch
  is capability-gated for the loaded entry instead of being retried forever.

Fallbacks never hide an authentication or configuration error. A `401` or
revoked grant starts re-authentication; a permanently missing portfolio stops
setup and asks you to add its replacement as a new entry.

Full detail, including the exact parameters and the documented-vs-actual field
discrepancies, is in
[docs/sharesight-api-reference.md](docs/sharesight-api-reference.md). The
[complete endpoint usage inventory](docs/endpoint-usage.md) accounts for every
one of the 49 V2 and 104 V3 method/path combinations in the November definitions.

---

## Services

The integration registers 17 response actions. Use `response_variable` in a
script or automation, or select **Return response** in **Tools → Actions**.
Select the portfolio with `config_entry_id` or `device_id`. Both fields are
optional when only one portfolio is configured. A signed-in user must have
read access to every entity in the selected entry. Login links, raw exports
and consolidated reports require administrator access. Automations running as
Home Assistant retain access.

### On-demand reports and investment maturities

| Action | Inputs | Response |
|---|---|---|
| `sharesight.get_groups` | Portfolio target | Custom grouping IDs and names assigned to that portfolio |
| `sharesight.get_performance_index` | `start_date`, `end_date`. Optional grouping, custom group, benchmark and consolidation | Dates and labelled lines of index values. Sharesight starts the comparison at 10,000. Supplying a benchmark without a grouping selects `ungrouped`. |
| `sharesight.get_historical_valuation` | `balance_date`. Optional grouping, custom group, consolidation and sold holdings | Sharesight's dated valuation report, including its holdings and cash breakdown |
| `sharesight.get_historical_diversity` | `date`. Optional grouping, custom group and consolidation | The asset allocation report for the selected day |
| `sharesight.get_investment_maturities` | Portfolio target | Dated custom investments, ordered by maturity |
| `sharesight.get_coupon_rates` | Portfolio target and `investment_code` | Coupon rate history for one custom investment matched to this portfolio. Runs on demand. |

These actions make requests when called. Enabling the maturity calendar adds
a periodic request and displays all-day events in the existing Dividends
calendar. Report access depends on the connected Sharesight application and
portfolio.

### Holding value and instrument price history

`sharesight.get_holding_value_history` and `sharesight.get_instrument_price_history`
fetch history for a currently held symbol. For a ticker on multiple exchanges, supply `MARKET:CODE`, `CODE.MARKET`, or the `holding_key` from `sharesight.get_holdings`. Both require `symbol`, `start_date` and
`end_date`, plus the usual optional portfolio target. The inclusive range must
be at most 366 days and cannot extend beyond today.

```yaml
action: sharesight.get_holding_value_history
data:
  symbol: AAPL
  start_date: "2026-08-01"
  end_date: "2026-08-31"
response_variable: holding_history
```

The value action returns `symbol`, `start_date`, `end_date`, `currency`, `count`
and `points` containing `{date, value}` observations. Sharesight accepts only a
start date for this endpoint, so the integration filters the end date locally.
Missing days are not filled and source history may be thinned. `currency` is
null unless the response identifies it; instrument prices and holding values
must not be assumed to use the same currency. This action does not import
holding history into HA statistics.

Use the same fields with `sharesight.get_instrument_price_history` to receive
`prices`, `count`, `currency` and `has_more`. Price rows retain the source OHLC,
volume and last-traded fields. Only one bounded response is requested. Sharesight
documents a sampled series with a default of 1000 points, rather than page or
cursor controls. `has_more` reflects a next link when supplied; `false` does not
guarantee a complete or unsampled series. The integration does not follow
arbitrary next URLs.

Both actions make an on-demand request through the shared request budget and
cooldown controls. An entitlement or endpoint failure returns an `error` and
`status`, rather than an empty successful history. They add no polling requests.

### Current portfolio value

`sharesight.get_portfolio_value` fetches the current balance using Sharesight's
lightweight value endpoint and returns its source response. It accepts the usual
optional `config_entry_id` or `device_id`. Unlike `get_portfolio_summary`, this
performs a fresh request. The endpoint is entitlement-dependent; a refusal is
returned as an error without disrupting normal polling.

### `sharesight.get_labels`

Fetch label metadata from the public V3 API:

```yaml
action: sharesight.get_labels
data:
  label: Long term        # optional; omit to list every label
  consolidated: false     # optional; omit to use the API default
response_variable: portfolio_labels
```

The collection response contains `labels`; a named lookup contains `label`.
Both preserve API transaction and link metadata. Label fields include `id`,
`name`, `color`, `holding_ids` and `portfolio_ids`, where supplied. Use the exact
name, including spaces and case. Exact names `.` and `..` can only be retrieved
through the full collection because the client normalizes those URL segments.

This action makes one read through the shared request budget and cooldowns;
it adds no polling and does not modify labels. Endpoint errors remain error
responses rather than empty successful results. Availability depends on the
application's V3 access. Existing label-allocation sensors continue to derive
their values from the performance report's embedded holding labels.

### `sharesight.get_portfolio_summary`

Headline value, period gains, top/worst movers, cash and trailing dividend
income, read from the coordinator's existing data.

`contributors.day` and `contributors.week` identify the holdings with the highest
and lowest total gain in portfolio currency for each period. Each period includes
its report dates and the number of holdings with a usable gain (`ranked_count`).
The existing `top_mover` and `worst_mover` fields use capital gain over the main
report period.

```yaml
action: sharesight.get_portfolio_summary
data:
  config_entry_id: 1a2b3c4d5e6f7a8b9c0d   # optional with one portfolio
response_variable: summary
```

Response:

```yaml
value: 152340.55
day: { gain: 421.30, percent: 0.28 }
week: { gain: -180.10, percent: -0.12 }
month: { gain: 2110.00, percent: 1.4 }
ytd: { gain: 9800.00, percent: 6.9 }
fy: { gain: 12040.00, percent: 8.6 }
holding_count: 23
total_cash: 5120.00
top_mover: { symbol: CBA.ASX, amount: 210.5, percent: 1.9 }
worst_mover: { symbol: BHP.ASX, amount: -95.0, percent: -0.8 }
dividends_ttm: 4380.22
currency: AUD
```

### `sharesight.get_holdings`

The portfolio's holdings as a sortable, limitable list, read from the
coordinator's existing data.

Each holding includes its portfolio weight, unconfirmed transaction count, and
capital, payout, currency and total gains in both portfolio currency and percent.
Portfolio weight uses the total portfolio value including cash. A missing gain
is returned as `null`.

```yaml
action: sharesight.get_holdings
data:
  sort_by: total_gain        # highest total gain first, default is value
  limit: 5                   # optional
response_variable: holdings
```

Response:

```yaml
holdings:
  - symbol: CBA.ASX
    market: ASX
    value: 18240.0
    quantity: 120
    capital_gain: 2100.0
    capital_gain_percent: 13.0
    currency: AUD
count: 5
```

### `sharesight.get_income`

Trailing-twelve-month, calendar-year-to-date and next-30-day dividend income,
plus announced upcoming payouts, derived from the coordinator's existing data.

```yaml
action: sharesight.get_income
response_variable: income
```

Response:

```yaml
ttm: 4380.22
ytd: 2110.00
next_30d: 305.40
currency: AUD
upcoming:
  - symbol: VAS.ASX
    amount: 142.10
    currency: AUD
    native_amount: 142.10
    native_currency: AUD
    exchange_rate: 1.0
    ex_date: "2026-07-25"
    pay_date: "2026-08-14"
```

The aggregate values and each upcoming `amount` are denominated in the
portfolio `currency`. Upcoming rows also retain the API's `native_amount`,
`native_currency` and `exchange_rate`. If a foreign payout has no usable
exchange rate, `amount` is `null` rather than being silently relabelled as the
portfolio currency.

### `sharesight.export_raw_snapshot`

Returns every cached Sharesight source response used by the integration:
portfolio metadata and reports, all enabled performance windows, portfolio-value
series, payouts, trades, cash data, settings, instruments, benchmark, watchlist,
and (where applicable) Australian CGT reports. This is a troubleshooting action:
it makes no API requests and never includes OAuth credentials. A missing or
scope-gated source is reported in `unavailable`; disabled extended-performance
windows are expected to appear there. The value-series response can be wrapped
as `data` when the API returned a top-level array.

The output contains private financial and account information. Do not paste it
into public issues; remove personal details before sharing it outside a private
support conversation.

```yaml
action: sharesight.export_raw_snapshot
response_variable: snapshot
```

### `sharesight.generate_performance_report`

Fetches an on-demand performance report for an arbitrary date range and
grouping. It prefers the public V3 route, retries the canonical V2 equivalent
only after an explicit API-version rejection, and returns the same flat report
shape whichever version answers. Broker and currency grouping use the V3 route.
Choose `broker` to see a subtotal for each assigned broker. Sharesight places
holdings without an assigned broker in its uncategorised group.

```yaml
action: sharesight.generate_performance_report
data:
  start_date: "2024-07-01"
  end_date: "2025-06-30"
  grouping: market          # optional (market / industry_classification / investment_type / ...)
  consolidated: false       # optional
  include_sales: true       # optional
response_variable: report
```

Response: the Sharesight performance report — `value`, `capital_gain(_percent)`, `payout_gain(_percent)`, `currency_gain(_percent)`, `total_gain(_percent)`, `start_date` / `end_date`, plus grouped `holdings` / `sub_totals`. The V3 `report` envelope and flat V2 response are normalised to this flat contract. A failed report raises a Home Assistant error.

For custom grouping, set `grouping: custom_group` and `custom_group_id: 123`,
using a positive ID from `sharesight.get_groups`.
The ID is required for custom grouping and rejected for other groupings.
The action passes it through on both V3 and the supported V2 fallback; it does
not fetch or poll the group list.

For a V3 report you can also supply `labels: ["Income", "Long-term"]` and
`benchmark_code: "SPY.NYSE"`. If V3 rejects the request, the action returns
the failure so the result always reflects the filters you selected.

### `sharesight.get_instrument_fundamentals`

Sharechecker fundamentals plus the official average purchase price and cost
base for one held instrument, identified by its symbol. The service prefers the
public combined holding route and uses split mobile fallbacks only for a
route/version mismatch; some results may therefore be unavailable to a standard
token.

```yaml
action: sharesight.get_instrument_fundamentals
data:
  symbol: AAPL            # must be a symbol you hold in this portfolio
response_variable: fundamentals
```

Response:

```yaml
symbol: AAPL
instrument_id: 12345
holding_id: 67890
sharechecker:
  instrument: { code: AAPL, market_code: NASDAQ, name: Apple Inc., sector_name: Technology }
  performance: { capital_gain: 1200.0, capital_gain_percent: 18.4, total_return_gain_percent: 21.0 }
  price: { value: 224.5, currency: USD }
average_purchase_price: { value: 142.10, currency: USD }
cost_base: { total_value: 14210.0, value_per_share: 142.10, currency: USD }
```

Each block is returned only if its call succeeded; a gated or unreachable call comes back as `{ error: "..." }` in that block's place rather than failing the whole service.

### `sharesight.get_login_link`

Requires a Home Assistant administrator for user-initiated calls. Returns a **single-sign-on URL** that logs straight into the Sharesight account — no email/password prompt. The link is valid for about one minute, and this endpoint is exempt from the API rate limit.

```yaml
action: sharesight.get_login_link
response_variable: login
```

Response:

```yaml
login_url: "https://api.sharesight.com/users/sign_in?signon-token=..."
```

> ⚠️ **Treat the returned URL like a password.** Anyone who opens it lands in a fully logged-in Sharesight session. The integration never logs it at any level, and neither should your automation — if you surface it (e.g. in a mobile notification or a dashboard button) do so knowingly and rely on its ~one-minute expiry. Failed requests raise a Home Assistant error.

---

## Activity events & device triggers

Each portfolio gets an **activity event entity** — `event.sharesight_activity_<portfolio_id>` ("Sharesight Activity", on the Portfolio device). The coordinator diffs refreshed data against the previous poll and fires an event when something changes. Event types:

`dividend_announced`, `dividend_paid`, `trade_confirmed`, `holding_opened`, `holding_closed`, `cash_transaction`, `daily_close`

The fired `event_type`, the triggering record's fields, and the full same-poll batch (under `items`) are all carried on the event's attributes.

Monetary event fields are explicit about denomination. Dividend events expose
`amount` in portfolio `currency` plus the native amount/currency and exchange
rate. Trade `value` is in `value_currency` (the portfolio currency), while
`price` is in `price_currency` (the instrument currency). Cash-account events
retain `native_amount`, `native_currency` and `native_balance`; when the cash
account is foreign, the portfolio `amount` and `balance` are `null` because the
transaction feed has no historical FX rate with which to convert them safely.

The event types are also exposed as pick-from-the-UI device triggers below.

Example automation using Home Assistant's event-received trigger:

```yaml
automation:
  - alias: Notify on confirmed trade
    triggers:
      - trigger: event.received
        target:
          entity_id: event.sharesight_activity_123456
        options:
          event_type:
            - trade_confirmed
    actions:
      - action: notify.mobile_app_phone
        data:
          message: "{{ trigger.to_state.attributes.symbol }} trade confirmed"
```

**Device triggers** — the Portfolio device also advertises triggers you can pick straight from the UI (**Settings → Automations → Add → Device → your Sharesight portfolio**):

| Trigger | Fires when |
|---------|-----------|
| Dividend announced / Dividend paid | A dividend is announced or paid |
| Trade confirmed | A trade is confirmed |
| Holding opened / Holding closed | A position is opened or fully closed |
| Cash transaction | A cash-account transaction appears |
| Daily close (end-of-day rollover) | The daily performance window rolls over |
| Portfolio value | Portfolio value crosses an above/below threshold you set |
| Daily change amount | Today's change crosses an above/below threshold you set |

The last two delegate to Home Assistant's numeric-state trigger against the Portfolio Value / Daily Change Amount sensors, so you get the standard above/below fields. Event and numeric triggers only appear when their backing entity exists.

---

## Buttons

Two buttons per portfolio:

| Button | Device | Action |
|--------|--------|--------|
| Refresh | Portfolio | Forces an immediate (debounced) coordinator poll |
| Rebuild Value History | Account | Re-runs available Portfolio Value history and supported recent 7/30-day percentage-change imports; preserves existing samples |

Entity IDs: `button.sharesight_refresh_<portfolio_id>` and `button.sharesight_rebuild_value_history_<portfolio_id>`.

---

## Polling, resilience & the recorder

- **One coordinator, three tiers.** Every entity reads from a single shared
  poll — no sensor ever talks to Sharesight on its own. The headline value and
  the day/week windows refresh on **every** poll. At startup, those windows
  load after the main portfolio. The financial-year,
  year-to-date, one-month, all-time and value-series requests refresh **every
  12th poll** (≈ hourly at the 5-minute default), on a cold start, or when the
  financial year rolls over; and optional endpoints back off independently.
  A shared application-level gate coordinates the documented request and
  report-concurrency budgets across loaded portfolios.
- **Nothing is fetched twice.** The performance report already carries the
  holdings with quantity, value and gains, so the separate holdings endpoint is
  not part of the polling plan.
- **Failures are bounded, and visible.** A failed poll serves the previous
  payload so sensors hold rather than flap, but only for four poll intervals (a
  30-minute floor). Past that the entities go unavailable. The **Data Stale**
  binary sensor is on for the whole degraded window and carries `fetched_at`,
  `age_seconds` and `reason`.
- **Parked endpoints keep their last value.** When an optional endpoint backs
  off, its last good payload is replayed for up to 12 hours so its sensors hold;
  after that they go unavailable rather than reporting a stale number as
  current.
- **Logs do not flood.** Each distinct failure logs once at WARNING with
  `endpoint=…, status=…`; identical repeats go to DEBUG until it recovers, and
  recovery logs once at INFO.
- **Recorder-friendly attributes.** The bulky, fast-changing attributes (ranked
  holdings, top movers, the value sparkline series, allocation
  breakdowns) are declared *unrecorded*: they are live in the state machine for
  templates and dashboards, but are no longer written to the database on every
  state change. The activity event entity still carries the whole same-poll
  batch under `items`, so if you want to keep the database leaner still,
  exclude the entities whose history you don't need — the event entity is safe
  to drop entirely as it has no meaningful numeric history:
  ```yaml
  recorder:
    exclude:
      entities:
        - event.sharesight_activity_123456
  ```

---

## Troubleshooting

### Repairs

Home Assistant creates an actionable Repairs item when the application
credential used by an entry has been removed. Add a matching Standard or
Developer credential under **Settings → Devices & services → Application
credentials**; setup retries automatically and clears the issue after the
credential is restored.

Sharesight performance responses can also carry plan holding-limit headers. If
the portfolio has more holdings than Sharesight will calculate, the integration
creates a warning showing the reported total and limit. The issue clears when a
later response confirms the portfolio is within the limit. No token, holding
name, value or transaction data is included in either Repairs item.

**Start with diagnostics.** *Settings → Devices & Services → Sharesight → the
three-dot menu → **Download diagnostics***. The file is deliberately small and
answers most questions directly: how old the data is, whether the API is in a
cooldown, how many endpoint families are parked or unsupported, and whether a
token is present. It contains no tokens, account identifiers, email address or
account-holder name. Financial payloads are represented only by redacted
structural summaries, never raw rows.

- **Entities are unavailable and the *Data Stale* sensor is on** — the last few
  polls could not fetch fresh data and the grace period has run out. The
  `degraded_reason` in diagnostics says why. It recovers on its own once
  Sharesight responds.
- **Watchlist sensors show "Unknown"** — the watchlist comes from a
  mobile-tagged route that an ordinary API token may not be entitled to. A
  temporary entitlement failure parks with exponential backoff; a permanent
  version mismatch is not retried every hour. Diagnostics reports the parked
  and unsupported counts without reproducing the endpoint payload.
- **"Re-authentication required"** — the stored grant has been revoked or the
  application credential was deleted. Follow the prompt; the portfolio
  selection, entities and history are all preserved. If reauthentication aborts
  with *wrong account*, you authorised a Sharesight login that cannot see this
  portfolio — sign out of Sharesight in your browser and try again.
- **"OAuth authentication failed"** — the Redirect URI must match your
  Sharesight API application exactly. A trailing slash is the usual culprit.
  Also check that the application credential you picked matches the account
  type you chose: a standard client ID is not valid on the developer sandbox.
- **Missing a new market-allocation group or cash account** — dynamic entities
  are discovered from refreshed portfolio data, so give it a poll after adding
  a holding on a new exchange or changing cash accounts.
- **Debug logging** — per module, so you can turn on just the part you are
  chasing:
  ```yaml
  logger:
    logs:
      custom_components.sharesight: debug            # everything
      custom_components.sharesight.coordinator: debug # requests and tiers only
      custom_components.sharesight.sensor: debug      # entity value resolution
  ```
  Or use *Enable debug logging* on the integration page, which covers all of it.

---

## Known limitations

- **Rate-limit observations are response-based.** When Sharesight supplies
  remaining-budget headers, the shared request gate and diagnostics consume
  them; between responses they are not a live server-side counter.
- **The watchlist is plan/scoped.** Whether a token can reach Sharesight's
  mobile watchlist route is decided by Sharesight, not by this integration.
- **No live FX-rate, market-hours or instrument-news feed.** Their advertised
  internal/mobile routes were rejected by the supplied standard token, so the
  integration does not poll them or create entities/events from them. Market
  allocation still comes from performance `sub_totals`, and foreign-currency
  exposure comes from the currencies on holding rows.
- **Volatility is indicative.** The value series is thinned by Sharesight
  (points can be several days apart), so the annualisation scales by the
  observed spacing rather than assuming trading days. It is a dashboard figure,
  not a risk-model input.
- **"1 week" is week-to-date**, Monday through today — not a trailing seven
  days. On a Monday it is therefore close to zero.
- **Per-holding average buy price is an approximation.** It is a
  volume-weighted average of purchases in the instrument's currency, replayed
  through splits, consolidations and capital returns. Sharesight's own official
  average purchase price (which restates historic buys at the exchange rate of
  the day) is available on demand via the `get_instrument_fundamentals` service.
- **Consolidated portfolio views are not supported.** Sharesight allocates
  consolidated portfolios their own ids in a separate namespace, and the
  integration does not list or address them.
- **Custom groups are not polled.** Sharesight's `grouping=custom_group`
  report costs one heavy request per custom group on every poll, and the
  supplied standard token could not be used to verify the route. Market
  grouping is used instead; a custom-period or custom-grouping report is
  available on demand through the `generate_performance_report` service.

---

## Removing the integration

1. **Settings → Devices & Services → Sharesight → the three-dot menu →
   Delete.** This removes the config entry, all its devices and all its
   entities. Repeat for each configured portfolio.
2. **Remove the application credential** (optional):
   **Settings → Devices & Services → the three-dot menu at the top right →
   Application Credentials → Sharesight → Delete.**
3. **Long-term statistics.** The value-history backfill writes into the
   Portfolio Value sensor's own statistics, so deleting the entity removes them
   with it. If any orphaned statistics remain, clear them in
   **Developer Tools → Statistics** (they are listed with a "no longer being
   recorded" warning and a *Delete* action).
4. **Uninstall** via HACS, or delete `custom_components/sharesight/`, and
   restart Home Assistant.
5. Optionally revoke the integration's access in your Sharesight account
   settings.

---

## Diagnostics

*Settings → Devices & Services → Sharesight → the three-dot menu →
**Download diagnostics***. The compact, redacted file contains:

| Block | What is in it |
|-------|---------------|
| `entry` | Version, source, state, and the entry data with the token redacted |
| `auth` | Account type, whether an OAuth implementation and access/refresh tokens are present, and token timing metadata — never the credential or tokens themselves |
| `coordinator` | Whether it is loaded, when the data was really fetched and how old it is, whether it is degraded and why, the poll interval, the resolved portfolio currency and the financial-year bounds |
| `api` | Base URL, versions in use, cooldown state, documented rate limits and any observed holding calculation limit |
| `endpoints` | Parked/unsupported counts, carried-forward cache ages and a logged-failure count |
| `options_effective` | Every option with its effective value, defaults filled in |
| `entities` | Entity counts per platform and how many you have disabled |
| `data_summary` | Each top-level payload described by type, field/list counts, item field names and serialized size rather than reproduced |

**Redacted or omitted:** access and refresh tokens, client id and secret, the
authorization code, OAuth implementation, redirect URI, portfolio/config-entry
identifiers, email addresses, the account holder's name and the portfolio name
in the entry title. Raw holdings, trades, payouts/payments, tax records and news
payloads are never copied; summaries expose their structure and row counts, not
symbols, arbitrary mapping keys, amounts, comments or attachment filenames.

There is also a **System Health** entry (*Settings → System → Repairs →
three-dot menu → System information*) showing how many portfolios are
configured, whether both Sharesight hosts are reachable, and the most recent
successful update across them.

---

## Development

The [September audit and deployment guide](docs/audit-2026-09.md) records the
verified fixes, compatibility checks and rollout/rollback procedure. The
existing `one-month` period retains its rolling 30-day calculation and unique
IDs; its display names now say **30-Day** to distinguish it from a calendar month.

```bash
python -m pip install -r requirements_test.txt
python -m pytest             # everything, including the Home Assistant tests
ruff check .
ruff format --check .
```

The suite is split so most of it runs anywhere:

- The portable tests directly exercise the reporting-window date maths,
  analytics, endpoint plan, a full simulated poll and structural checks over
  all ~390 sensor descriptions. They still import Home Assistant types, but do
  not need the Home Assistant pytest plugin at runtime. On Windows, where that
  plugin imports POSIX-only modules, run them with plugin autoload disabled:

  ```powershell
  $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
  python -m pytest --ignore=tests/ha
  ```

  On POSIX shells, the equivalent is
  `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest --ignore=tests/ha`.
- `tests/ha/` — the real thing: config, reauth, immutable-portfolio and options flows,
  entry setup, migration from v1 and v2 entries, and diagnostics redaction.
  These need `pytest-homeassistant-custom-component`, which cannot import on
  Windows (it pulls in `fcntl`), so they run on Linux and in CI.

CI reports line coverage for the complete Linux suite and enforces a
conservative floor. Raise that floor as entity-platform coverage expands.

`tests/fixtures.py` holds synthetic payloads shaped field-for-field like the
real API responses, including the awkward cases: a sold-out holding left behind
as dust, a foreign-currency holding, a stale price, a SELL whose value is
negative, a null-typed cash transaction, and a portfolio on a calendar
financial year.

---

## Links

- [Sharesight API Documentation](https://portfolio.sharesight.com/api/)
- [Complete V2/V3 endpoint usage inventory](docs/endpoint-usage.md)
- [Report Issues](https://github.com/Poshy163/HomeAssistant-Sharesight/issues)
