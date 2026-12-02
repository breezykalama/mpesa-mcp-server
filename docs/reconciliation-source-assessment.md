# Reconciliation source assessment (E3.6b.1)

This assessment establishes what financial evidence is available for reconciling governed payments, and what is missing. M-Pesa (Daraja) is the first provider. The design must also hold for later providers such as Pesapal, without assuming they share M-Pesa's transaction, collection or settlement semantics.

**Status:** discovery only.
- Nothing here is integrated, activated or authoritative.
- No provider was contacted.
- The contract in `app/payments/reconciliation_evidence.py` is pure and unwired, and was tested only with synthetic records.

## 1. Current reconciliation architecture

### Implemented

| Component | What it does | Financial conclusion it can support |
|---|---|---|
| `app/reconciliation/service.py`, the legacy `ReconciliationService` | Compares legacy `transactions` rows with `PaymentProviderProtocol.check_transaction_status`. Exposed as the `run_reconciliation` MCP tool and an operator route. | None. It reads the Transaction Status *synchronous acknowledgement* (see §3), so its "completed" or "failed" is not a payment result. |
| E2.2 `provider_verification` | Correlates `CheckoutRequestID` and `MerchantRequestID`, and declares what each source can establish (`SOURCE_CAPABILITIES`). | Acknowledgement only. No source is authoritative for completion. |
| E2.3 `outcome_policy`, plus E2.3b recovery cases | Compares correlated provider reports and opens recovery cases on conflict or unresolved evidence. | Reported outcome, conflict or uncertainty. |
| E3.5a `provider_evidence` | Combines the governed dispatch status with callback and STK-query evidence. | Reported outcome, provider corroboration and conflict. |
| E3.5b and E3.5c callback ownership and retained intake | Gives each `CheckoutRequestID` one owner. Retains callbacks that cannot be attributed. | Attribution, plus pending observations. |
| E3.6a `financial_outcome` | A nine-stage authority ladder and `ProviderCapabilities`. | Up to "provider outcome corroborated". Reconciliation, completion and settlement are `unsupported` for M-Pesa. |
| Issuer scope (`approved_by_issuer`, `VerifiedReviewer`) | Verified-human, issuer-scoped reads. | Access control only. It is not a commercial tenant model. |

### Identifiers held today

| Identifier | Where it is held |
|---|---|
| Governed approval, claim, attempt and dispatch IDs | Governed records |
| `payment_execution_preparations.amount` and `currency` | Preparation record; currency is constrained to `KES` |
| `CheckoutRequestID` and `MerchantRequestID` | Dispatch and evidence records |
| `MpesaReceiptNumber` | `payment_execution_evidence.provider_transaction_id`, on a successful callback only |
| Configured shortcode | Settings, sent as `BusinessShortCode` and `PartyB` |
| Provider account per dispatch (E3.6b.3a) | `payment_dispatch_operations` account scope (migration `0021`): environment, `BusinessShortCode`, `PartyB`, `TransactionType`, hash. NULL (unknown) for reservations from before `0021` |

### Not held

- No observed amount is stored for governed callbacks, by design: E3.5c keeps no amount, phone number or raw payload.
- No payee or shortcode appears in the callback.
- No statement, ledger, settlement or bank record is stored.
- Only the legacy callback handler compares the callback `Amount` with the expected amount.

### Proposed (this slice, unwired)

`reconciliation_evidence.py`, described in §5–§7.

### Defects found during the inventory (pre-existing)

1. **Transport failures read as provider failure.** *Corrected in E3.6b.2a.*
   - **Was:** `RealDarajaClient.check_transaction_status` mapped HTTP errors, timeouts, an open circuit breaker and invalid JSON to `status="failed"`. `ReconciliationService` then reported `pending_local_but_provider_failed` or `completed_local_but_provider_failed`.
   - **Now:** the synchronous answer is only `query_accepted`, `request_rejected` or `unavailable`, never a payment outcome:
     - `request_rejected`: an explicit non-zero `ResponseCode`, or HTTP 4xx other than 408 and 429;
     - `unavailable`: timeouts, network or TLS failures, HTTP 5xx, 408, 429, redirects, an open circuit breaker, and invalid or malformed responses.
   - **Reconciliation findings:** these become `provider_status_unknown`, with `provider_evidence` set to `unavailable`, `request_rejected` or `acknowledgement_only`.
   - **Fixed text:** descriptions no longer carry raw exception or provider error text. The provider's `ResponseDescription` is never returned, logged or audited, even for an explicit rejection or an acknowledgement; only a numeric `ResponseCode` of at most 8 digits is kept as `result_code`, and anything else is treated as a malformed answer.
   - **Mock client:** `MockDarajaClient` returns `query_accepted` instead of claiming `completed`.
