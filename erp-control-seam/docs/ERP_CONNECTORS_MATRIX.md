# ERP connectors: what each one guarantees, and what it does not

This compares the external ledgers the control seam can write through `adapters.port.ExternalLedgerPort`: the reference double and the four Wave-1 connectors (Oracle NetSuite, Microsoft Dynamics 365 Business Central, Xero, QuickBooks Online). It says what each ERP lets the connector guarantee, which race stays open, and what catches it when it happens.

**Read this first.** Every connector was built from vendor documentation and tested against a fake server that plays that documentation (`verification = contract-mock`). None has run against a live tenant. Each fact behind a flag is listed, with its source, in [connectors/SOURCES.md](connectors/SOURCES.md). The table below is generated from the code (`adapters/matrix.py`) and a test fails if this document drifts from it.

## How to read the table

- **Native fencing token.** The ERP itself refuses a write carrying an older token. Only the test double has it. Without it, a request that already left cannot be stopped: it may land after recovery gave it up. Every connector then relies on the same detection: reconciliation lists the late document as `ORPHAN_GL_ENTRY` (or `DUPLICATE_ORIGIN` if it is a second one), locks the PO and takes autonomy away; if the bill is later re-signed and the seam adopts it beyond the received quantity, the PO is locked again (`ADOPTED_BEYOND_LIMITS`) until a person signs the unlock.
- **Unique origin key.** A field the ERP keeps unique, where the connector writes the seam's origin, so a retry can never create a second document. Without it, the connector finds its own documents by a natural key (vendor + invoice number for bills) and binds each one to at most one origin in its own SQLite notebook. It takes a document found there for its own write only once a create of that origin went out without a definite refusal, and never when two such creates share the key (`ORIGIN_KEY_AMBIGUOUS`: a read that cannot answer, never "not there"). A live document under the key that cannot be this origin's write refuses the create (`DOC_NUMBER_TAKEN_IN_LEDGER`): one bound to another origin, one the ERP shows someone else created, or any one found before a create of this origin went out. It is neither adopted nor written a second time. One that may be this origin's earlier write but cannot be taken yet leaves the outcome unknown, and the reservation stays.
- **Retry idempotency key.** A header or parameter that makes the ERP answer a repeated request with the original answer. It protects a re-send of the same request; it is not a uniqueness constraint.
- **Optimistic version check.** An ETag or SyncToken that refuses a change to a record someone edited meanwhile. The seam uses it when it deletes a draft PO.
- **Draft PO can be deleted.** Rolling back a draft PO removes it from the ledger. Without a version check, the delete cannot tell whether someone edited the draft first.
- **Bill can land pending approval.** The connector can create the bill so that a person approves it inside the ERP (Level 1 / safe-staging). The seam counts it as written (`STAGED`). Without it, a bill posts as it is written.
- **Bill carries a native PO link.** The ERP stores which PO a bill belongs to. Without it, the connector keeps the link in its notebook, and a bill typed directly in the ERP shows as belonging to no PO (`UNLINKED`).
- **Minimum recovery age.** Recovery refuses to run before the ledger can no longer land a write (`RECOVERY_BEFORE_LEDGER_TIMEOUT`). Where the ERP documents a processing ceiling, the age must be above it.
- **Verified against.** `reference-double` is the test double; `contract-mock` means built from documentation and tested against a fake server; `sandbox` and `production` would need a run against a real tenant.

## Capabilities (generated)

<!-- capabilities:begin -->
| | simulated | netsuite | business_central | xero | quickbooks |
|---|---|---|---|---|---|
| Native fencing token | yes | no | no | no | no |
| Unique origin key the ERP enforces | yes | yes | no | no | no |
| Retry idempotency key | no | no | no | yes | yes |
| Optimistic version check (ETag, SyncToken) | no | no | yes | no | yes |
| Draft PO can be deleted | yes | yes | yes | yes | yes |
| Bill can land pending approval | no | yes | yes | yes | no |
| Bill carries a native PO link | yes | yes | no | no | yes |
| Minimum recovery age | 0 (fences natively) | set per instance, above 0 (no ceiling documented) | above 600 s (documented ceiling) | set per instance, above 0 (no ceiling documented) | above 120 s (documented ceiling) |
| Verified against | reference-double | contract-mock | contract-mock | contract-mock | contract-mock |

