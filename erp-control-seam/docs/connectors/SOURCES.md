# Sources behind the connectors

Every capability a connector declares, and every HTTP behaviour its fake plays, comes from one of the sources below. A line marked **assumed** is a working assumption the connector and its fake share; nothing has been checked against a live tenant (`verification = "contract-mock"` on every connector). Read on 2026-11-19 unless noted.

| Mark | Meaning |
|---|---|
| ✓ | Read in the vendor's own documentation or official API specification |
| assumed | Not found in what was read; the connector depends on it, and it must be checked in a sandbox |
| not relied on | Not found, and the connector was built so that it does not matter |

## Oracle NetSuite (SuiteTalk REST web services)

| Fact | Mark | Source |
|---|---|---|
| A record is identified by its type plus an external ID; the REST URL takes `eid:<externalId>` wherever an internal ID goes; external IDs hold letters, digits, `_` and `-` | ✓ | [Using External IDs](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_156334828635.html) |
| `PUT .../<type>/eid:<id>` is an upsert (create or update) | ✓ | same page; the connector never uses it, so a retry can never overwrite an accountant's edit |
| `POST /record/v1/<type>` answers 204 with the new record's URL in `Location` | ✓ | [Creating a record instance](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_1545141395.html) |
| `DELETE /record/v1/<type>/<id>` answers 204 | ✓ | [Deleting a record instance](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_1545142287.html) |
| Record transformation: `POST /record/v1/<type>/<id>/!transform/<target>` | ✓ generic form (salesOrder → invoice); purchaseOrder → vendorBill **assumed** | [Transforming records](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_157901123882.html) |
| Sublists come back as `"<sublist>": {"items": [...]}` | ✓ | [Working with sublists](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/chapter_1545142407.html) |
| `expandSubResources=true` returns the sublist lines | assumed | not found in the pages read |
| SuiteQL: `POST /services/rest/query/v1/suiteql`, `Prefer: transient` required, body `{"q": ...}`, `limit`/`offset`, answer with `items`, `count`, `offset`, `totalResults` | ✓ | [Executing SuiteQL queries through REST](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_157909186990.html) |
| `transaction` table with `type = 'VendBill'` | assumed | the SuiteQL page shows only `FROM transaction`; column names live in the account's Records Catalog |
| Error body: `type`, `title`, `status`, `o:errorDetails[{detail, o:errorCode}]`; concurrency limit answers 429 `CONCURRENCY_LIMIT_EXCEEDED`; no `Retry-After` documented | ✓ | [REST web services error handling](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_156570709583.html) |
| `X-NetSuite-idempotency-key` is documented for asynchronous requests (`Prefer: respond-async`); a repeated key answers `IDEMPOTENCY_ERROR` | ✓ | [Asynchronous request processing](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/subsect_164494900632.html); the connector is synchronous, so `supports_retry_idempotency_key = False` |
| No ETag / `If-Match` on the record API | not found | GET, PATCH and PUT pages; hence `NO_VERSION_CHECK_ON_DELETE` |
| What a POST with a repeated `externalId` answers | not relied on | a 4xx is re-checked by looking the external ID up before it is taken as a refusal |
| A vendor bill "Pending Approval" has no accounting impact; "Approved" does; bills default to Approved | ✓ | [Vendor Bill Approvals](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2373552.html) |
| Records created through CSV import, scripts, web services or RESTlets are not routed for approval (SuiteApprovals) | ✓ | [SuiteApprovals workflow states](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_0602080723.html); hence `STAGING_DEPENDS_ON_THE_ACCOUNT` and the `BILL_POSTED_NOT_STAGED` alert |
| A duplicate vendor reference number is only a warning on save | ✓ | [Entering a vendor bill](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_161968486146.html); the seam refuses it itself (`DUPLICATE_INVOICE_NUMBER`) |
| Vendor bill JSON field names (`tranId`, `entity`, `currency`, `approvalStatus` ids 1/2/3, `status`, `createdFrom`, `total`, `taxTotal`, `item.items[].amount`) | assumed | no vendor bill field list in the pages read |
| Saved-search CSV column labels used by the Level-0 normalizer | assumed | see `adapters/level0/netsuite.py`; any label can be overridden |

