# Mercado Pago account management — Stage 8.1 validation

Baseline: `843742a3af3a64e5b8cd9808a4e00d2ce7d94ad4` on
`feat/mercadopago-account-management`.

## Local regression baseline

The suite was collected and executed with UTF-8, `APP_ENV=local`, an explicit
temporary `DATABASE_PATH`, remote database variables cleared and no real
credentials. Because a single run exceeds the execution window, the 889
collected tests were divided deterministically by test file into four groups.

- 758 passed.
- 131 skipped because their declared environment prerequisites were absent:
  124 PostgreSQL tests require a disposable local server/socket and 7 PDF text
  inspections require the optional Poppler `pdftotext` executable.
- 0 failed and 0 errors remained after the targeted reruns.
- 184 subtests passed.
- Final aggregate four-group runtime after all fixes: 11 minutes 11 seconds.
- Seven PDF text-inspection tests were skipped because the optional
  `pdftotext` executable is not installed on the Windows test host.
- There were no other skip reasons. No test was skipped to hide a regression
  introduced by Stages 1–7. PostgreSQL integration and concurrency scenarios
  remain mandatory in homologation.

The formerly failing legacy SQLite delivery migration now passes, including a
second initializer run, preservation of stock and delivery data, validity of
the net-sales view and recreation of purchase-observation triggers. Both a new
database and representative legacy upgrades return `ok` from
`PRAGMA integrity_check` and no rows from `PRAGMA foreign_key_check`.

The integrity pass also found and corrected a second pre-existing legacy issue:
the payment-method table rebuild could rewrite delivery foreign keys to the
temporary `sale_items_old` table. Legacy-table rename mode now protects those
dependent references, runs transactionally and restores the connection's prior
`foreign_keys` and `legacy_alter_table` values on success and exception paths.

## Audit of Stages 1–7

- Credential encryption uses AES-256-GCM with random nonces and contextual AAD.
  It requires `PAYMENT_CREDENTIALS_ENCRYPTION_KEY` and has no Flask
  `SECRET_KEY` fallback.
- Administration requires both an active `manager` role and the explicit
  `payment_provider_accounts_admin` permission. Bootstrap/recovery is explicit,
  dry-run by default and audited. PWA transfer verifies the current password,
  requires an active manager, is transactional, removes the previous holder and
  preserves unrelated permissions.
- New charges bind `provider_account_id` to the persisted financial intention
  before provider I/O. Existing charges resolve only their original account;
  legacy `NULL` records resolve only legacy environment credentials.
- A managed active account with a missing, invalid or undecryptable credential
  fails closed. It never silently falls back to the legacy receiver.
- Sales, credit top-ups, bar and sports installments, cancellations,
  expirations and recovery paths retain their original idempotency keys and
  immutable receiver association. Completed payments are not migrated.
- Webhook routing uses the authenticated provider response, immutable receiver
  association, identifier matching and exact monetary validation. Delayed
  terminal responses cannot overwrite an already confirmed payment.
- The first successful managed-account activation creates a permanent policy
  marker. Static legacy Pix and historical financial details in reminders stay
  blocked even if the feature flag is later disabled.
- Financial PWA paths are network-only with `cache: no-store`; service-worker
  version 10 removes older GPCTA caches and notifies open clients.
- `MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED` remains false by default.
- The administrative activation HTTP endpoint remains blocked with status 409.

No inconsistency requiring a new product feature was found. Residual risk is
environmental: real PostgreSQL locking, real provider behavior, network timing,
service-worker propagation and operational handover cannot be proven by the
SQLite/mocked local suite.

## Homologation checklist

- Apply and validate all additive migrations against an isolated PostgreSQL
  clone; verify constraints, indexes, RLS posture and rollback/forward recovery.
- Exercise concurrent account selection/activation and advisory locks on real
  PostgreSQL, including sales, top-ups, installments, static Pix and reminders.
- Validate controlled Mercado Pago identity lookup, webhook configuration and a
  small operational test using dedicated homologation credentials.
- Deliver real signed webhook notifications for active and historical accounts;
  test duplicates, reordering, replay, wrong receiver, wrong amount and delayed
  terminal responses.
- Measure API/webhook latency and cold start; evaluate replay bursts, retry
  amplification and overload limits.
- Close or refresh the PWA during charge creation and verify idempotent recovery
  from the original account without duplicate charges.
- Validate authenticated desktop and mobile layouts, password reauthentication,
  CSRF, rate limits and the complete permission-transfer flow.
- Verify service-worker version propagation, old-cache deletion and clearing of
  already displayed Pix data on representative Android/iOS devices.
- Confirm, without disclosing its value, that `PIX_KEY` is explicitly configured
  in every environment that still depends on pre-activation static Pix.
- Pause scheduled/manual financial reminders, drain all in-flight SMTP sends and
  only then enter the activation maintenance window.
- Test explicit authority bootstrap, normal transfer and audited recovery after
  the previous holder is disabled or loses access.
- Use a documented activation runbook with named approvers, evidence for
  receiver identity, webhook and operational test, an observation window and a
  stop criterion.

## Contingency rule

After the first successful activation, disabling the feature flag must **not**
restore legacy credentials or the old static Pix key for new receipts. A safe
contingency pauses new payment creation, keeps reconciliation of historical
charges on their original accounts, repairs or rolls forward the managed
configuration, and resumes only after validation. Rollback to the legacy
receiver is not an allowed recovery procedure.
