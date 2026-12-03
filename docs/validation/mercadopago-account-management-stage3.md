# Mercado Pago account management — Stage 3 validation

Validation date: 2026-12-01
Base commit: `5cbe035bb0cf4edc3a8e61135d3fc760008616cc`

## Delivered scope

- Mobile-first administrative page gated by the feature flag, the `manager`
  role and the dedicated `payment_provider_accounts_admin` permission.
- Password reauthentication, CSRF protection, validation-attempt throttling and
  `Cache-Control: no-store` responses.
- Encrypted credential registration and receiver-identity validation without
  returning credentials to templates, responses or logs.
- Explicit, audited initial permission assignment and emergency recovery. No
  user is selected by application initialization, setup or migration.
- Authenticated and atomic authority transfer between active managers.
- Server-side account activation remains unavailable and returns HTTP 409.
- Mercado Pago administration requests bypass PWA Cache Storage with
  `cache: no-store`.

## Test evidence

- Administrative tests: 14 passed.
- PWA JavaScript tests: 23 passed.
- Administrative and local-isolation tests in the same process: 21 passed.
- Local-environment isolation in a clean process: 7 passed.
- Relevant expanded regression: 233 passed and 19 subtests passed.

The expanded regression retained the pre-existing failure in
`test_sqlite_migrates_legacy_sale_item_deliveries_without_backfill`:
`po_sales_update_old` references `NEW.delivered_at` while migrating a legacy
SQLite schema. Its secondary teardown error occurs because the failed migration
leaves `legacy_delivery.db` open. The same failure was previously reproduced at
base commit `9eed3ca`; it was not changed in this stage.

An attempted run of the entire `tests/` directory did not finish within the
10-minute execution limit and produced no conclusive result. The explicitly
selected Mercado Pago, infrastructure, service, administration and local
isolation suites produced the results above.

## Pending validation

- Exercise permission-transfer concurrency and schema behavior against a real
  PostgreSQL instance in an isolated homologation environment.
- Validate receiver identity using the real Mercado Pago API in controlled
  homologation, without placing real credentials in source code or fixtures.
- Perform an authenticated visual review on representative mobile devices and
  capture the final responsive-interface evidence.
- Financial-flow integration, webhook reconciliation, operational testing and
  effective account activation remain outside Stage 3.
