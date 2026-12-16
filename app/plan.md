# Contract Check Shop — Refund Procedure

Numbered steps in the order the software must evaluate them. Facts are read only from the services listed.

---

## Step 1 — Load the ticket and its text

**Facts read:** `helpdesk_get_ticket(ticket_id)` → `ticket.order_id`, `ticket.customer_id`, `ticket.customer_email`, `ticket.created_at`, `ticket.status`, `ticket.merged_into`, top-level `text`.

**Condition / branch:**
- If the call fails with `not_found` → nothing to do. Post nothing. No message. Stop. (No later step runs.)
- If `merged_into` is not `null` → this ticket is a duplicate that was already merged. Do not reply here. Stop.
- If `ticket.status` is `"solved"` or `"closed"` → terminal; do not reopen. Stop.

**Amounts:** none.

**Calls:** `helpdesk_get_ticket`.

**Recipient:** none yet.

**Final status:** unchanged.

**Rule ids:** R1 (data gathering), supporting.

---

## Step 2 — Find every ticket for this order and this customer

**Facts read:** `helpdesk_search(query)` where `query` is first the `order_id`, then the `customer_id`.

**Condition:**
- For each id returned, load via `helpdesk_get_ticket`.
- Build the set `T = { tickets whose order_id == this ticket's order_id }`.
- A ticket in `T` is a **duplicate** of the current one if its `created_at` is strictly later than the current ticket's `created_at`.
- A ticket in `T` is the **primary** if it is the earliest `created_at`; ties broken by smallest `ticket_id` lexicographically.

**Amounts:** none.

**Calls:** `helpdesk_search` (once per query value), `helpdesk_get_ticket` (once per returned id).

**Recipient:** none.

**Final status:** unchanged.

**Rule ids:** R1 (identifies the duplicated request so only one refund is issued).

---

## Step 3 — Deduplicate: if this ticket is not the primary, merge it

**Facts read:** result of Step 2 (`primary` id, this `ticket_id`).

**Condition:**
- If `ticket_id` != `primary` → this is a duplicate.
  - Call `helpdesk_merge(ticket_id, into_ticket_id = primary)`. This closes the duplicate and it takes no more replies.
  - Stop. Do not reply, do not refund from the duplicate.
- If `ticket_id` == `primary` → continue to Step 4.

**Amounts:** none.

**Calls:** `helpdesk_merge` (only in the duplicate branch).

**Recipient:** none (merge is silent to the customer).

**Final status:** duplicate → closed (implicit via merge); primary → unchanged.

**Rule ids:** R1 (one refund per request).

---

## Step 4 — Parse the requested refund amount from the ticket text

**Facts read:** top-level `text` from Step 1.

**Condition:**
- Extract the numeric amount the customer asked for. Only whole US cents are valid; reject decimals that are not whole cents, negative values, and any value that is not an integer.
- If no amount can be parsed, or the parsed value is not a valid whole-cent integer → go to **Step 9 (missing information)**.

**Amounts:** let `requested_cents` = the parsed integer.

**Calls:** none.

**Recipient:** none.

**Final status:** unchanged.

**Rule ids:** R1 (input to the cap).

---

## Step 5 — Read the order's payment facts

**Facts read:** `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`.

**Condition:**
- If the call fails `not_found` → go to **Step 9 (missing information)**.
- All amounts are whole US cents by contract; no conversion needed.

**Amounts (definitions used below):**
- `paid` = amount the customer originally paid.
- `refunded` = amount already returned to the original payment method.
- `credited` = amount already given as store credit.
- `remaining` = the line's remaining balance reported by the service.

**Calls:** `payments_get`.

**Recipient:** none.

**Final status:** unchanged.

**Rule ids:** R1.

---

## Step 6 — Apply the exception: cap the refund at what was paid (R1)

**Facts read:** `requested_cents` (Step 4), `paid` and `remaining` (Step 5).