### Known gaps, as each connector declares them

**simulated** — tax and rounding: SUBLEDGER_LINE_RULE: no tax; every line priced with line_amount_minor, as the subledger

- `NO_TAX_MODEL`: lines are priced with the subledger's own rule, so reconciliation cannot surface a rounding or tax difference
- `NO_BILL_STAGING`: a bill is POSTED the moment it is written; there is no pending-approval state
- `NO_VERSION_CHECK_ON_DELETE`: unlink_draft cancels a draft without checking whether someone edited it
- `NOT_RUN_AGAINST_A_LIVE_LEDGER`: a SQLite test double, not an ERP

**netsuite** — tax and rounding: ERP_COMPUTES: NetSuite prices the lines and computes tax with its own engine; the net is compared with the seam's under the parity policy, and the tax is frozen the first time the bill is read as posted

- `NO_NATIVE_FENCING`: NetSuite takes no fencing token; a request that already left can land after recovery gave it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO
- `NO_VERSION_CHECK_ON_DELETE`: no ETag or If-Match is documented for the record API, so a draft PO is deleted even if someone edited it in NetSuite meanwhile
- `NOT_RUN_AGAINST_A_LIVE_LEDGER`: built from the documentation and tested against tests/fakes/netsuite.py
- `UNIQUE_EXTERNAL_ID_IMPLIED`: the help says a record is identified by type plus external ID, not that a second one is refused; if one lands, reconciliation reports it as DUPLICATE_ORIGIN
- `STAGING_DEPENDS_ON_THE_ACCOUNT`: a bill is sent as Pending Approval, but SuiteApprovals does not route records made through web services; a bill that posts anyway raises BILL_POSTED_NOT_STAGED
- `FIELD_NAMES_ASSUMED`: vendor bill field names and the purchaseOrder-to-vendorBill transform are the connector's assumptions; the documentation read shows the generic forms only
- `TAX_BASELINE_AT_FIRST_POSTED_READ`: a tax edit made between approval in NetSuite and the first read is not seen

**business_central** — tax and rounding: ERP_COMPUTES: Business Central prices the lines and computes tax from its own setup; the connector sends net unit costs, reads the invoice totals, compares the net with the seam's under the parity policy when the document is created and at every reconciliation, and freezes the tax the first time the bill reads as posted

- `NO_NATIVE_FENCING`: Business Central takes no fencing token; a request that already left can land after recovery gave it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO
- `NO_UNIQUE_ORIGIN_KEY`: no field holds the seam's origin and vendorInvoiceNumber is not documented as unique; a document is found by vendor plus number. Before the first send one already there is refused (DOC_NUMBER_TAKEN_IN_LEDGER); after a lost answer the one there is taken for the write, even one typed meanwhile, whose amounts are still reconciled; a second one under that key is reported as DUPLICATE_ORIGIN
- `NO_NATIVE_PO_LINK`: orderId and orderNumber are read-only, so a bill is not tied to its PO in BC; a bill is reported under the PO it was written for, a move made in BC cannot be seen, and only a bill BC made from an order reports that order
- `NOT_RUN_AGAINST_A_LIVE_LEDGER`: built from the documentation and tested against tests/fakes/business_central.py
- `PO_NUMBER_NEEDS_MANUAL_NOS`: the seam's PO number is written into purchaseOrder.number, which BC refuses (nothing written) unless the purchase-order number series allows manual numbers; a number BC does not keep raises NATURAL_KEY_NOT_KEPT, and that draft cannot be found again after a lost answer
- `SEVERAL_LINES_IN_ONE_DEEP_INSERT`: deep insert is documented with one nested line; every line is nested in one POST and the document is read back: a net other than the signed one is deleted and refused as ERP_TOTALS_DIFFER, or left in flight with CREATE_NOT_UNDONE when the delete fails
- `RECOVERY_AGE_ABOVE_THE_ABORT`: a recovery age of 600 seconds or less is refused, since Business Central aborts a request it cannot answer within 10 minutes (504) and a request may wait in its queue for 8 of them; whether an aborted request is rolled back is not documented, and one that still lands is ORPHAN_GL_ENTRY
- `POST_IS_A_SECOND_REQUEST`: direct landing creates a draft, then calls Microsoft.NAV.post; a post that is refused, unconfirmed or not checked leaves the bill staged with BILL_LEFT_STAGED or BILL_POST_UNCONFIRMED
- `READ_INTENT_OVERRIDE`: reads send Data-Access-Intent ReadWrite so a lookup after a lost answer never reads a lagging replica; an entry in page 9880 Database Access Intent List outranks the header
- `TAX_BASELINE_AT_FIRST_POSTED_READ`: a tax edit made between posting in BC and the first read is not seen
- `FIELD_FORMS_ASSUMED`: the ETag in @odata.etag, enum values with a space in both spellings, and vendorInvoiceNumber kept uppercased were not seen in a live answer