2. **Wrong identifier sent to Transaction Status.**
   - `_transaction_status_payload` sends the `CheckoutRequestID` as `TransactionID`; the TODO is in the code.
   - *Contained in #42 P0 and #45:* no reference is sent at all (default-deny). A proven `CheckoutRequestID` gives `unsupported_reference`; any other reference gives `unverified_reference`. Both have evidence `not_queried`. The correct identifier is still unverified; see `docs/transaction-status-contract.md`.
   - That request is not keyed on an M-Pesa transaction receipt.
3. **`MpesaReceiptNumber` called a "settlement identifier".**
   - The `provider_verification` docstring uses this term.
   - It is a transaction receipt. Nothing shows it identifies a settlement.

## 2. Available and missing evidence

| Source | Implemented | Ingested | Can prove |
|---|---|---|---|
| STK Push initiation response | yes | yes | that the request was acknowledged |
| STK callback | yes | yes (governed and legacy) | a *reported* customer outcome; not provider-signed |
| STK Push Query | yes (E2.2b and E2.3a) | yes | a *reported* customer outcome, from the same provenance as the callback |
| Transaction Status API | request only | **no** (`ResultURL` not ingested) | nothing today |
| Account Balance | stub module | no | nothing per transaction |
| Organization statement or transaction feed | no | no | UNVERIFIED |
| Settlement or bank-transfer report | no | no | UNVERIFIED |
| Merchant bank statement | no | no | outside the provider; UNVERIFIED |

**Authoritative evidence available today: none.**

## 3. M-Pesa capability assessment

The official Daraja documentation pages could not be read for this assessment: every page requested from developer.safaricom.co.ke returned 404. Nothing below is taken from memory as a guarantee.

**Sources marked UNVERIFIED.** Each needs a documented, reviewed guarantee before use:
- the Transaction Status result payload and its fields;
- a pull-transactions or statement feed;
- settlement reports;
- the required organization-portal roles.

| Source | Initiation accepted | Customer payment | Credit to the intended collection account | Settlement to bank | Notes |
|---|---|---|---|---|---|
| STK initiation response | yes (acknowledgement) | no | no | no | HTTPS response to an OAuth-authenticated request |
| STK callback | no | reported, unverified | no: the callback carries no shortcode | no | Not provider-signed. The sender is authenticated only by our own header or proxy. |
| STK Push Query | no | reported, unverified | no | no | Same provider records as the callback, so agreement is not independent. |
| Transaction Status result | no | UNVERIFIED | UNVERIFIED | no | Asynchronous result to `ResultURL`. Needs an initiator and a security credential, which are already settings. Not ingested. |
| Statement or transaction feed | no | UNVERIFIED | UNVERIFIED | UNVERIFIED | Availability, permissions and retention are unknown. |
| Settlement or bank-credit record | no | no | no | UNVERIFIED | Possibly batched; may be produced by the bank rather than Safaricom. |

**Already configured:**
- Transaction Status settings: `daraja_initiator_name`, `daraja_security_credential`, `daraja_identifier_type`, and the result and timeout URLs.
- The shortcode credential.

**Never configured or used:**
- any statement, pull or settlement credential;
- any organization-portal role;
- any production go-live approval.

## 4. Evidence-authority matrix

| Fact | Required evidence | Available |
|---|---|---|
| Initiation accepted | provider response to an authenticated request | yes |
| Customer outcome reported | callback or query | yes (reported) |
| Provider corroboration | two declared sources, at least one authenticated, no uncertainty | yes (shared provenance) |
| Customer payment | a financial record from a documented source, with every match rule passing | **no** |
| Credit to the collection account | a financial record naming the integration account, payee, receipt, amount and currency | **no** |
| Merchant settlement | a settlement record covering the matched credit, from a source documented to prove settlement | **no** |
| Financial completion (final) | the above, plus an authority policy and a financial-controller decision | **no** (no policy exists) |