## Microsoft Dynamics 365 Business Central (API v2.0)

| Fact | Mark | Source |
|---|---|---|
| Endpoint `https://api.businesscentral.dynamics.com/v2.0/<environment>/api/v2.0`, or `/v2.0/<user domain>/<environment>/api/v2.0`; resources under `companies({id})` | ✓ | [Endpoints for the APIs](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/endpoints-apis-for-dynamics) |
| `purchaseInvoice`: `vendorInvoiceNumber` is the only free reference field; totals `totalAmountExcludingTax`, `totalTaxAmount`, `totalAmountIncludingTax` and `orderId`/`orderNumber` read-only; status Draft, In Review, Open, Paid, Canceled, Corrective; bound action `Microsoft.NAV.post` → 204 | ✓ | [purchaseInvoice resource](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_purchaseinvoice) |
| `POST companies({id})/purchaseInvoices` → 201, a Draft | ✓ | [Create purchaseInvoices](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_purchaseinvoice_create) |
| Deep insert: "create a new invoice and one line in one atomic request" | ✓ | [Create purchaseInvoiceLines](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_purchaseinvoiceline_create) |
| Several nested lines in one deep insert | assumed | the example nests one line; the connector reads the new document back and deletes it if its net is not the signed one |
| DELETE requires `If-Match` → 204; PATCH requires `If-Match` with "a retrieved ETag or `*`" | ✓ | [Delete](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_purchaseinvoice_delete), [Modify data with OData](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-odata-to-modify-data); the connector never sends `*` |
| The ETag in `@odata.etag`, and the status a stale one answers | assumed / not relied on | not on the pages read; any 4xx on a delete is a definite "nothing deleted" |
| Lines: `quantity`, `unitCost`; `taxPercent`, `totalTaxAmount`, `amountIncludingTax` read-only; no link to a PO or receipt | ✓ | [purchaseInvoiceLine resource](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_purchaseinvoiceline) |
| `purchaseOrder`: GET/POST/PATCH/DELETE, status Draft, In Review, Open; `number` is not marked read-only; `purchaseReceipt`: GET only | ✓ | [purchaseOrder](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_purchaseorder), [purchaseReceipt](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_purchasereceipt) |
| "You may not enter numbers manually … activate Manual Nos." (`Application_DialogException`); `Request_EntityChanged`, `Internal_EntityWithSameKeyExists`, `Authentication_InvalidCredentials`; no HTTP status listed | ✓ | [Error codes](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/dynamics-error-codes) |
| A PO number sent on create is kept as sent; status names with a space spelled `In_x0020_Review` | assumed | `NATURAL_KEY_NOT_KEPT` raises an alert when BC keeps another number |
| Error body `{"error": {"code", "message"}}` | ✓ (an example) | [OData batch](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-odata-batch) |
| Operation timeout 8 minutes → 408 and the session is canceled; a request waits in the queue at most 8 minutes → 503 | ✓ | [Operational limits](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/operational-limits-online) |
| 429 when the API limits are exceeded; "Request execution time is limited to 10 minutes" → 504; a retry with a "cool off period"; no `Retry-After` | ✓ | [API rate limits](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits) |
| Whether a timed-out or aborted request is rolled back | not on the pages | hence a recovery age above 600 s and `ORPHAN_GL_ENTRY` for one that still lands |
| No idempotency header | not found | hence `supports_retry_idempotency_key = False` |
| `Data-Access-Intent: ReadOnly` reads a replica; `ReadWrite` the primary; the Database Access Intent List (page 9880) outranks the header | ✓ | [Tips for connecting apps](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-tips) |
| Paging with `Prefer: odata.maxpagesize` (at most 20,000 online) | ✓ | [Server-driven paging](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/server-driven-paging-in-odata-web-services) |
| The next page in `@odata.nextLink` | assumed | standard OData JSON; not on the paging page. The connector asks for the next page on its own path and refuses a link to anywhere else |
| `$filter` with `eq` on a string field, the value in single quotes | ✓ | [Filtering in connected apps](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-filtering) |
| A single quote inside the value written twice | assumed | the OData convention; not on that page. A number with a quote in it is still sent only inside the quoted literal |
| Level-0 column captions (Purchase Lines, Posted Purchase Receipt Lines, Posted Purchase Invoice Lines, Item Ledger Entries) | assumed | see `adapters/level0/business_central.py`; any caption can be overridden |

