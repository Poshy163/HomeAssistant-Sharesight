# Sharesight website and API review — 28 September 2026

The current official endpoint inventory matches the previously recorded routes:
**49 V2** and **105 V3** unique method/path pairs. No added, removed or retagged
route was found. Two existing performance-report contract gaps in Home Assistant
were identified and corrected locally: custom-group IDs and V3-only currency
grouping.

## Sources and comparison boundary

Reviewed the [API landing page](https://portfolio.sharesight.com/api/) and both
versions of every documentation section linked by its API navigation:

| Section | V2 | V3 |
|---|---|---|
| Overview and access | [V2 overview](https://portfolio.sharesight.com/api/2/overview) | [V3 overview](https://portfolio.sharesight.com/api/3/overview) |
| OAuth configuration | [V2 configuration](https://portfolio.sharesight.com/api/2/configuring_oauth) | [V3 configuration](https://portfolio.sharesight.com/api/3/configuring_oauth) |
| Authentication and refresh | [V2 flow](https://portfolio.sharesight.com/api/2/authentication_flow) | [V3 flow](https://portfolio.sharesight.com/api/3/authentication_flow) |
| Usage limits | [V2 limits](https://portfolio.sharesight.com/api/2/usage_limits) | [V3 limits](https://portfolio.sharesight.com/api/3/usage_limits) |
| Market, trade, payout, country, currency and sale-allocation codes | [V2 codes](https://portfolio.sharesight.com/api/2/codes) | [V3 codes](https://portfolio.sharesight.com/api/3/codes) |
| Endpoint definitions | [V2 JSON](https://portfolio.sharesight.com/api/2/doc/api_data.json) | [V3 JSON](https://portfolio.sharesight.com/api/3/doc/api_data.json) |
| API base and generation metadata | [V2 project](https://portfolio.sharesight.com/api/2/doc/api_project.json) | [V3 project](https://portfolio.sharesight.com/api/3/doc/api_project.json) |

The JSON definitions were downloaded directly and parsed, including all version
variants. V2 has 73 entries covering 52 named operations and 49 method/path pairs;
V3 has 105 entries and pairs. Every pair and its set of official version tags
matches the August inventory in [endpoint-usage.md](endpoint-usage.md).
Both project files identify a documentation build on **11 September 2026** and
still declare `https://api.sharesight.com/api/v2` and `/api/v3` as execution bases.

The raw hashes differ from August; current hashes are saved in the inventory.
An older complete JSON snapshot was not available in either local repository,
so an exhaustive historical parameter/response-field diff cannot be established.
A changed hash or build date alone does not prove a breaking API change. The
findings below describe verified current contracts and integration gaps, not
claimed newly introduced upstream features.

## Supported local updates

- `generate_performance_report` now accepts `custom_group_id`. Both performance
  APIs document this parameter with `grouping=custom_group`; the old HA action
  exposed the grouping without a way to supply its ID. Invalid combinations
  and non-positive/non-integer IDs are rejected before requests. The ID is
  retained on the documented V2 fallback.
- `grouping=currency` remains a V3 request. V2 documents country and custom-group
  grouping but not currency grouping. A V3 version refusal is reported without
  switching to a report whose grouping contract differs, including when another
  report has already cached a V2 fallback.
- Reference notes now distinguish history actions already implemented from
  unused candidates, list V2 grouping aliases correctly, and describe instrument
  prices as potentially sampled observations. The V2 price endpoint documents
  `num_points` (default 1000), not pagination controls. An absent next link does
  not establish complete daily price coverage. The action continues to accept
  both the documented `instrument_prices` envelope and the client's `prices`.

These changes add no routine API requests. The dependency remains
`SharesightAPI==1.6.0`, also the latest release returned by the package index
during this review.

## Other website findings

- Sharesight still recommends checking V3 first and using V2 where needed. Its
  V3 overview still calls access closed beta and says application enablement may
  be required. There is no basis here to migrate every existing V2 aggregate or
  tax call to a V3 internal/mobile route.
- Both versions retain OAuth 2.0 and 30-minute access tokens. The configuration
  pages also list token-info and revoke endpoints; neither is required for this
  read-only integration. Authorization code remains the appropriate HA flow.
- Published request controls remain 360 requests/minute per consumer and three
  concurrent calculation-heavy performance/diversity/valuation requests. The
  integration already shares request controls across entries. SSO remains exempt
  from the minute limit; invalid-token lockouts require a ten-minute pause.
- The code tables supply identifiers and descriptions, not new data endpoints.
  The integration consumes market/currency identifiers from responses rather
  than restricting them to a copied website list.
- Account API transaction logs are available for debugging authenticated calls.
  This review did not access those logs or private portfolio data.

## Remaining candidates and limits

`performance_index_chart` could support an on-demand growth chart, but its
documentation disagrees between `line_type` and `type` and between wrapped and
unwrapped responses. It needs a separately verified consumer. `groups.json`
could supply a custom-group selector; this change accepts an already known ID.
Inline `benchmark_code` remains a possible report enhancement. None of these is
evidence of a newly added route or guaranteed access for a particular token.

The earlier mobile price-route refusal has not been re-tested against a private
account. No replacement URL or version-header workaround is documented. This
review made public documentation requests only and did not deploy or restart
Home Assistant.

## Validation

- **472 portable tests passed** against the installed SharesightAPI 1.6.0.
  Regressions cover custom-group input validation, service forwarding, V3 and
  V2 request parameters, and currency grouping with/without a cached fallback
  and with/without a V3 version refusal.
- Ruff lint and formatting, Python compilation and `git diff --check` passed.
  The changed action's YAML fields match its descriptions; English translations
  match `strings.json`.
- A real Home Assistant service-registry regression was added for custom-group
  reports and pre-request rejection. The Linux-only HA suite was **not run**:
  the available Docker engine was stopped, and no general Linux WSL distribution
  was available. Portable success does not establish HA runtime or live API
  success.
- Independent review found no actionable issues in the changed contracts.
  Changes remain local and uncommitted.