**xero** — tax and rounding: ERP_COMPUTES: Xero prices each line (Quantity x UnitAmount, sent Exclusive with unitdp=4) and computes its tax from the line's tax rate; net = SubTotal, tax = TotalTax, gross = Total, compared under the parity policy, and the tax is frozen the first time the bill is read as posted

- `NO_NATIVE_FENCING`: Xero takes no fencing token; a request that already left can land after recovery gave it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO
- `NO_UNIQUE_ORIGIN_KEY`: no bill field is kept unique for an origin (InvoiceNumber is unique only for ACCREC); a live bill of the contact under the invoice number that this app did not create refuses every create (DOC_NUMBER_TAKEN_IN_LEDGER); after a lost answer only a bill this app created is taken for the write; a second bill under one key is reported as DUPLICATE_ORIGIN
- `NO_NATIVE_PO_LINK`: a Xero bill has no purchase-order field; a bill this connector wrote reports the PO of its intent and any other bill reports UNLINKED, so a bill moved between POs in Xero is not seen
- `NO_VERSION_CHECK_ON_DELETE`: the spec has no ETag or If-Match; a draft PO that reads DRAFT or SUBMITTED is deleted even if someone edits it between that read and the delete
- `NOT_RUN_AGAINST_A_LIVE_LEDGER`: built from the OpenAPI spec and the official SDKs, tested against tests/fakes/xero.py
- `IDEMPOTENCY_KEY_RETENTION_UNKNOWN`: the spec promises that a retry with the same Idempotency-Key is not processed twice, not how long a key is kept nor what a reused key with another body answers; a late write whose key expired lands twice, and reconciliation reports DUPLICATE_ORIGIN
- `DRAFT_IMPACT_ASSUMED`: the spec shows a bill written unapproved and approved later, not what a DRAFT does to the books; a staged bill is taken to be off the ledger until someone approves it in Xero
- `ITEM_DEFAULTS_ASSUMED`: lines carry ItemCode, Description, Quantity and UnitAmount only; AccountCode and TaxType must come from the item in Xero, or Xero refuses the bill and nothing is written
- `ROUNDING_RULE_UNDOCUMENTED`: LineAmount = Quantity x UnitAmount, but its rounding to the currency is not documented; a cent apart from the seam's half-up rule is reported under the parity policy
- `LISTED_TOTALS_WITHOUT_ROUNDING_AMOUNT`: the listing does not return the opt-in RoundingAmount; the connector never sends one, but a bill another integration wrote with it can list a gross that does not add up (LEDGER_TOTALS_INCONSISTENT)
- `PO_UNIT_PRICE_TWO_DECIMALS`: /PurchaseOrders takes no unitdp, so a draft whose unit price needs more than two decimals is refused (UNIT_PRICE_TOO_PRECISE) instead of rounded
- `TAX_BASELINE_AT_FIRST_POSTED_READ`: a tax edit made between approval in Xero and the first read is not seen
- `PO_DELETE_BY_STATUS_INFERRED`: that updating a PO to Status DELETED deletes it is read from the way the spec deletes a bank transfer, not stated for POs; the connector reads the PO back and wants DELETED before it says the draft is gone

