# M-Pesa Transaction Status: contract evidence and intake design

Issue #42, phase P0. This document records what is and is not known about the Daraja Transaction Status API, which identifiers this repository holds, and how a future result intake must be bounded. It changes no runtime authority.

Nothing here is a provider guarantee unless it is marked **VERIFIED**, and nothing currently is.

## 1. Confidence levels

| Level | Meaning |
|---|---|
| **VERIFIED** | Stated in current, official Safaricom API documentation that we read and archived. |
| **SDK EXAMPLE** | Shown in a Safaricom-organization SDK or sample. It shows how someone once called the API, not what the API guarantees today. |
| **THIRD PARTY** | Stated by a library or tutorial not published by Safaricom. Weak corroboration only. |
| **UNVERIFIED** | No readable source. It must not be relied on. |

An SDK example is not a specification:
- it can be stale, incomplete or wrong;
- it never states guarantees (authentication, redelivery, field semantics or limits);
- the Safaricom repositories below were last changed in 2018–2019.

## 2. Sources (accessed 2026-12-02)

### Official documentation: not readable

| Source | Result |
|---|---|
| https://developer.safaricom.co.ke/apis/TransactionStatus | HTTP 200, but a JavaScript shell: the title "Transaction Status", a "Daraja 3.0" blurb and "Copyright@Safaricom PLC 2026". **No API content.** |
| https://developer.safaricom.co.ke/apis/GettingStarted | The same shell. A search-engine snippet attributed to it says the security-credential certificates serve "B2C, B2B, Transaction Status Query, and Reversal"; the page itself was not readable. |
| Safaricom M-Pesa integration EOI PDF (safaricom.co.ke tender documents) | HTTP 403. |

### Safaricom-organization SDKs (SDK EXAMPLE)

Both repositories are owned by the GitHub organization `safaricom`, whose profile links to developer.safaricom.co.ke. GitHub does not mark the organization's domain as verified.

**https://github.com/safaricom/mpesa-node-library**
- **Revisions:** repository HEAD `678e3c33b20c1447c209eb88eded89f1bb751e11` (2019-12-28). `src/endpoints/transaction-status.js` was last changed in `c0db577eb3df4aeedb4d137c7f3ec5cb28cfd115` (2018-03-18).
- **Two separate calls:**
  - `lipaNaMpesaQuery(checkoutRequestId, shortCode, passKey)` posts `CheckoutRequestID` to `/mpesa/stkpushquery/v1/query`. The README example uses `'ws_co_123456789'`.
  - `transactionStatus(transactionId, receiverParty, idType, queueUrl, resultUrl, remarks, occasion, initiator, commandId)` posts to `/mpesa/transactionstatus/v1/query`. The README example is `transactionStatus('LKXXXX1234', shortCode, 4, …)`, a receipt-shaped ID with `IdentifierType` 4.
- **JSDoc:**
  - `transactionId`: "Unique identifier to identify a transaction on M-Pesa".
  - `commandId`: "Takes only 'TransactionStatusQuery' command id".
  - It links the retired URL `developer.safaricom.co.ke/transaction-status/apis/post/query`.
- **`tests/integrations/transactionstatus.test.js`:**
  - It calls `transactionStatus('LKXXXX1234', shortCode, 4, …)` and expects the asynchronous result's `Result.ResultDesc` to match "The format of parameter null is invalid.". That is a sandbox-era observation that a result body has `Result.ResultDesc`, not a field specification.
  - It also says timeouts cannot be simulated in Daraja.
- **Not present:** `OriginalConversationID`, any result-authentication mechanism, and any redelivery statement.