## 5. Provider-independent reconciliation contract

The contract lives in `app/payments/reconciliation_evidence.py`. Each required element maps to a field:

| Element | Field |
|---|---|
| Provider identity, and integration or account scope | `ProviderScope(provider, rail, integration_account)` |
| Governed payment and dispatch identity | `ExpectedPayment.approval_id` and `dispatch_id` |
| Owning issuer | `ExpectedPayment.issuer` |
| Provider transaction or reference identity | `ProviderReference(provider, kind, value)`. A `CheckoutRequestID` is one *kind* of M-Pesa reference, never a universal key. |
| Expected and observed amount and currency | `Money(Decimal, currency)`, exact |
| Source type, authority and provenance | `ReconciliationSourceProfile`: `source_type`, `authority` (`unverified`, `provider_operational` or `financial_record`), `provenance`, `proves`, `implemented`, `limitations` |
| Source record identity | `FinancialRecord.record_id`, scoped by provider and `source` |
| Merchant settlement destination | `ExpectedPayment.settlement_account` (optional; without it no settlement can be a candidate) |
| Evidence integrity | `integrity`: `intact`, `unverifiable` or `corrupt` |
| Customer-payment, collection-credit and merchant-settlement evidence | three separate `FactState`s: `not_evidenced`, `unverified`, `candidate` or `contradicted` |
| Reconciliation decision and reasons | `decision` (`refused`, `no_financial_source`, `source_unverified`, `unmatched`, `exception` or `candidate_match`) and `reasons` |
| Verification timestamp and actor | `VerificationContext`, recorded in the result |
| Audit and correction references | not modelled yet. They belong to the persistence slice, with append-only records. |

`completion_established`, `settlement_established` and `finalized` are typed `Literal[False]`.

**Trust boundary.** Source profiles, `authority`, `proves` and `integrity` are supplied by the caller. A caller-declared `financial_record` or `integrity="intact"` is an assertion, not verification. That is acceptable only because nothing calls the module. Before any caller exists, a future slice must add:
- a reviewed, code-owned source registry;
- integrity verified from the source itself;
- a financial-controller role.

## 6. Matching and exception rules

1. **Issuer scope comes first.** If another issuer asks, the result is `refused`, with no approval ID and no record details.
2. **Record identity is checked across all supplied records, before filtering by payment.**
   - Identity is `(provider, source, record_id)`.
   - An identical redelivery counts as one record.
   - Two versions with different content are a conflict. This covers a different reference, amount, entry type or integration account.
   - If *any* version concerns the payment, the conflict is an `exception` for that payment, even when the other version is filed under an unrelated reference.
   - A conflict none of whose versions concern the payment does not affect it.
   - The same ID under another provider or source is a different record.
3. **Records are linked only by provider-scoped references.**
   - A reference matches only on `(provider, kind, value)`.
   - Credits, reversals and refunds link by their own reference.
   - A settlement links by `covers`.
   - A value that collides across providers or kinds is ignored, with a reason.
   - Amount, phone number and time never *find* a match.
4. **Provider consistency comes before any authority lookup.** The record's scope, its reference and every `covers` entry must belong to the payment's provider. Otherwise the record is an `exception` (`record_provider_inconsistent_with_payment`). A Pesapal source or reference can never authorize an M-Pesa payment or settlement. No cross-provider clearing is modelled.
5. **The source must be declared for the payment's provider.**
   - Otherwise the result is an `exception`.
   - A source declared twice with different terms is ambiguous and treated as undeclared.
6. **Integrity:**
   - `corrupt` is an exception;
   - `unverifiable` counts as unverified and is never matched.
7. **Authority:** `unverified` and `provider_operational` sources never yield a candidate. Callback and query agreement stays non-financial.
8. **On a linked credit, each of these is an exception:**
   - a different integration account;
   - a different payee;
   - a different currency;
   - any amount difference.
9. **Duplicates:**
   - two distinct credits for one reference are an exception;
   - an identical redelivery of the same record is deduplicated;
   - the same record ID with different content is an exception.
