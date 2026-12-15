# Sharesight website and API review — 22 October 2026

The official inventory still contains **49 V2** and **105 V3** distinct
method/path pairs. V2's complete endpoint-definition file is byte-for-byte
identical to the September review. V3 has a demonstrable documentation change:
**six existing label operations now carry the public `3.0.0` tag**, replacing
`3.0.0-internal`. Two are reads suitable for this integration; the other four
modify financial-account metadata and remain outside its scope.

This review used public documentation only. No authenticated portfolio calls,
private transaction logs, deployment, or Home Assistant restart were performed.

## Evidence and historical comparison

Fresh copies of both official `api_data.json` and `api_project.json` files were
downloaded and parsed. The September inventory recorded in `endpoint-usage.md`
before its accompanying October update supplied the comparison baseline. Routes
were deduplicated by HTTP method and path, with the V2 apiDoc `SHOW` spelling
normalized to its actual HTTP method, `GET`.

| Evidence | V2 | V3 |
|---|---|---|
| apiDoc records | 73 | 105 |
| Distinct named operations | 52 | 103 |
| Distinct method/path pairs | 49 | 105 |
| Added or removed pairs versus September | None | None |
| Changed route tags versus September | None | Six label operations |
| Current documentation generation | 2026-09-11 04:49:14 UTC | 2026-10-13 00:42:43 UTC |

Current SHA-256 values of the downloaded endpoint files:

- V2: `84116f7b18ed99bf8293413d1f9338646ad3a85da6c23625c8684eee66945a4c`
- V3: `863236cb5b6e4dc5de52c54389580d2c0f40c2b82a03e2bd0033b9e206d93404`

The September V3 hash was
`12ebc279481617f15b0657eb03b0e8c69265bbecdc6748f74b392e9325de2927`.
The previous complete raw JSON snapshot is no longer available locally, so the
review can prove route/tag changes against the recorded inventory, but cannot
provide an exhaustive historical parameter or response-field diff. A changed
build timestamp or hash alone does not establish additional API changes.

Public schemas and documentation snapshots were retained in the task-specific
temporary directory `sharesight-api-review-2026-10-22` under the local temporary
folder. They contain no account credentials or authenticated responses.

## Newly public label operations

