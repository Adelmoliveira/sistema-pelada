# Mercado Pago account management — Stage 7 validation

The first successful managed-account activation permanently disables disclosure
of the legacy static Pix key. The marker is the successful `activate` operation
in `payment_provider_audit`; an active account without that marker also fails
closed. Turning the feature flag off does not restore legacy behavior.

After that marker, `/pix/qrcode` is unavailable and financial reminders use a
system-controlled message. It retains the debtor name, period and amount and
directs the recipient exclusively to `https://gpcta.com.br`. Stored historical
templates are neither rendered nor overwritten.

Financial routes are network-only in service worker cache version 10. Activation
deletes earlier GPCTA cache versions and tells open clients to clear displayed
Pix payloads and reload payment screens. Other application-shell resources keep
their existing offline behavior.

## Operational limitations

- A QR code or key previously copied, photographed, printed or saved outside the
  application cannot be revoked by the PWA.
- Messages sent before activation remain in recipients' mailboxes.
- A device that stays entirely offline cannot install the new service worker;
  server-side blocking applies as soon as it reconnects and requests a payment.
- Dynamic historical charges remain associated with their original receiver and
  are not affected by the static-Pix policy.
- Real-device service-worker propagation and PostgreSQL behavior remain Stage 8
  homologation items.
- Before the future activation is unlocked, pause manual and scheduled reminder
  dispatches and wait for any in-flight SMTP operation to finish. The static QR
  endpoint is serialized with the activation lock, but an external SMTP call
  cannot safely hold a database lock; the policy is therefore rechecked before
  every message and this operational drain closes the residual in-flight window.