## Xero (Accounting API)

Source for every ✓ without a link: Xero's official OpenAPI specification, [XeroAPI/Xero-OpenAPI](https://github.com/XeroAPI/Xero-OpenAPI), file `xero_accounting.yaml` at commit cad3832 (25,640 lines, read with `gh api`); the numbers are its lines. developer.xero.com renders with JavaScript and could not be read.

| Fact | Mark | Lines |
|---|---|---|
| `xero-tenant-id` header, required on every path | ✓ | 19812-19820 |
| `Idempotency-Key` header: "safely retry requests without the risk of duplicate processing. 128 character max."; on createInvoices, createPurchaseOrders and updatePurchaseOrder | ✓ | 19847-19854; 7819, 13302, 13835 |
| How long a key is kept, and what a reused key with another body answers | not relied on | the connector looks the document up instead |
| `summarizeErrors=true`: a refusal is a 400 `Error`; with false, a 200 whose document carries `ValidationErrors` | ✓ | 19821-19830, 20243-20248, 25509-25567 |
| The specification's own example answers a 200 PO with an id and `ValidationErrors` | ✓ | 13316, 13386-13390; hence any 2xx without one clean id is an unknown outcome |
| Invoice status DRAFT, SUBMITTED, DELETED, AUTHORISED, PAID, VOIDED; PO status DRAFT, SUBMITTED, AUTHORISED, BILLED, DELETED | ✓ | 22442-22451, 24227-24235 |
| `InvoiceNumber` is unique only for ACCREC; `Reference` is ACCREC only; no PO field on an invoice | ✓ | 22420-22426 |
| `PurchaseOrderNumber` is writable and unique ("Order number must be unique") | ✓ | 24214-24216, 13390 |
| `where` as `Field=="value"`; `InvoiceNumbers` and `ContactIDs` comma-separated; `Statuses`; `createdByMyApp` ("only retrieve Invoices created by your app"); up to 100 per page | ✓ | 7360-7454 |
| A page of fewer than 100 is the last | ✓ for POs; assumed for invoices | 13033-13038 |
| `GET /PurchaseOrders/{number}` shares its path template with `{id}` | ✓ | 13934-13961, 13674; hence a PO number shaped like an id, or made of dots, is refused |
| Net `SubTotal`, tax `TotalTax`, `Total` = both plus an opt-in `RoundingAmount` | ✓ | 22475-22508 |
| `LineAmountTypes` Exclusive (the default), Inclusive, NoTax; `LineAmount` = quantity × unit amount; ACCPAY takes no discounts; `TaxAmount` can be overridden | ✓ | 20727-20796 |
| `unitdp=4` on invoices; none on `/PurchaseOrders` | ✓ | 19831-19837, 13300-13302 |
| No ETag or `If-Match` anywhere | ✓ | the whole file; hence `NO_VERSION_CHECK_ON_DELETE` |
| A PO is deleted by updating it to Status DELETED | assumed | inferred from deleteBankTransfer (2973-3031); `PO_DELETE_BY_STATUS_INFERRED` |
| No goods-receipt endpoint (`/Receipts` are expense-claim receipts) | ✓ | hence Level 0 reads bills only |
| 429 with `Retry-After` in seconds and `X-Rate-Limit-Problem` | ✓ in the official SDKs | Xero-NetStandard `Client/Configuration.cs` 57-63; Xero-Java `XeroApiExceptionHandler.java` 197-220 |
| 404 for an unknown id or number, 403 for a wrong tenant; AccountCode and TaxType filled from the item; how `LineAmount` is rounded | assumed | played the same way by `tests/fakes/xero.py` |
| Level-0 column names (the bill import template as copied in public repositories) | assumed | central.xero.com would not render |

## QuickBooks Online (Accounting API v3)

Read in a browser on developer.intuit.com (its pages render with JavaScript), and in Intuit's official SDKs on GitHub.