All six rows below were recorded as `3.0.0-internal` in September and are now
documented as `3.0.0` in the
[current V3 definitions](https://portfolio.sharesight.com/api/3/doc/api_data.json).

| Method | Exact official path | Integration decision |
|---|---|---|
| GET | `/portfolios/{id}/labels` | On-demand label collection read |
| GET | `/portfolios/{id}/labels/{label}` | On-demand single label read, by name |
| POST | `/portfolios/{id}/labels` | Excluded: creates a label |
| PUT | `/portfolios/{id}/labels/{label}` | Excluded: changes a label |
| DELETE | `/portfolios/{id}/labels/{label}` | Excluded: removes a label |
| DELETE | `/holdings/{id}/labels/{label}` | Excluded: changes holding labels |

Both reads accept optional `consolidated` Boolean input. The collection returns
a `labels` array; the single-name route returns a `label` object. Label metadata
includes `id`, `name`, `color`, `holding_ids`, and `portfolio_ids`. Responses also
carry API transaction/link metadata. Some official examples omit
`portfolio_ids`, and the single-label field table spells `link` singular while
its example uses `links`; consumers should preserve the returned envelope.

The coordinator's `async_get_labels(label=None, *, consolidated=None)` uses the
existing OAuth/request gate and preserves that envelope. It rejects blank or
non-string names and non-Boolean consolidation input before I/O, percent-encodes
a supplied name as one path segment, and sends explicit false values as
`consolidated=false`. It preserves the shared reader's error blocks and reports a
malformed success envelope as an error rather than inventing an empty list.
Exact names `.` and `..` are rejected because the current client's URL transport
normalizes those navigation segments even when their dots are percent-encoded;
other names containing dots remain supported. Requesting the full collection
still returns labels with either exact name. Nonblank names retain leading and
trailing whitespace, which can be part of a label's identity.
It makes one V3 read only when requested and has no V2 fallback or polling tier.

Existing label-allocation analytics continue to use the combined performance
report's embedded holding labels, which already provide the needed allocation
membership without another polling request. The new read exposes explicit label
metadata, including labels that need not appear on current holding rows.

The public tag establishes documented API scope, not verified entitlement for a
particular application. Sharesight's
[V3 overview](https://portfolio.sharesight.com/api/3/overview) still describes
application enablement and closed-beta access. Authenticated success remains
unverified.

## Existing capabilities, not proven new additions

The current definitions also expose useful pre-existing options:

- V2 `GET /groups.json` returns custom and regular groups, with IDs, names and
  portfolio membership. It could support custom-group discovery before an
  on-demand performance report; the integration already accepts a known
  `custom_group_id`.
- V3 performance accepts label-name filters encoded as repeated `labels[]`
  query parameters, plus `benchmark_code`. Those controls require a V3-only
  request if exposed: the documented V2 fallback does not support them, and
  silently dropping either would change the report's meaning.
- V3 `performance_index_chart` remains a possible on-demand growth comparison.
  Its field table and example still disagree about the outer envelope and
  `line_type` versus `type`, so its consumer needs defensive normalization and
  a separately tested response contract.
- V2 price history remains bounded/sampled through `num_points` (default
  1000), not documented cursor pagination. Existing price-history handling
  correctly accepts both official `instrument_prices` and the pinned client's
  `prices` spelling.

These options do not establish newly added routes or newly added fields. No
additional breaking runtime contract correction was demonstrated by this
public-document review. The September custom-group and V3-only currency-group
protections remain necessary.

The published [SharesightAPI package](https://pypi.org/project/SharesightAPI/)
still reports **1.6.0** as its latest release. The raw read transport supports
the new label calls without changing the dependency or adding private routes.

## OAuth, request limits and errors

Both versions retain authorization-code OAuth, refresh tokens and a 30-minute
access-token lifetime. The authorization example also documents
`prompt_login=true` for deliberate account switching; this is an existing
option, not a newly demonstrated change. Home Assistant's OAuth helper remains
the token owner. Token-info and revoke endpoints are documented but are not
needed by label reads.

Published limits remain 360 requests per minute per consumer application and
three simultaneous calculation-heavy performance/diversity/valuation reports.
SSO is exempt from the minute limit. Repeated invalid-token requests can cause
a ten-minute lockout; trade limits remain 1,500 per holding, with performance
guidance around 3,000 per portfolio. Existing shared gates, cooldowns and
capability handling remain applicable.

Error definitions are embedded in each endpoint's apiDoc record rather than a
separate error-guide link in the documentation navigation. Label reads document
400/401/403/412 errors; a single-name lookup additionally documents 404. Error
schemas include `error`, `reason` and `transaction_id`, with some authorization
examples using `Reason`. The integration already normalizes both reason
spellings and retains HTTP metadata. A generic 403 must still be distinguished
from a rate-limit response using its reason and minute-budget headers.

## Official sources reviewed

| Section | V2 | V3 |
|---|---|---|
| Overview/access | [Overview](https://portfolio.sharesight.com/api/2/overview) | [Overview](https://portfolio.sharesight.com/api/3/overview) |
| OAuth endpoints | [Configuration](https://portfolio.sharesight.com/api/2/configuring_oauth) | [Configuration](https://portfolio.sharesight.com/api/3/configuring_oauth) |
| Authentication/refresh | [Flow](https://portfolio.sharesight.com/api/2/authentication_flow) | [Flow](https://portfolio.sharesight.com/api/3/authentication_flow) |
| Usage limits | [Limits](https://portfolio.sharesight.com/api/2/usage_limits) | [Limits](https://portfolio.sharesight.com/api/3/usage_limits) |
| Reference codes | [Codes](https://portfolio.sharesight.com/api/2/codes) | [Codes](https://portfolio.sharesight.com/api/3/codes) |
| Endpoints/schemas/errors | [apiDoc JSON](https://portfolio.sharesight.com/api/2/doc/api_data.json) | [apiDoc JSON](https://portfolio.sharesight.com/api/3/doc/api_data.json) |
| Base/build metadata | [Project JSON](https://portfolio.sharesight.com/api/2/doc/api_project.json) | [Project JSON](https://portfolio.sharesight.com/api/3/doc/api_project.json) |

## Validation boundary

Portable regressions cover collection and single-name envelopes, encoded names,
explicit consolidation values, invalid-input rejection before I/O, malformed
responses, V3 failures without fallback, and shared cooldown/minute-budget
enforcement. Runtime validation results are recorded with the accompanying
integration update. Public documentation retrieval and mocked tests do not
establish authenticated API access or live Home Assistant behavior.

The **35 focused label regressions passed on both Home Assistant 2026.10.0 and
2026.10.2** in isolated Linux Docker environments. Ruff lint/format checks and
`git diff --check` passed for the changed coordinator and label tests.

The complete integration suite also passed on both supported test targets:
**606 tests on Home Assistant 2026.10.0** and **606 on 2026.10.2**, with
**79.99% coverage** on each. This includes mocked setup, reauthentication,
reload continuity, service-registry dispatch and device targeting. Ruff lint,
formatting, Python compilation, and synchronization of all eleven action
descriptions/fields and English translations passed. These local results do not
establish successful calls against an authenticated Sharesight account.

Hassfest passed all **24 validators**, reporting **one integration and zero
invalid integrations**. The published Docker image was built before manifest
categories and rejected the new key, so validation used the unchanged official
Dockerfile and sources at Home Assistant core commit
`132b245a1e469efe585f97c21e2f9d64dc3fdb68`. CI builds that same pinned source
and its matching dependencies; no validation schema was relaxed.