**https://github.com/safaricom/mpesa-api-C-Sharp/blob/master/TransactionStatus.cs**
- **Revisions:** repository HEAD `7f3d6e9e9c979c79e4c5bedd43de646623a4d6cd` (2019-08-07). The file was last changed in `29adc9cddf8806f29e6c2f0b5c5613bb367ad739` (2018-07-13).
- **Request shape only:** `Initiator`, `SecurityCredential`, `CommandID` = `TransactionStatusQuery`, `TransactionID` (blank), `PartyA`, `IdentifierType` = `"1"`, `Remarks`, `Occasion`, `QueueTimeOutURL` and `ResultURL`, with placeholders `https://ip_address:port/...`, to the sandbox `/mpesa/transactionstatus/v1/query`.
- **Not stated:** no field semantics and no result body.

### Third-party references (THIRD PARTY)

- **[pympesa](https://pympesa.readthedocs.io/en/latest/_modules/api/transaction_status.html):** describes `transaction_id` as "Unique identifier to identify a transaction on M-Pesa". It gives `IdentifierType` as 1 MSISDN, 2 Till Number and **3** Shortcode, which conflicts with the Safaricom Node example's 4. It builds `SecurityCredential` as `base64(shortcode+passkey+timestamp)` and retries with TLS verification disabled. **Not trustworthy.**
- **[Mpesa.Net](https://safaricom.github.io/Mpesa.Net/articles/transact.html):** by an individual author despite the hostname. It says Transaction Status "can be important when you did not get the callback", passes `"MKXXXX1234"`, and reads `ConversationID` from the synchronous answer.
- **Search summaries of older unofficial mirrors:** mention `TransactionID` *or* `OriginalConversationID`, not both. The pages themselves were not read.

## 3. Requirement status

| Requirement | Status | Evidence |
|---|---|---|
| Endpoint `POST /mpesa/transactionstatus/v1/query`, Bearer OAuth | SDK EXAMPLE | Node, C# |
| `CommandID` = `TransactionStatusQuery` only | SDK EXAMPLE | Node JSDoc |
| `TransactionID` is an M-Pesa transaction identifier (receipt-shaped, e.g. `LKXXXX1234`) | SDK EXAMPLE | Node README and test; pympesa and Mpesa.Net agree |
| A `CheckoutRequestID` is accepted as `TransactionID` | **No support in any source.** Treated as unsupported. | Node keeps `CheckoutRequestID` for STK Push Query only |
| `OriginalConversationID` as an alternative key | UNVERIFIED | third-party summaries only |
| `IdentifierType` values and the right value for our `PartyA` | UNVERIFIED (4 in the Node example, 1 in C#, conflicting third-party lists) | — |
| `SecurityCredential` format (certificate-encrypted initiator password) | UNVERIFIED | search snippet only |
| Synchronous fields `OriginatorConversationID`, `ConversationID`, `ResponseCode`, `ResponseDescription` | UNVERIFIED (consistent with STK Push and #35 behaviour) | Mpesa.Net reads `ConversationID` |
| Result body schema (`Result.ResultType`, `ResultCode`, `ResultDesc`, conversation IDs, `TransactionID`, `ResultParameters`, `ReferenceData`) | UNVERIFIED; only `Result.ResultDesc` appears in an SDK test | — |
| `QueueTimeOutURL` payload | UNVERIFIED | — |
| Result origin authentication (signature, MAC, mTLS, published IP ranges) | UNVERIFIED; no source mentions any | — |
| Redelivery, duplicate delivery, ordering, delivery deadline | UNVERIFIED. A search snippet attributed to Safaricom says failed callbacks are not resent. | — |
| Rate limits; `Remarks` and `Occasion` limits; URL constraints | UNVERIFIED | — |
| Sandbox versus production differences beyond the base URL | UNVERIFIED | — |
| Required organization-portal roles for the initiator | UNVERIFIED | — |

## 4. Current implementation and identifiers

### Request path

```
MCP check_transaction_status(checkout_request_id) ─┐
MCP check_payment_status(provider_transaction_id) ─┼─ TransactionService ─┐
                                                   │                      ├─ DarajaPaymentProvider
MCP run_reconciliation / POST /operator/           │                      │   .check_transaction_status(ref)
  reconciliation/run ── ReconciliationService ─────┘──────────────────────┘     └─ Real/MockDarajaClient
                                                                                    .check_transaction_status(ref)
                                                                                    = refused (default-deny, §5)
```

Since issue #45 no path reaches the network: both clients refuse every reference (§5). The request below is what the private `RealDarajaClient._submit_transaction_status_request` would send. No application code calls it; only the transport tests do.

`_transaction_status_payload(ref)` sends:
- `TransactionID` = `ref`;
- `PartyA` = the shortcode;
- `IdentifierType` = `daraja_identifier_type` (default 4);
- the configured initiator, credential, URLs, remarks and occasion.

The synchronous answer is only `query_accepted`, `request_rejected` or `unavailable` (#35). Its conversation IDs are discarded. There is no `ResultURL` or `QueueTimeOutURL` route, so every asynchronous result is lost.

### Identifiers

| Identifier | Legacy `transactions` | Governed payments | Notes |
|---|---|---|---|
| Payment, approval, claim and attempt ID | n/a | persisted | — |
| `CheckoutRequestID` | `checkout_request_id` | evidence, ownership registry | STK Push Query key |
| `MerchantRequestID` | persisted | persisted | — |
| `provider_transaction_id` | set to the `CheckoutRequestID` when the row is saved; never updated | evidence `provider_transaction_id` = callback receipt | the same name means different things on the two paths |
| `MpesaReceiptNumber` | `mpesa_receipt_number`, from a callback only | from an attributed callback only (restricted) | missing exactly when the callback was missed |
| Transaction Status `TransactionID` | was sent as the `CheckoutRequestID`; now never sent (default-deny, #45) | never sent | requirement: SDK EXAMPLE |
| `OriginatorConversationID` and `ConversationID` | discarded | n/a | needed to correlate a result |
| Result identifiers | not received | not received | schema UNVERIFIED |
| Integration account (shortcode) | configuration only | not persisted per attempt | multi-account attribution impossible |

**Consequence.** A Transaction Status query keyed by receipt is possible only when a callback already delivered the receipt. It then corroborates that callback from the same provider provenance, and adds no independence. For a **missed** STK callback we hold no receipt, and nothing supports the `CheckoutRequestID`; STK Push Query remains the fallback. No implementation should assume Transaction Status recovers missed STK callbacks until official documentation shows a receipt-free lookup.

## 5. Containment: the Transaction Status boundary is default-deny

**P0 (#42)** stopped sending references *proven* to be a `CheckoutRequestID`. That was a deny-list: an unmarked value was still sent, including a governed payment's `CheckoutRequestID` (it has no legacy row) and any arbitrary or receipt-shaped string. **Issue #45** replaced it with default-deny.

**Eligible references: none.** `RealDarajaClient.check_transaction_status` and `MockDarajaClient.check_transaction_status` refuse every reference before anything is sent: no OAuth token, no Transaction Status request, and **no substitute STK Push Query**. The decision does not depend on the reference's type, attributes or format. No reference this application holds is a verified, provider-supported `TransactionID`:
- the `TransactionID` contract is SDK EXAMPLE only;
- callback receipts are unsigned;
- ownership-registry membership proves provenance, not provider authentication;
- the asynchronous result is not ingested.

A reference becomes eligible only when issue #42 delivers a verified identifier contract, authenticated provider evidence and an authorized query mechanism.

**Refusal labels.** Both labels mean the same thing: no provider inquiry was sent, and the payment outcome is unknown. Neither is a payment failure, a completion or a settlement, and neither authorizes a retry or resubmission. Every refusal has `result_code` `""` and `error_category` `validation_error`.

| `status` | When | Fixed description |
|---|---|---|
| `unsupported_reference` | the reference is proven to be a `CheckoutRequestID` (marked `CheckoutRequestReference`) | "A Transaction Status request was not sent: a CheckoutRequestID is not a supported Transaction Status identifier; the payment outcome is unknown." |
| `unverified_reference` | anything else: an unknown kind, a receipt-shaped string, a callback receipt, or a marked value whose type was lost | "A Transaction Status request was not sent: the reference is not a verified, provider-supported Transaction Status identifier; the payment outcome is unknown." |

A refused value is never echoed as `provider_transaction_id` or `provider_reference`. `checkout_request_id` is echoed only for `unsupported_reference`.

**Typed provenance** (`app.payments.references`): `TransactionService` classifies each reference as a `ReferenceClassification`. Provenance and verification are separate fields:

| Call site | `reference_kind` | `reference_provenance` | Result |
|---|---|---|---|
| Value equal to a stored legacy transaction's `checkout_request_id` (both MCP status tools) | `checkout_request_id` | `legacy_transaction` | `unsupported_reference` |
| MCP `check_transaction_status`, no legacy row | `checkout_request_id` | `declared_checkout_request_id` | `unsupported_reference` |
| MCP `check_payment_status`, no legacy row (including a governed `CheckoutRequestID` or a receipt) | `unknown` | `caller_supplied` | `unverified_reference` |
| Legacy reconciliation, the row's own `checkout_request_id` | (marked) | — | `unsupported_reference` |
| Legacy reconciliation, a stored `provider_transaction_id` of unknown kind | (unmarked) | — | `unverified_reference` |

`reference_verification` is always `unverified`. There is no constructor, enum member or function that produces another state, and the clients never consult a classification.

`account_scope` (environment and shortcode) is not persisted with any reference, so it is always `None`.

The governed ownership registry is **not** consulted. It cannot establish provider authentication, and answering differently for a governed payment would reveal another issuer's payment to any caller. A governed `CheckoutRequestID` is therefore refused exactly like an unknown value.

Legacy reconciliation reports either refusal as `provider_status_unknown`, with `provider_evidence` `not_queried`. Other providers (the Airtel mock) are unchanged.

**Compatibility (deliberate; approved for #45):**
- **Changed:** Daraja `check_payment_status` is unavailable for every current reference. A stored `CheckoutRequestID` gives `unsupported_reference`; any other value gives `unverified_reference` instead of a `query_accepted` acknowledgement. Mock mode refuses identically. A refused response no longer carries `provider_transaction_id` or `provider_reference`.
- **Added (optional fields):** `reference_kind`, `reference_provenance` and `reference_verification`, in the status tools' `data` and in the `transaction_status_checked` audit event.
- **Unchanged:** the response shape otherwise, `allowed` (`true`: the policy allowed the check and the adapter declined it), `finding_type`, the summary counters, policy refusals, operator authorization (admin) and STK Push Query.

## 6. Result-intake design (provisional; not implemented)

Every schema assumption here is **provisional** until official documentation or controlled sandbox evidence is archived.

### Five things that must not be conflated

1. **URL possession.** A request reached our `ResultURL`. This proves only that the sender knew the URL.
2. **Query correlation.** The body names a conversation ID or `TransactionID` matching a query we issued. This shows consistency with our records, *not* origin: anyone who saw the query or the URL can produce a matching body.
3. **Provider-origin authentication.** Cryptographic or network proof that Safaricom sent it, such as a signature, MAC, mTLS or a published source-IP range. **UNVERIFIED: no mechanism is documented.** An unsigned callback is never "authenticated" because it matches stored identifiers.
4. **Evidence integrity.** The stored body is byte-for-byte what was received: content-addressed, append-only and tamper-evident. This protects *our* copy, not its truth.
5. **Independently reconciled financial authority.** Agreement with an authoritative ledger source (a statement, feed or settlement record), which Transaction Status can never be. A result stays `provider_operational` evidence at best, with `proves=∅` in `reconciliation_evidence.py` until a verified contract says otherwise.

Receiving, correlating or storing a result never establishes completion, collection-account credit or settlement.

### Shape (later phases)

- **Query ledger** (append-only), holding:
  - the query ID and the governed attempt;
  - the issuer scope and the integration account (shortcode, recorded when the query is sent);
  - the `TransactionID` sent and the synchronous conversation IDs;
  - a capability-token hash and its expiry;
  - the requesting operator.

  Queries are created only by governed recovery, by an operator, never automatically.
- **Receiver:** disabled unless explicitly configured. It applies a size cap, a strict provisional schema and a constant-time token-hash check, and returns no provider text.
- **Result intake** (append-only, as in E3.5c): provider-scoped, content-addressed and restricted. Its `intake_reason` is one of `matched`, `unknown_conversation`, `expired_token`, `owner_mismatch` or `malformed`. Unknown and ownerless results are quarantined and listed to no one without scope.
- **Attribution** goes only through the query ledger. Attributed results are appended through the E3.5a recorder as a `transaction_status_result` observation with an "unsigned, delivered" verification level.

### Capability-token risks

| Risk | Treatment |
|---|---|
| **Leakage** | The token is in a URL, so it can appear in proxy, load-balancer, provider and APM logs and in `Referer`. Log path templates only; keep the token in the path, not the query string; store only its hash. Anyone holding it can forge within the window. |
| **Exhaustion** | One token per query, single-use for a *matched* result, with expiry. A flood of bad requests must not consume or lock a valid token: rate-limit unmatched requests and never invalidate on failure. |
| **Retries** | If Safaricom redelivers (UNVERIFIED), a single-use token would reject a legitimate retry. So an identical body after first use is accepted as a no-op duplicate (same fingerprint); only a *different* body after use is a conflict. |
| **Delivery order** | Results can arrive after expiry, after a `QueueTimeOutURL` call, or out of order. Late results are retained as `expired_token` for investigation, never discarded or applied. |
| **Conflicting redeliveries** | Every distinct body under one conversation is kept. A conflict marks the payment `reconciliation_required` and opens a recovery case; nothing is overwritten. |

A missing or timed-out result is `outcome_unknown`. It never authorizes resubmission, and `resubmission_safe` stays `Literal[False]`.

## 7. Prerequisites before P1

1. **Official documentation:** the Transaction Status documentation rendered and archived in this repository (PDF or HTML with an access date): request fields, `IdentifierType`, `TransactionID` and `OriginalConversationID` semantics, the result and timeout bodies, result codes and limits.
2. **Provider confirmation:** written answers from Safaricom API support on result authentication or IP ranges, redelivery behaviour, and whether any STK-originated lookup works without the receipt.
3. **Sandbox fixtures:** captured by the operator (not by automated tooling here), redacted, and committed as provisional fixtures.
4. **Production readiness:** production initiator roles, a certificate-encrypted credential, and the correct `IdentifierType` for our `PartyA`.

## 8. Phases

| Phase | Content | Migration | Activation |
|---|---|---|---|
| P0 (this change) | This document; containment of known `CheckoutRequestID`s | no | none |
| P1 | Persist the integration account and the synchronous conversation IDs; a pure, unwired result parser with provisional fixtures | yes | none |
| P2 | Query ledger, inactive receiver and intake table, quarantine; tests for forgery, replay, conflict, ownerless and oversize results | yes | the route is unregistered unless explicitly enabled |
| P3 | Governed, operator-initiated query by receipt; evidence through E3.5a | no | operator only, behind existing gates |
| P4 | Retire the legacy Transaction Status path | no | — |

**Each phase depends on:**
- **P1:** the synchronous field names.
- **P2:** the result schema and the authentication answer.
- **P3:** the `TransactionID` requirement.

No phase gives Transaction Status reconciliation, completion or settlement authority.