10. **Reversals and refunds** linked to the payment contradict customer payment and collection credit.
11. **Reported outcome against a credit:**
   - a reported failure with an observed credit is an exception;
   - a reported success with no credit is flagged.
12. **Late evidence:** the assessment is a pure function of all the evidence. A later reversal or a conflicting version turns an earlier `candidate_match` into an `exception`.
13. **Each fact is judged on its own.**
    - Customer payment is a candidate only from a source whose `proves` includes `customer_payment`.
    - Collection credit is a candidate only from a source whose `proves` includes `collection_credit`.
    - A settlement-only source evidences neither.
    - A source may declare several facts only if it genuinely supports each one.
14. **Settlement.** A settlement can be a candidate only if all of these hold:
    - it explicitly lists the payment's own reference in `covers`, and covers nothing else;
    - it comes from the payment's provider and integration account;
    - its source proves `merchant_settlement`;
    - the collection credit is already a candidate;
    - its destination equals the expected `settlement_account`;
    - its amount and currency equal the payment exactly.

    Failures are classified as follows:
    - **Unverified:** a settlement found only by its own reference, empty `covers`, a batch (covering other payments too), an unexpected destination (no `settlement_account` given), or a different amount (for example 5,000 against 100).
    - **Exception:** a settlement to another destination or account, or two settlements for one payment.
    - **Not supported yet:** allocating batch or net-of-fee settlements. That needs the real settlement format and explicit allocation rules.

## 7. Customer completion versus merchant settlement

| Event | Meaning | What evidences it |
|---|---|---|
| Customer payment | the payer was debited | a financial record proving it |
| Collection credit | the provider credited *our* collection account | a record naming the integration account and payee |
| Merchant settlement | funds moved from the collection account to the merchant's bank | a settlement record covering the credit |

- **No event implies another.** A Pesapal settlement event must be modelled by its own source profile and not read as an M-Pesa collection event.
- **Financial completion** may only be established later, by a reviewed authority policy, from a `candidate` credit.
- **Settlement** has a separate requirement and a separate controller decision.

**Authority rules that stay in force:**
- Neither completion nor settlement can be set by an AI agent, an application principal or the execution service.
- A distinct **financial-controller role**, separate from the requester and the approver, will be needed before any completion or settlement decision is recorded.
- Issuer scoping is not tenant isolation.

## 8. Prerequisites for a real Daraja reconciliation integration

1. **Readable, current Daraja documentation** for the Transaction Status result and for any statement or pull feed: field semantics, signing, retention and rate limits.
2. **A production organization-portal initiator** with the roles those APIs require, plus a security credential encrypted with the production certificate.
3. **A receiving route for the Transaction Status `ResultURL` and `QueueTimeOutURL`.** It needs sender authentication and append-only intake, as in E3.5c.
4. **Fixing the `TransactionID` mapping**, so the request sends the `MpesaReceiptNumber` rather than the `CheckoutRequestID`.
5. **Confirming that the result names the credit party (the shortcode) and the amount.**
6. **A settlement or bank-statement source, and its format**, possibly from the merchant's bank rather than Safaricom.
7. **Sandbox validation**, followed by an explicitly authorized production check.

## 9. Production-readiness blockers

- no authoritative financial source integrated;
- the Transaction Status identifier is wrong (defect 2), and its result is not ingested;
- governed evidence stores no observed amount or payee;
- no authority policy or financial-controller role;
- no tenant model;
- `APPROVAL_PERSISTENCE` closed, the handoff inactive and the worker inspection-only (unchanged and intended).

## 10. Recommended E3.6b.2 scope

- **Fix the legacy reconciliation defects, with authorization first:**
  - transport errors and the Transaction Status mapping: done in E3.6b.2a;
  - correct the `TransactionID` mapping: still open, and it needs Daraja's actual API requirements verified first.
- **Specify Transaction Status result intake (design and tests only):**
  - an append-only table, provider-scoped records, and sender verification;
  - no activation;
  - first obtain the documentation needed to verify the result's guarantees.
- **Draft an authority policy:**
  - the financial-controller role;
  - separation of duties;
  - correction and reversal records.
- **Keep out of scope:** settlement importers, bank feeds, finalization endpoints and workers.