| Fact | Mark | Source |
|---|---|---|
| `requestid` on writes "guarantees idempotence": a repeated request ID gets the original response instead of a second operation; unique per company; at most 50 characters (36 in batch) | ✓ | [Basic ID and field definitions](https://developer.intuit.com/app/developer/qbo/docs/learn/learn-basic-field-definitions) |
| `DocNumber`: up to 21 characters, "not a system-level idempotency key"; the documented safe retry is to query by DocNumber before re-sending a create; a 4xx validation error means nothing was created | ✓ | same page |
| HTTP 200 "may contain a `<Fault>` element"; 500 "resubmit once"; codes 600 Duplicate Request ID, 610 Object Not Found, 630 Duplicate Object, 800 Cannot delete object, 5010 Stale Object, 6070 Amount ≠ Qty × UnitPrice, 6140 Duplicate Doc Num; 429 rate limit exceeded | ✓ | [Error codes](https://developer.intuit.com/app/developer/qbo/docs/develop/troubleshooting/error-codes) |
| 500 requests per minute per company, 10 per second per company and app; on 429 "wait 60 seconds"; "requests that take longer than 120 seconds to execute will time out"; at most 1000 entities per query | ✓ | [API call limits and throttles](https://developer.intuit.com/app/developer/qbo/docs/learn/limits-and-throttles) |
| Bill: no status or draft field; `LinkedTxn.TxnType` can be PurchaseOrder; `TotalAmt` read-only and includes taxes; `GlobalTaxCalculation` TaxExcluded, TaxInclusive, NotApplicable (not for US companies); `TxnTaxDetail` computed or supplied; delete with `Id` + `SyncToken` | ✓ | [Bill](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/bill) |
| `SyncToken`: "another application's request to modify the entity with the same SyncToken will fail" | ✓ | [IntuitBaseTypes.xsd, Java SDK](https://github.com/intuit/QuickBooks-V3-Java-SDK), lines 30-38 |
| Paths `/v3/company/<realmId>/<entity>` with the entity lower-cased and `minorversion`; delete with `?operation=delete`, answered with status Deleted | ✓ | the Bill page; .NET SDK `DataService.cs` 278, 311 |
| `DocNumber` at most 21 characters (`Transaction.DocNumber`) | ✓ | Java SDK `Finance.xsd` 4804-4831 |
| `GlobalTaxCalculation` enum; `TotalAmt` includes taxes; `TxnTaxDetail.TotalTax` | ✓ | `Finance.xsd` 3484-3497, 9441-9455, 5140-5148 |
| `Fault` holds `type` and `Error[{code, Message, Detail}]`; paging with `startPosition` / `maxResults` | ✓ | Java SDK `IntuitRestServiceDef.xsd` 137-185, 268-306; .NET SDK `DataService.cs` 1026-1032 |
| A PurchaseOrder is non-posting; `POStatus` Open, Closed | ✓ | `Finance.xsd` 11480, 3150-3162 |
| The API has no ItemReceipt entity | ✓ | `IntuitRestServiceDef.xsd` 10-85; hence no receipts at Level 0 |
| A Bill's only approval field, `TxnApprovalInfo`, is read-only | ✓ | `Finance.xsd` 4049-4086; hence `NO_BILL_STAGING` |
| Whether 6140 depends on a company preference; whether a voided bill still holds its DocNumber | not found | the connector refuses any document holding the number, voided or not |
| A stale SyncToken refuses a delete as it does an update | assumed | inferred from the SyncToken definition |
| How the query language escapes a quote; the order of query pages | not relied on | a DocNumber that would need escaping is refused; a page that repeats a bill stops the read |
| 6070 compares Amount with quantity × unit price rounded half-up; a PO line is shaped like a Bill line; `CurrencyRef` always present; a voided bill reads status Voided; what approval-workflow states do to the books | assumed | played the same way by `tests/fakes/quickbooks.py` |
| Report column labels (Open Purchase Order Detail, Purchases by Product/Service Detail, Inventory Valuation Detail); no PO column on bill lines; Create Date as the bill key | assumed | see `adapters/level0/quickbooks.py` |

## Agreed purchase prices (Level 0: `P2P_7` and `P2P_8`)

Where each ERP keeps the price agreed with a vendor for an item, and over which dates. Read on 2026-11-22: the vendors' documentation pages with `hyperresearch fetch`, the Xero and Intuit specifications with `gh api` at the commits named. Where an ERP keeps none, the client fills the generic template (`AGREED_PRICES_TEMPLATE`, `adapters/level0/contract.py`) from its contracts, writing each vendor and item exactly as the PO export writes them.

| ERP | Fact | Mark | Source |
|---|---|---|---|
| NetSuite | A purchase contract (the Purchase Contracts feature) names one vendor; it has a start date and an end date; "Effectivity Based On" decides whether an order counts by its order date or by its expected receipt date; its currency "can't be changed later" | ✓ | [Creating Purchase Contracts](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4077190978.html) |
| NetSuite | Each item has a base rate, "the initial rate before any tiered pricing", and optional tiers under Additional Pricing | ✓ | same page; the tiers are not read, so an order line is held to the base rate |
| NetSuite | "The item element on this record is not accessible through REST web services" (record ID `purchaseContract`) | ✓ | [Purchase Contract](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_3132429178.html); hence the route is a saved search |
| NetSuite | The saved-search columns of a contract line: Document Number, Name: Internal ID, Item: Internal ID, Item Rate (the base rate), Currency, Start Date, End Date | assumed | not in the pages read; see `adapters/level0/netsuite.py` |
| Business Central | A price list line (table 7001) has Price List Code, Source No. or Assign-to No. (the vendor), Asset No. or Product No. (the item; blank means "all products"), Currency Code (one for the list or one per line), Starting Date, Ending Date ("the last date that the price is valid"), Minimum Quantity, Unit of Measure Code, Price Type (sale or purchase), Status (Draft, Inactive or Active; only Active is "used for price calculations") and Direct Unit Cost | ✓ | [Table "Price List Line"](https://learn.microsoft.com/en-us/dynamics365/business-central/application/base-application/table/microsoft.pricing.pricelist.price-list-line) |
| Business Central | The earlier pricing experience keeps Purchase Price (table 7012): Item No., Vendor No., Currency Code, Starting Date, Direct Unit Cost, Minimum Quantity, Ending Date, Unit of Measure Code, Variant Code | ✓ | [Table "Purchase Price"](https://learn.microsoft.com/en-us/dynamics365/business-central/application/base-application/table/microsoft.purchases.pricing.purchase-price) |
| Business Central | Which experience a company runs depends on when it started and on a feature switch. A special price applies by vendor, item, minimum quantity, unit of measure and dates, and Business Central calculates "the best price" | ✓ | [Record special purchase prices and discounts](https://learn.microsoft.com/en-us/dynamics365/business-central/purchasing-how-record-purchase-price-discount-payment-agreements); hence overlapping lines are normal there, and `P2P_7` marks them ambiguous |
| Business Central | The captions of an exported price list line (Price List Code, Assign-to No., Product No., Direct Unit Cost, Currency Code, Starting Date, Ending Date) | assumed | see `adapters/level0/business_central.py`; a blank Ending Date is open, a blank Currency Code is `home_currency` once declared |
| Xero | An item's `PurchaseDetails` hold one `UnitPrice`, an account code and a tax type: no supplier, no validity, no currency | ✓ | `xero_accounting.yaml` @ cad3832, l.22661-22756; hence no agreed-price export, and with no PO export `P2P_7` and `P2P_8` are `NOT_EVALUABLE` |
| QuickBooks Online | An item has one `PurchaseCost`, "as expressed in the home currency", and a `PrefVendorRef`, "the preferred vendor of this item": no validity | ✓ | [intuit/QuickBooks-V3-Java-SDK](https://github.com/intuit/QuickBooks-V3-Java-SDK) `Finance.xsd` @ c4d5dfa, l.10692-10700 and 10746-10754; hence the generic template |
| QuickBooks Online | `PriceLevel` is marked "Product: QBW" (QuickBooks Desktop) and prices "specific customers" | ✓ | `Finance.xsd` l.12131-12137 |
