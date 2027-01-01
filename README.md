# Alfa-Bank RBS checkout adapter

This is a free, open-source 1sell module under the [MIT License](LICENSE). Install the exact trusted wheel for the intended shop in a test 1sell installation. The bundled transport is loopback-only and has passed synthetic acceptance. A real provider profile requires separate external acceptance before use.

[Русский](README.ru.md)

`onesell-checkout-alfabank` is a test-only implementation of `checkout-adapter/v1`. Its installed entry point is `onesell.checkout.payment.v1:alfabank`. The current profile covers single-stage card payments in RUB and full and partial refunds. The buyer's card details stay on the bank form.

## Run the synthetic bench

With Python 3.11, pip, setuptools 79.0.1 and Linux network namespaces, run `./tools/replay.sh /absolute/path/to/output`. It builds the installed wheel from the current Git commit, verifies its digest and runs the HTTP tests in a namespace with loopback only. The bank simulator listens on 127.0.0.1:8414 and keeps disposable SQLite state across restarts. Two fixture merchants have separate order scopes.

Configure only the synthetic installation with `ONESELL_ALFABANK_REHEARSAL=1` and pin `payment:alfabank@0.1.0` for the intended test shop. The adapter accepts `api-login` and `api-password` as secrets and reports `format_only` on profile validation. It sends fixed form-encoded POSTs to the loopback simulator. Browser redirects are validated against the documented UAT host and the bank's order identifier. The tests inspect those URLs locally.

## Reconciliation

Core reserves one write per payment or refund. The merchant order number is bound to the tenant, profile revision and payment intent. On response loss, the adapter reads `getOrderStatusExtended.do` by merchant number or by the saved bank ID. A successful card payment requires exact order and amount correlation, a settled bank state and the card payment way. Pending reads have no redirect of their own. Core preserves a previously validated redirect.

`refund.do` sends the exact amount, the observed remaining deposit and a stable `externalRefundId` for that refund. A refund succeeds locally only after the authenticated status history matches the same external ID and amount and supplies a successful completion reference. A lost response is reconciled with read-only lookup. Incomplete history blocks a new write. The target merchant profile needs extended status 21 or higher with refund identity, amount and reference visible.

The current candidate reports provider-observed cancellation and expiration. Outbound cancellation needs a durable cancellation claim in Core and verified bank permissions. SBP, receipt issuance and delivery, payment callbacks, and Alfa Pay require separate acceptance. SBP inside the acquiring form depends on its merchant profile. The separate SBP C2B gateway has its own API and mTLS provisioning. Live and provider-UAT acceptance remain pending.

[Bank REST reference](https://alfabank.ru/sme/payservice/internet-acquiring/docs/connection-options/api/rest/) · [Acquiring gateway selection](https://alfabank.ru/sme/payservice/internet-acquiring/docs/documentation/) · [Separate SBP C2B gateway](https://alfabank.ru/sme/payservice/sbp/docs/welcome/)