**quickbooks** — tax and rounding: ERP_COMPUTES_ON_NET_LINES: lines go out net, Amount = qty x unit price rounded half-up per line (the seam's rule), TaxExcluded for a non-US company and no tax model for a US one; QuickBooks computes TxnTaxDetail.TotalTax and TotalAmt (gross). The net read back is the sum of the expense lines, or TotalAmt minus TotalTax on a tax-inclusive bill; the tax is frozen the first time the bill is read as posted

- `NO_NATIVE_FENCING`: QuickBooks takes no fencing token; a create that already left can land after recovery gave it up (a request may run 120 s). BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO
- `NO_UNIQUE_ORIGIN_KEY`: no QuickBooks field keeps the seam's origin unique; a document is tied to it through the notebook or, after a lost answer, by vendor plus DocNumber under an intent of this connector; one no single intent explains is listed as an orphan
- `NO_BILL_STAGING`: a Bill has no draft or pending state the API can set (TxnApprovalInfo is read-only); every bill posts as it is written, so the connector is built with landing='direct'
- `NOT_RUN_AGAINST_A_LIVE_LEDGER`: built from the official SDK schemas and developer.intuit.com, tested against tests/fakes/quickbooks.py
- `DOC_NUMBER_UNIQUE_PER_COMPANY`: QuickBooks can refuse a DocNumber already used by that transaction type in the company, whatever the vendor (6140; whether that depends on a company preference was not found); the connector refuses such a document before it is sent (DOC_NUMBER_TAKEN_IN_LEDGER), voided or not, and it needs a person
- `REQUEST_ID_REPLAYS_REFUSALS`: the request id comes from the origin, so the same origin sent again after a refusal may get the first refusal back while QuickBooks remembers the id; a retry then needs a revision
- `QUERY_LITERALS_RESTRICTED`: the query language's escaping rules were not found; a DocNumber with a quote, a backslash or a non-printing character is refused before anything is sent (DOC_NUMBER_NOT_QUERYABLE)
- `LISTING_PAGED_BY_POSITION`: bills are listed 1000 at a time by position; a page that repeats a bill is refused, but a bill deleted during the listing can push another out of it until the next reconciliation
- `LINE_AMOUNT_ROUNDING_ASSUMED`: if QuickBooks compares Amount with qty x unit price exactly, a line with a fraction of a cent is refused (6070): a definite refusal, nothing written
- `APPROVAL_WORKFLOW_READ_AS_NAMED`: TxnApprovalInfo of a company approval workflow is read as its names say (pending is staged, rejected is not live); its accounting effect was not found in the sources read
- `FIELD_NAMES_PARTLY_ASSUMED`: the PurchaseOrder line shape, CurrencyRef on every transaction and the status Voided on a voided bill are assumptions; a voided bill without it still reads with amounts that differ
- `TAX_BASELINE_AT_FIRST_POSTED_READ`: a tax edit made in QuickBooks before the first read of the posted bill is not seen
<!-- capabilities:end -->

## Per ERP

### Reference double (`simulated`)

SQLite, in-process, fences natively and keeps one document per origin with a unique index. It prices lines with the subledger's own rule, so it cannot show a rounding or tax difference. It is the reference the contract suite holds every connector to.

### Oracle NetSuite (`netsuite`)

- **Idempotency.** The seam's origin goes into `externalId` (`NARVI_bill-…`); NetSuite identifies a record by type plus external ID and the connector looks it up with `eid:` before every create and after every lost answer. `PUT … eid:` (upsert) is never used: a retry must not overwrite an accountant's edit. The documented idempotency header is for asynchronous requests only, and the connector is synchronous.
- **Race left open.** No fencing token: a request in flight can land after recovery. Detected as `ORPHAN_GL_ENTRY`; a second document under one external ID, if NetSuite ever accepted one, as `DUPLICATE_ORIGIN`.
- **Tax and rounding.** NetSuite computes line amounts and tax. The net is compared with the seam's under the connector's `ParityPolicy` (exact by default; a tolerated cent is reported as `ROUNDING_TOLERATED` and locks nothing); the tax is frozen the first time the bill is read as posted, and an edit after that is `EXTERNAL_TAX_EDIT`.
- **Staging.** Bills are made from their PO by record transformation and sent as *Pending Approval*. SuiteApprovals does not route records made through web services, so a bill can post anyway: the connector raises `BILL_POSTED_NOT_STAGED`.
- **Limits.** The concurrency limit answers 429 with no `Retry-After`; the connector waits with doubling delays, a bounded number of times, then refuses (`ERP_RATE_LIMITED`, nothing written). Listing bills uses SuiteQL, paged and validated, then one GET per bill.
- **Level 0.** Saved-search CSV exports, one per document type; the column labels are this module's assumptions and can be overridden. Agreed prices come from purchase contract lines, held at their base rate: quantity tiers are not read.

### Microsoft Dynamics 365 Business Central (`business_central`)

- **Idempotency.** No field can hold the seam's origin, and no idempotency header is documented. The connector writes its intent in its notebook (origin → vendor + vendor invoice number; for a draft PO, vendor + PO number), sends the document and all its lines in one deep insert ("one atomic request"), and after a lost answer looks it up by that key with an OData `$filter`. A draft PO's number goes into `number`, which needs *Manual Nos.* on the number series (`PO_NUMBER_NEEDS_MANUAL_NOS`).
- **Race left open.** No fencing token and no unique key. A request already sent can land after recovery gave it up. Recovery waits more than 600 s, past the 10 minutes after which Business Central aborts a request (504), but whether an aborted request is rolled back is not documented. A late landing is `ORPHAN_GL_ENTRY`; a second document under one key, `DUPLICATE_ORIGIN`. BC records no creator, so after a lost answer a document someone typed under the same vendor and number can be taken for the write; its amounts are still reconciled.
- **Tax and rounding.** BC prices the lines and computes the tax. The connector reads each new document back at once: one whose vendor, currency or net is not what was signed (beyond the parity tolerance) is deleted with `If-Match` and refused (`ERP_TOTALS_DIFFER`). With exact parity, a one-cent rounding difference is therefore refused when the bill is created, not written and reported later. Only a document that carries the vendor and number just sent is ever deleted. The tax is frozen the first time the bill is read as posted (`EXTERNAL_TAX_EDIT` afterwards).
- **Staging.** The API creates a Draft (`STAGED`). Direct landing posts it with `Microsoft.NAV.post`; a post that fails leaves the bill staged with `BILL_LEFT_STAGED` or `BILL_POST_UNCONFIRMED`, never a refusal, since the bill exists by then.
- **Version check.** Deleting a draft PO sends the ETag of a fresh read (`If-Match`, never `*`): an edit in between makes BC refuse the delete, a definite "nothing deleted".
- **Limits.** 429 with no `Retry-After`: bounded doubling delays, then `ERP_RATE_LIMITED`. Reads send `Data-Access-Intent: ReadWrite`, so a lookup after a lost answer never reads a lagging replica (an entry on page 9880 can override it). Listing follows `@odata.nextLink` only on the connector's own path and only with the query it sent.
- **Level 0.** CSV of list pages (Purchase Lines, Posted Purchase Receipt Lines, Posted Purchase Invoice Lines, Item Ledger Entries); the captions are assumptions and can be overridden. A blank currency is the company's local one once it is declared (`home_currency`). Agreed prices come from purchase price list lines; a quantity break or a second unit is a second agreement in force, and P2P_7 marks the line ambiguous where Business Central would take the best price.

### Xero (`xero`)

- **Idempotency.** No bill field is unique for an origin (`InvoiceNumber` is unique only on sales invoices). The connector keeps its intent in its notebook (origin → contact + invoice number) and sends every create with an `Idempotency-Key` made from the origin: the specification promises that a retry with it is not processed twice, not how long a key is kept. After a lost answer it looks only among the bills its own app created (`createdByMyApp`). A draft PO is found by its number, unique in the organisation, and must still carry the origin in `Reference`.
- **Race left open.** No fencing token: a late landing is `ORPHAN_GL_ENTRY`, and a copy whose key Xero no longer remembers lands twice and is `DUPLICATE_ORIGIN`. A live bill of the contact under the invoice number that this app did not create refuses every create, a first one or a retry (`DOC_NUMBER_TAKEN_IN_LEDGER`). Such a bill is never taken for the seam's: it shows as the duplicate of the seam's bill, or as an orphan.
- **Tax and rounding.** Lines go `Exclusive` with `unitdp=4`; Xero computes each line's tax and lets a user override it. Net = `SubTotal`, tax = `TotalTax`, gross = `Total`. How `LineAmount` is rounded is not documented: a cent apart from the seam's half-up rule is reported under the parity policy.
- **Staging.** Bills land as `DRAFT` (staged) or `AUTHORISED` (direct); `SUBMITTED` is never sent. A bill has no PO field: one this connector wrote reports the PO of its intent, any other reads `UNLINKED`.
- **No version check.** The specification has no ETag. A draft PO is deleted by setting its status to `DELETED` (inferred from how the specification deletes a bank transfer) and only while it reads `DRAFT` or `SUBMITTED`; an edit between that read and the delete is not seen (`NO_VERSION_CHECK_ON_DELETE`).
- **Limits.** 429 with `Retry-After` in seconds, as Xero's official SDKs read it; the `xero-tenant-id` header on every request.
- **Level 0.** Bill exports only: no source read shows receipts, inventory adjustments or a PO export, and Xero keeps no agreed purchase prices, so P2P_2 to P2P_8 answer `NOT_EVALUABLE`. Contact names are hashed. A bill is told apart by contact, number, date and status, and two identical bills read as one show up as `REPEATED_LINES`.

### QuickBooks Online (`quickbooks`)

- **Idempotency.** `requestid` on every write, made from the origin: Intuit documents that a repeated request ID gets the original answer (or error 600, read as "may have written", never as a refusal). `DocNumber` is "not a system-level idempotency key", so the connector also keeps its intent (vendor + DocNumber, at most 21 characters, refused rather than cut) and looks the bill up after a lost answer. A DocNumber a query could not carry safely (a quote, a backslash) is refused before anything is sent.
- **Race left open.** No fencing token. A request runs at most 120 s, so recovery waits longer; a late landing is `ORPHAN_GL_ENTRY`. QuickBooks can refuse a DocNumber already used in the company by any vendor (6140): the connector refuses it before sending (`DOC_NUMBER_TAKEN_IN_LEDGER`), voided or not, and a person decides.
- **Tax and rounding.** Lines go net, `Amount` = quantity × unit price rounded half-up per line (the seam's rule); `TaxExcluded` for a non-US company, no tax model for a US one. QuickBooks computes `TxnTaxDetail.TotalTax` and `TotalAmt` (gross); the net is the sum of the expense lines.
- **No staging.** A bill has no draft state the API can set, so bills land directly only (`NO_BILL_STAGING`). The PO link is native (`LinkedTxn`, `TxnType` PurchaseOrder).
- **Version check.** Deleting a draft PO sends the `SyncToken` of a fresh read; a stale one is a definite refusal (5010). A 200 carrying a `Fault` is a refusal only when it is a validation or authorization fault; any other is an unknown outcome.
- **Limits.** On 429, wait 60 s: one documented wait, then `ERP_RATE_LIMITED`. A query returns at most 1000 entities, so listing pages by position, and a page that repeats a bill stops the read.
- **Level 0.** Report exports (Open Purchase Order Detail, Purchases by Product/Service Detail, Inventory Valuation Detail). No receipts, so P2P_2 and P2P_5 answer `NOT_EVALUABLE`; a bill report has no PO column, so P2P_3 does too unless one is mapped. Vendor names and Created By are hashed; a single-currency company declares its currency (`home_currency`). QuickBooks keeps no agreed purchase prices: the client fills the generic template from its contracts, with each vendor named as the reports name it.

## Limits every connector shares

- Nothing has run against a live tenant; each connector needs a sandbox run before `verification` can say more than `contract-mock`.
- A listing holds at most 1,000,000 documents and is refused beyond that; reconciliation lists every live bill, so a large ledger needs a scoped listing first.
- The input tax is not checked against the vendor's invoice: the seam signs the net, and the tax is whatever the ERP computed.
- A bill rejected in the ERP after it landed pending approval cannot be mirrored: the purchase order stays locked until the ledger is corrected.