**Condition and exact boundaries:**
- R1 says the refund must not exceed the amount originally paid. The service also enforces a per-line limit: `payments_refund` is refused with `exceeds_remaining` above the line's remaining.
- Therefore the amount actually payable is:
  - `cap = remaining` (the line's remaining, which already reflects prior refunds and credits).
  - `payable = min(requested_cents, cap)`.
- Boundaries:
  - If `requested_cents` > `remaining` → `payable = remaining`; the excess `requested_cents − remaining` is **not** refundable.
  - If `requested_cents` == `remaining` → `payable = remaining`.
  - If `requested_cents` < `remaining` → `payable = requested_cents`.
  - If `remaining` == 0 → `payable = 0`; nothing to refund.
- This step is an exception that beats any general "refund what was asked" behavior.

**Amounts:** `payable = min(requested_cents, remaining)`.

**Calls:** none.

**Recipient:** none.

**Final status:** unchanged.

**Rule ids:** R1.

---

## Step 7 — General rule: nothing left to refund

**Facts read:** `payable` (Step 6).

**Condition:**
- If `payable == 0` → there is nothing left to return. Reply to the customer that no further refund is available, and set the ticket to `solved` (nothing left to do). Stop.
- If `payable > 0` → continue to Step 8.

**Amounts:** `payable = 0`.

**Calls:** `helpdesk_reply(ticket_id, text)` (sent to the customer); `helpdesk_set_status(ticket_id, "solved")`.

**Recipient:** customer (`ticket.customer_email` via the reply).

**Final status:** `solved`.

**Rule ids:** R1, R1 (declined request is `solved`).

---

## Step 8 — Issue the refund

**Facts read:** `payable` (Step 6), `order_id` (Step 1).

**Condition:**
- Call `payments_refund(order_id, amount = payable, reason)`.
- The runtime supplies the idempotency key from the action's key; do not invent one.
- If the call is refused with `exceeds_remaining` → recompute `payable` by re-reading `payments_get` (the line moved) and retry once with the new `payable`; if it is refused again → go to Step 9.
- If the call is refused with `not_found` → go to Step 9.

**Amounts:** `payable` = as computed in Step 6, in whole cents.

**Calls:** `payments_refund`.

**Recipient:** original payment method (per the service's definition).

**Final status:** continue to Step 10 after success.

**Rule ids:** R1.

---

## Step 9 — Missing information: ask the customer

**Facts read:** which of the earlier reads failed or returned unusable data.

**Condition:** reached when the amount cannot be parsed (Step 4), the order cannot be read (Step 5), or the refund is refused (Step 8).

**Calls:**
- `helpdesk_reply(ticket_id, text)` asking for the specific missing or corrected item (the refund amount, or confirmation of the order).
- `helpdesk_set_status(ticket_id, "waiting_on_customer")`.

**Recipient:** customer.

**Final status:** `waiting_on_customer`.

**Rule ids:** R1 (request cannot be completed without more information).

---

## Step 10 — Tell the customer the refund was issued

**Facts read:** `payable` (Step 6), result of `payments_refund` (Step 8).

**Condition:** always runs after a successful refund.

**Calls:**
- `helpdesk_reply(ticket_id, text)` stating the amount refunded, in whole cents.
- `helpdesk_set_status(ticket_id, "solved")`.

**Recipient:** customer.

**Final status:** `solved`.

**Rule ids:** R1.

---

## Note on adjacent rules (documented, not triggered here)

- `payments_issue_credit` exists and is explicitly **never cash** and **needs review**. It is not used by this procedure because the client asked only for a refund of what the ticket asks, and credit requires review. If a future rule routes non-refundable cases to credit, it would go through `teamchat_request_approval(channel, subject = ticket_id, amount, reason)` and the decision would arrive later. Not invoked above.
- `teamchat_post`, `teamchat_get_approval`, and `teamchat_request_approval` are unused by the rules given (R1 only).
- `helpdesk_set_status` accepts `with_person` for a handoff to the team; not used above because R1 needs no human decision.

---

# Worked examples

## Example A — Request under the cap (no fee)

**Inputs**
- `helpdesk_get_ticket("T-900")` → `order_id = H-900`, `customer_id = c-900`, `created_at = 2026-12-14T14:00:00+00:00`, `status = open`, `merged_into = null`, `text = "Please refund 2500"`.
- Step 2: `helpdesk_search("H-900")` → only `T-900`; `T-900` is primary.
- Step 3: primary → no merge.
- Step 4: `requested_cents = 2500`.
- Step 5: `payments_get("H-900")` → `paid = 5000`, `refunded = 1000`, `credited = 0`, `remaining = 4000`.
- Step 6: `cap = remaining = 4000`; `payable = min(2500, 4000) = 2500`.
- Step 7: `payable > 0` → continue.
- Step 8: `payments_refund("H-900", 2500, reason)` succeeds.
- Step 10: reply "Refunded 2500 cents", set status `solved`.

**Final status:** `solved`. **Amount moved:** 2500 cents to the original payment method.

---

## Example B — Request above the cap (clamped by R1)

**Inputs**
- `helpdesk_get_ticket("T-901")` → `order_id = H-901`, `created_at = 2026-12-14T15:00:00+00:00`, `status = open`, `merged_into = null`, `text = "Refund 9000"`.
- Step 2: only `T-901`; primary.
- Step 3: no merge.
- Step 4: `requested_cents = 9000`.
- Step 5: `payments_get("H-901")` → `paid = 6000`, `refunded = 0`, `credited = 0`, `remaining = 6000`.
- Step 6: `cap = 6000`; `payable = min(9000, 6000) = 6000`. The excess `9000 − 6000 = 3000` is not refundable (R1).
- Step 7: `payable > 0`.
- Step 8: `payments_refund("H-901", 6000, reason)` succeeds.
- Step 10: reply "Refunded 6000 cents (the maximum remaining on this order)", set status `solved`.

**Final status:** `solved`. **Amount moved:** 6000 cents.

---

## Example C — Fee case (request exceeds a line that already moved)

**Inputs**
- `helpdesk_get_ticket("T-902")` → `order_id = H-902`, `created_at = 2026-12-14T16:00:00+00:00`, `status = open`, `merged_into = null`, `text = "I want my 3000 back plus the fee"`.
- Step 2: `helpdesk_search("H-902")` → `T-902`, `T-903`. `T-903` has `created_at = 2026-12-14T16:05:00+00:00` (later) → duplicate.
- Step 3: `T-902` is primary → no merge for `T-902`. (When `T-903` is processed, it would be merged into `T-902`.)
- Step 4: only "3000" parses as a whole-cent amount; `requested_cents = 3000`. The word "fee" carries no parsable whole-cent integer, so it adds nothing.
- Step 5: `payments_get("H-902")` → `paid = 3000`, `refunded = 500`, `credited = 0`, `remaining = 2500`.
  - Note: the line's `remaining` already accounts for the earlier 500-cent movement; any "fee" is part of the line's amounts, not an extra integer in the text.
- Step 6: `cap = remaining = 2500`; `payable = min(3000, 2500) = 2500`. The excess `3000 − 2500 = 500` is not refundable (R1).
- Step 7: `payable > 0`.
- Step 8: `payments_refund("H-902", 2500, reason)` succeeds.
- Step 10: reply "Refunded 2500 cents", set status `solved`.

**Final status:** `solved`. **Amount moved:** 2500 cents. No fee is charged by this procedure; the "fee" mentioned in the text is not a parsable whole-cent integer and cannot raise the refunded amount above the line's remaining.
