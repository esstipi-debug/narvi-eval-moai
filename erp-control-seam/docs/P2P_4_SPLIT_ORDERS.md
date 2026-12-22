# P2P_4: what counts as a split order

Decided 2026-11-20 by the owner, after a dry run of the Level-0 chain on a real public purchase log
(BPI Challenge 2019, 76,349 purchase orders, Level-0 dry-run archive).

## Why it changed

The first rule marked any two orders to one vendor, each below the approval threshold, that added up
to the threshold inside a rolling 30 days. On the real log, with the threshold set at the 90th
percentile of order value, it marked 35.7% of the vendors that have two or more orders and 63.6% of
all orders. That is recurring buying. A finding that covers two orders out of three is not a finding.

## The rule

A split is one purchase just over the approval threshold, cut into orders that each stay under it:

- orders to one vendor in one currency, each below the threshold;
- taken in runs: an order joins the run of the one before it when it is dated within
  `split_window_days` of it, and starts a new run otherwise;
- the run holds two or more orders;
- together they reach the threshold and stay under `split_ceiling` times it.

Above the ceiling it is volume: a vendor billed every day adds up to any threshold.

A run does not depend on where the counting starts. A first version grouped orders from the first
one of each group, and the code review showed how an unrelated small order could then hide a split by
being first (100 on the 1st, 3,000 on the 3rd and 3,000 on the 8th, with a six-day window).

| Parameter | Default | Meaning |
|---|---|---|
| `split_threshold_minor` | none: without it the assertion is `NOT_EVALUABLE` | Approval threshold per currency, in minor units |
| `split_window_days` | `0` | Days allowed between one order and the next in the same run; `0` is the same day |
| `split_ceiling` | `1.5` | A run at or above this many times the threshold is not a split. A Decimal above 1, at most 1000, no finer than a millionth |

The window and the ceiling are the caller's to declare, like the threshold. Each marked row repeats
the values that were used.

## What it does not see

- A purchase split with more days between two of its orders than the declared window.
- A purchase of `split_ceiling` thresholds or more, however it is cut. Three orders of 3,000 against
  a threshold of 5,000 add up to 9,000, over the ceiling of 7,500, and are not marked. So is a real
  split that shares its run with an ordinary order.
- Orders split across vendors.
- Whether the orders are for the same item. The canonical schema carries `sku`, and a rule on the
  same item would separate better, but the log used to measure had no item code, so it was not built.

## Approaches considered

| Approach | Marked on the real log (vendors with 2+ orders / orders) | Outcome |
|---|---|---|
| Any two orders in 30 days (the old rule) | 35.6% / 63.5% | Replaced |
| Just under the threshold: each order at 80% of it or more, within 7 days | 5.9% / 1.2% | Not chosen: it is a different test, and it misses a purchase of 1.2 thresholds cut in two halves |
| One purchase cut up: same day, together under 1.5 thresholds | 11.7% / 6.3% | **Chosen** |
| Same buyer | not measured | Ruled out: the owner's rule is never to measure by person |
| A contrast against each vendor's own chance pattern | not built | A statistical detector; it belongs in another product, with a pre-registration |

The threshold in that measurement is invented: the log carries no approval threshold, so nobody split
orders to dodge it. What a rule marks there is, in essence, the noise of ordinary buying. The numbers
compare rules; they do not say how often a rule is right.

After the change, the same run marks 11.7% of those vendors (162 of 1,380) and 6.3% of the orders
(4,334 of 68,983). With a window of 3 days it marks 18.3% of the vendors and 5.3% of the orders; with
7 days, 20.0% and 4.9%. A wider window reaches more vendors and fewer orders, because long runs go
over the ceiling.

## How much an assertion marked

`VIOLATIONS` alone does not tell one unreadable row from a thousand findings: on the real log all
five evaluable assertions answered `VIOLATIONS`. Each result now carries `evaluated`: the accepted
in-scope rows of its first export (of bills, the live ones), or purchase orders for P2P_4.
`flag_summary(results)` reports, per assertion, the references marked per reason and the unreadable
rows apart. An unreadable row is still a violation; that has not changed.

On the real log, the duplicate-invoice assertion read 228,643 live bill lines, marked none and had
121 unreadable rows: its `VIOLATIONS` came only from rows nobody could read. The split-order
assertion read 68,983 orders, marked 4,334 and had 20,038 unreadable rows.

`evaluated` is what an assertion read, not what it could check. A bill line with no PO is read by
the price assertion and has no price to be held to.
