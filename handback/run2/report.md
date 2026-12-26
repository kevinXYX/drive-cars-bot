# Run 2026-12-22-run2

- Run date: 2026-12-22
- Backend: claude-code
- Started: 2026-12-26T17:09:32+10:00
- Finished: 2026-12-26T17:09:53+10:00
- Exit code: 0 (ok)
- Rules hash: 270320532ef3490a67d8344e6ee8f5c27c83c902af16a43e1d41df3aee0585a3

## Counts

- events_processed: 2
- events_ignored: 0
- events_duplicate: 0
- events_conflict: 0
- dnc_added: 2
- changes_applied: 2
- changes_duplicate: 0
- replies_handled: 3
- replies_duplicate: 0
- deals_searched: 4
- deals_held: 1
- deals_failed: 0
- queued: 7
- queued_internal_note: 4
- queued_seller_enquiry: 1
- queued_handoff: 2
- queued_criteria_request: 0
- withdrawn: 0
- handoffs: 2
- blocked: 0
- fallbacks: 0
- warnings: 0
- bot_calls: 6

## Shortlists

- DC-601: 1. 456DEF
- DC-602: 1. 789GHI; 2. 888KLM
- DC-605: no cars on the shortlist
- DC-609: no cars on the shortlist

## New queue items

- Q12 handoff for DC-602 (approver Caleb)
- Q13 handoff for DC-601 (approver Jack)
- Q14 internal_note for DC-601 (approver Jack)
- Q15 internal_note for DC-602 (approver Caleb)
- Q16 seller_enquiry for DC-602 (approver Caleb)
- Q17 internal_note for DC-605 (approver admin)
- Q18 internal_note for DC-609 (approver Jack)

## Hand-offs

- Q12 for DC-602 to Caleb, listing A-103
- Q13 for DC-601 to Jack, listing B-201

## Withdrawals

- \[DROPPED\] DC-601 car 123ABC\: off the shortlist\: no longer fits \(SKIP\: sold \(A-101\) \[rule\: sold\]; 123ABC is on do-not-contact \[rule\: dnc\]; car 123ABC already has an enquiry \(DC-601\) \[rule\: contacts\]; B-201's seller is on do-not-contact \[rule\: dnc\]\)
- \[DROPPED\] DC-605 A-105\: off the shortlist\: no longer fits \(SKIP\: sold \[rule\: sold\]; car 654MNO already has an enquiry \(DC-605\) \[rule\: contacts\]\)

## Warnings

None.

## Alerts

None.

## Bot calls

| bot | calls | input tokens | output tokens | cache write | cache read | cost (USD) |
|---|---|---|---|---|---|---|
| triage | 3 | 6 | 308 | 4790 | 1856 | 0.0011 |
| matcher | 1 | 2 | 229 | 1708 | 1354 | 0.0188 |
| writer | 2 | 4 | 777 | 3374 | 15234 | 0.0462 |

Total: $0.0662
