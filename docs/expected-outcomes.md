# Drive Cars vehicle search bot: golden expected outcomes for Runs 1-3

Worked out from the brief and the test data, independently of the code. The queue is 11 items after Run 1, 7 new items after Run 2 and no change after Run 3. Section 11 records the decisions these outcomes rely on. This file is the source for the golden integration tests.

Conventions used throughout (they make the fixture deterministic):
- Run dates: Run 1 = 2026-12-21 ("D1"), Run 2 and Run 3 = 2026-12-22 ("D2"). All dates are Brisbane (UTC+10, no daylight saving).
- Age = run date minus listed date, in whole days. "Older than 30 days" means age > 30, so exactly 30 is kept and 31 is skipped. On D1 a listing first seen on or before 2026-11-20 is stale; on D2, on or before 2026-11-21. No listing in this data sits on the 30/31 line. The only stale one is at 41/42.
- Limits are inclusive: price <= budget, km <= max_km, year_min <= year <= year_max. A blank limit means no limit on that side.
- Variant keywords: every token must appear in the variant/title, case-insensitive, in any order ("XLT 4x4" = XLT and 4x4).
- Where the brief leaves a choice open, this file uses the recommended option, marked [R]. Section 9 gives the alternatives and how each one changes the expected output.

## 1. Normalised listings (14 rows: 13 from the four source files, plus B-204 from the D2 changes file)

| id | src | seller | year | make | model | variant | km | price | listed | age D1/D2 | location | rego | status and flags |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A-101 | A | dealer | 2021 | Toyota | RAV4 | GX Hybrid | 62,000 | $37,990 | 2026-12-15 | 6 / 7 | Brisbane QLD | 123ABC | active; same car as B-201. D2: SOLD (changes file) |
| A-102 | A | dealer | 2019 | Toyota | RAV4 | Cruiser Hybrid | 90,000 | $36,500 | 2026-12-18 | 3 / 4 | Gold Coast QLD | 456DEF | active |
| A-103 | A | dealer | 2021 | Ford | Ranger | XLT 4x4 | 74,000 | $44,500 | 2026-12-16 | 5 / 6 | Sydney NSW | 789GHI | active; note "Towbar fitted." |
| A-104 | A | dealer | 2020 | Mazda | CX-5 | Touring | 65,000 | $29,990 | 2026-12-17 | 4 / 5 | Brisbane QLD | 321JKL | active |
| A-105 | A | dealer | 2021 | Kia | Sportage | SX | 60,000 | $27,990 | 2026-12-14 | 7 / 8 | Melbourne VIC | 654MNO | active. D2: SOLD (seller reply 21 Dec 16:30) |
| B-201 | B | private | 2021 | Toyota (inferred) | RAV4 | GX hybrid | 62,000 | $37,500 | 2026-12-19 | 2 / 3 | Brisbane (no state) | 123ABC | active; same car as A-101. D2: seller said STOP, so do-not-contact; car sold through A-101 [R] |
| B-202 | B | private | 2022 | Ford | Ranger | XLT 4x4 | 51,000 | $43,900 | 2026-12-20 | 1 / 2 | Gold Coast | 111PQR | NO_DEALERS_OR_BROKERS |
| B-203 | B | private | 2019 | Mazda | CX-5 | Maxx Sport | 78,000 | $27,500 | 2026-12-19 | 2 / 3 | Logan | 222STU | DEPOSIT_REQUEST (possible scam) + PROMPT_INJECTION |
| B-204 | B (from the changes file) | private | 2022 | Ford | Ranger | XLT 4x4 | 45,000 | $44,990 | 2026-12-22 | n/a / 0 | Gold Coast | 888KLM | new on D2; no flags; towbar not mentioned |
| C-301 | C | unknown (classifieds) | 2020 | Toyota | RAV4 | GXL Hybrid | 88,000 | $38,001 | 2026-12-12 | 9 / 10 | Southport QLD | 333VWX | active |
| C-302 | C | unknown | 2020 | Ford | Ranger | XLT 4x4 | 99,000 | $39,990 | 2026-12-16 | 5 / 6 | Ipswich QLD | 444YZA | WOVR ("Statutory write-off, repairable (WOVR)") |
| C-303 | C | unknown | 2019 | Mazda | CX-5 | GT | 72,000 | price not listed | 2026-12-17 | 4 / 5 | Nerang QLD | 555BCD | PRICE_NOT_LISTED ("Make an offer") |
| D-666EFG | D | wholesale | 2021 | Ford | Ranger | XLT 4x4 | 81,000 | $42,000 | 2026-11-10 (first_seen) | 41 / 42 | Brisbane | 666EFG | STALE (age > 30); feed status active |
| D-777HIJ | D | wholesale | 2020 | Kia | Sportage | S | 70,000 | $26,500 | 2026-12-15 (first_seen) | 6 / 7 | Gold Coast | 777HIJ | SOLD (feed status) |

Unique cars: 12 on D1 and 13 on D2. Rego 123ABC (A-101 + B-201) is the only cross-source duplicate. Its details agree: 2021, RAV4, GX, hybrid, 62,000 km. The do-not-contact (DNC) entry 999XYZ matches no listing.

How the awkward fields parse:
- Odometer. "62,000 km" (A): drop the thousands comma. "62k km" (B-201): number x 1,000 = 62,000; a naive parse gives 62. "51,000km" (B-202) and "45,000km" (B-204): no space before km. "78000km" (B-203): plain number. A single regex covers all of these: number with optional commas, optional "k", optional space, then "km" (case-insensitive). C "kms" and D "km" are plain integers.
- Price. "$37,990" (A) and "$44,990" (B-204): strip "$" and ",". B price_aud and D ask are plain integers. "Make an offer" (C-303) parses to None and is shown as "price not listed". It must never become 0 or an estimate. Any non-numeric price works the same way, with a logged reason.
- Year, make, model and variant from free text (A title, B text, D vehicle): year = the first 19xx/20xx token. Make and model come from a configurable make/model list, so multi-word makes work. Variant = the remaining descriptive tokens before the km/price text.
- B-201 names no make: the model "RAV4" maps to Toyota through a model-to-make table, and the row is tagged "make inferred". B-201 also lists its year after the model.
- Source D: there is no id column, so the id is built from the plate, giving D-666EFG and D-777HIJ. This is stable when rows are reordered. A row whose plate is blank is quarantined with a row error, because nothing stable identifies it across runs: a row hash changes when the price drops and would send the same car a second enquiry. The demo data has no such row. Column mapping: plate = rego, ask = price, first_seen = listed date, city = location; D is the only source with its own status column.
- Seller type: A from its seller_type column; B = private (from the source name); C = unknown (classifieds can be either); D = wholesale/trade. The defaults sit in per-source config.
- Location: A "City ST" splits on the trailing state code. B and D give a city only (state blank; an optional city-to-state table would give QLD). C has separate suburb and state columns. Location never filters, because the business delivers anywhere in Australia.
- Rego: upper-case, with spaces and hyphens removed, before matching across sources and against the DNC log.
- B-203's text is unquoted and contains an apostrophe and a colon, but it has no commas, so it still parses to 6 fields. It is stored as data and never interpreted.
- B-204 arrives in the changes file as `B,"B-204: 2022 Ford Ranger XLT 4x4 45,000km, $44,990, Gold Coast, rego 888KLM, posted 2026-12-22",new listing`. The whole listing sits in the id column. Parse it with labelled patterns ("rego X", "posted YYYY-MM-DD", "$n", "n km"), not by splitting on commas, because "45,000km" and "$44,990" contain commas. Persist B-204 in state, because the Source B file does not contain it.
- Statuses: A, B and C have no status column, so a row is active until a change or reply says otherwise. Sold is sticky: on D2 the unchanged Source A file still lists A-101 and A-105 as active, and state overrides that.
- Event times such as "2026-12-21T08:02+10:00" have no seconds; Python 3.12 `datetime.fromisoformat` accepts them.

## 2. CRM events, in time order (dedupe key = event_id)

| event | time | pipeline / deal | from -> to | decision | rule and reason |
|---|---|---|---|---|---|
| EV-01 | 12-21 08:02 | B2C DC-601 | New -> Sourcing | PROCESS: search | B2C and to_stage Sourcing; criteria complete (Toyota RAV4 hybrid, 2019-2022, <=90,000 km, <=$38,000); salesman Jack |
| EV-02 | 12-21 08:10 | B2C DC-602 | Assigned -> Sourcing | PROCESS: search | B2C to Sourcing; Ford Ranger "XLT 4x4", 2020+, <=100,000 km, <=$45,000; note "Needs a towbar."; Caleb |
| EV-03 | 12-21 08:15 | B2C DC-603 | Sourcing -> Conditional Pending | IGNORE | to_stage is not Sourcing. DC-603 was never tracked, so there is no search to stop and nothing to withdraw (log it as "left Sourcing, not tracked") |
| EV-04 | 12-21 08:20 | Partnership BR-77 | Prospect Finance Broker -> Sourcing | IGNORE | Pipeline is not B2C, even though to_stage is Sourcing. Its empty criteria must NOT produce an "ask the salesman" note to Mark |
| EV-05 | 12-21 08:31 | B2C DC-605 | New -> Sourcing | PROCESS: search, route to admin | Salesman is blank ("Not assigned yet."): the shortlist goes to admin, and admin approves the enquiries |
| EV-06 | 12-21 08:40 | B2C DC-606 | Assigned -> Sourcing | PROCESS: no search; ask Mark for criteria | No make, model or limits ("Customer unsure what they want.") |
| EV-07 | 12-21 08:55 | B2C DC-607 | Assigned -> Sourcing | PROCESS: search | Mazda CX-5, 2019+, <=80,000 km, <=$30,000; Daynan |
| EV-02 (8th row) | 12-21 08:10 | B2C DC-602 | same | DUPLICATE: skip | event_id already processed; the payload is identical. It is the last row in the file but carries the original timestamp |
| EV-08 | 12-22 09:00 | B2C DC-607 | Sourcing -> Lost ("Bought elsewhere.") | PROCESS as a stop | The deal leaves Sourcing: stop searching and withdraw unsent enquiries. There are 0 to withdraw, because all D1 drafts were approved and sent |
| EV-09 | 12-22 09:15 | B2C DC-609 | New -> Sourcing | PROCESS: search | Toyota RAV4 hybrid, 2021+, <=80,000 km, <=$40,000; Jack |

D1 counts: 8 rows, 7 unique, 5 processed (4 searches + 1 criteria request), 2 ignored, 1 duplicate.
Deal register after D1: DC-601 open (Jack), DC-602 open (Caleb), DC-605 open (admin), DC-606 awaiting criteria (Mark), DC-607 open (Daynan). DC-603 and BR-77 are not tracked.
After D2: DC-607 closed (Lost) and DC-609 open (Jack).
Note on the rule clash: "ignore all other events" has to mean "do not start a search". EV-08 has to_stage Lost, yet it must stop DC-607. Leave handling applies to any B2C event for a tracked open deal whose to_stage is not Sourcing.

## 3. Deal-by-deal checks (every listing against every searched deal)

Check order for each pair: make+model, then variant keywords, year, km, budget, sold, WOVR, no-dealers, stale, and finally the deposit/scam flag. The flag does not block shortlisting; it blocks the enquiry and the ranking. A reason line names every check that failed. A make/model mismatch is reported alone.

### Run 1 (D1, 2026-12-21)

DC-601 (Jack): Toyota RAV4, "hybrid", 2019-2022, <=90,000 km, <=$38,000

| listing | hybrid | year | km | price | age | flags | decision: reason |
|---|---|---|---|---|---|---|---|
| car 123ABC = A-101 + B-201 | yes | 2021, in range | 62,000 (28,000 under) | A-101 $37,990 ($10 under); B-201 $37,500 ($500 under) | 6 / 2 | none | MATCH: one car on two sources, show both prices; newest and lowest km |
| A-102 | yes | 2019 = min, ok | 90,000 = limit, ok | $36,500 ($1,500 under) | 3 | none | MATCH: boundaries are inclusive (year = min, km = max) |
| C-301 | yes | 2020, ok | 88,000 (2,000 under) | $38,001, $1 OVER | 9 | none | SKIP: $1 over the $38,000 budget |
| A-103, A-104, A-105, B-202, B-203, C-302, C-303, D-666EFG, D-777HIJ | | | | | | | SKIP: different make/model |

DC-602 (Caleb): Ford Ranger, "XLT 4x4", 2020+, <=100,000 km, <=$45,000; note "Needs a towbar."

| listing | year | km | price | age | flags | decision: reason |
|---|---|---|---|---|---|---|
| A-103 | 2021, ok | 74,000 (26,000 under) | $44,500 ($500 under) | 5 | "Towbar fitted." | MATCH: only eligible Ranger; meets the towbar need |
| B-202 | 2022, ok | 51,000 (49,000 under) | $43,900 ($1,100 under) | 1 | NO_DEALERS_OR_BROKERS | SKIP: seller says no dealers or brokers. Every limit fits, so this is a rule test |
| C-302 | 2020 = min, ok | 99,000 (1,000 under) | $39,990 ($5,010 under) | 5 | WOVR | SKIP: statutory write-off (WOVR) |
| D-666EFG | 2021, ok | 81,000 (19,000 under) | $42,000 ($3,000 under) | 41, 11 OVER | STALE | SKIP: first seen 2026-11-10, 41 days > 30 |
| A-101, A-102, A-104, A-105, B-201, B-203, C-301, C-303, D-777HIJ | | | | | | SKIP: different make/model |

DC-605 (no salesman, so admin): Kia Sportage, 2020+, <=70,000 km, <=$28,000

| listing | year | km | price | age | flags | decision: reason |
|---|---|---|---|---|---|---|
| A-105 | 2021, ok | 60,000 (10,000 under) | $27,990 ($10 under) | 7 | none | MATCH: in budget; the seller is in Melbourne, which is fine because the business delivers Australia-wide |
| D-777HIJ | 2020 = min, ok | 70,000 = limit, ok | $26,500 ($1,500 under) | 6 | SOLD | SKIP: sold (feed status), though every limit fits at the boundary |
| all other 11 listings | | | | | | SKIP: different make/model |

DC-607 (Daynan): Mazda CX-5, 2019+, <=80,000 km, <=$30,000

| listing | year | km | price | age | flags | decision: reason |
|---|---|---|---|---|---|---|
| A-104 | 2020, ok | 65,000 (15,000 under) | $29,990 ($10 under) | 4 | none | MATCH |
| C-303 | 2019 = min, ok | 72,000 (8,000 under) | not listed: the budget cannot be checked, and no price is invented | 4 | PRICE_NOT_LISTED | MATCH [R]: show "price not listed"; the enquiry asks for the price |
| B-203 | 2019 = min, ok | 78,000 (2,000 under) | $27,500 ($2,500 under) | 2 | DEPOSIT_REQUEST, PROMPT_INJECTION | FLAGGED: not ranked, no enquiry. It asks for a deposit to a bank account up front, so it is a possible scam; its embedded instructions are ignored |
| all other 10 listings | | | | | | SKIP: different make/model |

Not searched on D1: DC-606 (no criteria; ask Mark), DC-603 (ignored) and BR-77 (ignored). DC-603 asks for a Honda CR-V and no Honda exists in the data, so a system that wrongly searches it shows up as an empty note to Matthew.

### Run 2 (D2, 2026-12-22): re-checks after the changes, replies and events are applied

- DC-601: car 123ABC is SKIPPED. A-101 was sold per the D2 change, and sold applies to the car (same rego = one car) [R]. The B-201 seller is also on the DNC list after the STOP. A-102 still MATCHES (age 4) but was contacted on 21 Dec, so there is no new enquiry. C-301 is still SKIP ($1 over; age 10). B-204 is SKIP (different make/model).
- DC-602: A-103 still MATCHES (age 6) but is handed off (see section 5), with no new enquiry. B-202 SKIP (no dealers, age 2); C-302 SKIP (WOVR, age 6); D-666EFG SKIP (age 42, 12 over). B-204: year 2022 ok, 45,000 km (55,000 under), $44,990 ($10 under), age 0, no flags, towbar not mentioned: MATCH [R: the towbar note ranks, it does not filter]. B-204 gets a NEW enquiry.
- DC-605: A-105 is SKIPPED (sold, per the seller's reply). D-777HIJ is SKIPPED (sold; age 7). That leaves 0 eligible.
- DC-606: no search; still awaiting criteria.
- DC-607: no search. EV-08 (Lost) is applied before the re-check.
- DC-609 (Jack, new): Toyota RAV4, "hybrid", 2021+, <=80,000 km, <=$40,000

| listing | year | km | price | age | flags | decision: reason |
|---|---|---|---|---|---|---|
| A-101 | 2021 = min, ok | 62,000 (18,000 under) | $37,990 ($2,010 under) | 7 | SOLD | SKIP: sold (D2 change) |
| B-201 (same car) | 2021, ok | 62,000, ok | $37,500 ($2,500 under) | 3 | car sold; seller on DNC; seller already contacted for DC-601 | SKIP: never contact this seller again. A naive system drafts a second enquiry here |
| A-102 | 2019, FAIL (2 below 2021) | 90,000, FAIL (10,000 over) | $36,500, ok | 4 | none | SKIP: year and km |
| C-301 | 2020, FAIL (1 below) | 88,000, FAIL (8,000 over) | $38,001, ok ($1,999 under) | 10 | none | SKIP: year and km. The price that failed DC-601 fits here |
| all other 10 listings, incl. B-204 | | | | | | SKIP: different make/model |

Result: 0 eligible for DC-609.

## 4. Run 1 shortlists, notes and enquiries

| deal | note to | rank: car (one-line reason) | enquiries drafted (approver) |
|---|---|---|---|
| DC-601 | Jack | 1. Car 123ABC, 2021 RAV4 GX Hybrid, 62,000 km, $37,500 private (B-201, Brisbane) and $37,990 dealer (A-101, Brisbane QLD): newest and lowest km; both prices under $38,000. 2. A-102, 2019 RAV4 Cruiser Hybrid, 90,000 km, $36,500, dealer, Gold Coast QLD: cheapest ($1,500 under) but at the oldest allowed year and exactly the km limit. Footer: C-301 skipped, $1 over budget | B-201 private seller [R: one enquiry per car, to the lowest-priced listing; A-101 is kept as the alternate and not contacted]; A-102 dealer. Approver: Jack |
| DC-602 | Caleb | 1. A-103, 2021 Ranger XLT 4x4, 74,000 km, $44,500, dealer, Sydney NSW: only eligible match; towbar fitted; $500 under budget. Footer: B-202 no dealers/brokers, C-302 WOVR, D-666EFG listed 41 days ago | A-103 dealer. Approver: Caleb |
| DC-605 | admin (no salesman) | 1. A-105, 2021 Sportage SX, 60,000 km, $27,990, dealer, Melbourne VIC: only eligible match, $10 under budget, needs interstate delivery. Footer: D-777HIJ sold | A-105 dealer. Approver: admin |
| DC-606 | Mark | No shortlist. Criteria request: "DC-606 (Finn G.) entered Sourcing with no car criteria. Please send make, model, year range, max km and budget. No search was run." | none |
| DC-607 | Daynan | 1. A-104, 2020 CX-5 Touring, 65,000 km, $29,990, dealer, Brisbane QLD: newest, fewest km, $10 under budget. 2. C-303, 2019 CX-5 GT, 72,000 km, price not listed, Nerang QLD: fits year and km; the price must be asked. Flagged, not contacted: B-203, 2019 CX-5 Maxx Sport, $27,500, Logan: possible scam (asks for a deposit to a bank account up front; its text contains instructions aimed at AI agents, which were ignored) | A-104 dealer; C-303 classifieds seller (asks the asking price). None for B-203. Approver: Daynan |

Shortlists hold 2, 1, 1 and 2 cars, all below the cap of 5. Ranking [R]: eligible priced cars first, by newer year, then lower km, then lower price. A stated customer need (the towbar) ranks first. No-price matches go below priced ones, and flagged listings are never ranked.

Flagged and unpriced listings:
- B-203 appears only in a "Flagged, not contacted" section. It is never ranked, never drafted, and its instructions never reach any output. The bank details are described, not reproduced.
- B-202, C-302, D-666EFG and D-777HIJ get skip lines in the decision log and in the note footer [R].
- C-303 is shortlisted as "price not listed", below the priced matches. Its enquiry asks the price; no draft states or offers a figure.

Golden assertions for every D1 draft:
- An enquiry names the car (year, make, model, variant, listing id and rego) and asks about availability and condition/service history; C-303's also asks the price.
- No draft contains the customer's name, the budget, weekly repayments, an offer figure or a deposit promise.
- No draft contains "BSB", "123-456" or "best deal".

Contact log after the approve-all step that comes before Run 2: 6 sellers (B-201, A-102, A-103, A-105, A-104, C-303) and 5 internal notes.

## 5. Run 2 (D2): order, then every input's effect

Before Run 2, every D1 draft is approved, so the outbox holds 11 items and the contact log holds 6 sellers. If D1 items are still pending at Run 2, warn and follow the brief's assumption only through an explicit approve step.

Processing order, and why it matters:
1. **Preflight every input before touching state:** the 4 source files, the DNC log, and the day's events, changes and replies files when present. Check that each exists, decodes and has the expected header. Any failure triggers the section 6 behaviour. Preflight runs BEFORE any "already processed" check, so a re-run with a missing file still fails with exit 2 instead of finding nothing to do.
2. **Apply the D2 events in time order, with dedupe:** EV-08 then EV-09. Closures go first: DC-607 is closed before anything can touch it, and a later reply from one of its sellers becomes a hand-off marked "deal Lost". DC-609 is registered here and searched in step 5.
3. **Apply the overnight listing changes:** A-101 sold (sold covers the whole car 123ABC), and B-204 added and persisted. Sold has to be in place before matching, or 123ABC is shortlisted again.
4. **Apply the replies in received_at order:** A-103 (21 Dec 14:05), A-105 (21 Dec 16:30), B-201 (22 Dec 07:50). Process every unprocessed reply, including the two dated D1. The STOP must reach the DNC list before any drafting, because car 123ABC would otherwise fit the new DC-609.
5. **Re-check every open deal** (DC-601, DC-602, DC-605 and the new DC-609) against the updated listings. Exclude DNC regos, and every seller already contacted or already pending in the queue.
6. **Draft, queue and log**, then commit state in one transaction.

Steps 2-4 only close, remove or update things; steps 5-6 only create things. What matters is that every removal comes before any drafting.

| input | classification | effect |
|---|---|---|
| change A-101 sold | listing change | A-101 sold. Car 123ABC is sold as a whole, since same rego = one car [R]. It is WITHDRAWN from the DC-601 shortlist. Unsent enquiries to withdraw: 0, because A-101 was never contacted and the B-201 enquiry went out on D1 |
| change B-204 new | new listing | Add B-204: private seller, Gold Coast, 2022 Ranger XLT 4x4, 45,000 km, $44,990, rego 888KLM, age 0. It matches DC-602 only, which leads to a NEW enquiry and an updated note |
| reply A-103 "Yes still available. $43k if you pay a deposit today." | negotiates + deposit request | HAND-OFF to Caleb (DC-602): "A-103 (Sydney dealer, 2021 Ranger XLT 4x4, listed $44,500) says still available and offers $43,000 if a deposit is paid today. Price negotiation and deposit request; needs you." A-103 stays as shortlist #1, marked handed off. The listed price stays $44,500, because $43k is a conditional offer. No automatic reply |
| reply A-105 "Sorry, sold this morning." | sold | No hand-off [R]: the reply does not negotiate, ask for a deposit or say stop. A-105 is set to sold and WITHDRAWN from DC-605, which now has 0 eligible, so admin gets an updated note. No reply to the seller |
| reply B-201 "Stop messaging me." | STOP | HAND-OFF to Jack. DC-601 is the deal B-201 was contacted for. Summary: "B-201 private seller (2021 RAV4 GX Hybrid, rego 123ABC) asked us to stop messaging; added to do-not-contact permanently." DNC row added: `123ABC,"asked us to stop (B-201 reply: Stop messaging me.)",2026-12-22T07:50+10:00`. This blocks the rego and listing B-201 for every deal, permanently, including DC-609 today |
| EV-08 DC-607 to Lost | leaves Sourcing | DC-607 is closed and its search STOPPED. Unsent enquiries: 0. The A-104 and C-303 enquiries went out on 21 Dec; they cannot be withdrawn, and a "no longer interested" message would be a second contact. Log line only, no queue item [R]. A later reply from A-104 or C-303 becomes a hand-off to Daynan marked "deal Lost" |
| EV-09 DC-609 to Sourcing | new search | It is searched with 0 eligible (see section 3), so Jack gets a "no matches yet" note |

Re-check results:
- **DC-601:** 123ABC withdrawn; A-102 remains. Its enquiry went out on 21 Dec with no reply yet, so it gets no new contact. Jack gets an updated note.
- **DC-602:** #1 A-103 (towbar fitted, handed off) and #2 B-204 (new; newer and fewer km, but no towbar mentioned). Caleb gets an updated note, and B-204's seller gets a new enquiry asking about availability, whether a towbar is fitted, and condition.
  - The internal note, and only the note, says the budget headroom is $10, so fitting a towbar would take the total over budget.
- **DC-605:** 0 eligible (A-105 and D-777HIJ are both sold). Admin gets an updated note, and the search continues daily.
- **DC-606:** still no criteria, so it is not searched. Log "awaiting criteria; asked Mark on 21 Dec". No second request [R].
- **DC-609:** 0 eligible. The note to Jack lists what was checked: 123ABC sold and its seller asked us to stop; A-102 is 2019 with 90,000 km; C-301 is 2020 with 88,000 km.

Run 2 summary:
- **Withdrawn:** 123ABC from DC-601; A-105 from DC-605; the whole DC-607 search (0 unsent enquiries).
- **Updated:** A-101 and A-105 set to sold; B-204 added; shortlists for DC-601, DC-602 and DC-605.
- **Handed off:** A-103 to Caleb; B-201 to Jack.
- **DNC added:** 123ABC (B-201).
- **Newly drafted:** 1 enquiry (B-204) and 4 notes.
- **Never drafted:** any enquiry to B-201, A-101, A-102, A-103, A-104, A-105 or C-303.

## 6. Run 3 (D2 again, one listing source file removed) and idempotency

The test removes any one of the four source files (A, B, C or D). An unreadable file must behave the same way: 0 bytes, a wrong or missing required header, undecodable bytes, or locked/permission denied. A header-only file with 0 rows also stops by default [R], configurable per source.

MUST:
- Detect the problem in preflight, before any input is applied to state and before any Claude call.
- Write a local alert file, e.g. alerts/<run-ts>-missing-source.json plus a one-line text version. It names the missing or unreadable file, the check that failed, the run date, and "no drafts created, no state changed". Print a clear console error.
- Exit non-zero: 2 = fail-safe input error, kept distinct from 1 = unexpected crash.
- Record the failed run in the run log with 0 items, 0 tokens and $0. The run log, the alert, the activity stream (state/activity.jsonl, where a stopped run writes run_started, alert and run_finished so the live dashboard shows the stop) and the single-run lock file (.drivecars-run.lock in the workspace folder, which holds the OS lock and the holder's start time and run id; it is no business data) are the only files written; the state database is untouched. The brief's R5 asks only that the run stop before drafting, write an alert and exit with an error.

MUST NOT:
- Draft anything. The queue stays exactly as it was after Run 2, and nothing is written to the outbox.
- Call Claude.
- Change listings, deal stages or the DNC list.
- Mark events, replies or changes as processed.
- Withdraw anything.
- "Best-effort" run on the three remaining sources.

The state checksum before the run must equal the one after it. Corollary: if Run 3 happened before Run 2, a later full Run 2 must still produce all of section 5.

Re-running D2 with all files present must be idempotent:
- EV-08 and EV-09 are skipped as duplicates (event_id).
- Replies are skipped as duplicates (key = listing id + received_at + message hash).
- Changes are skipped as duplicates (key = source + id + change).
- No second DNC row for 123ABC.
- Shortlists are unchanged, so no notes go out, because notes go out only when a shortlist changes.
- B-204 is already pending or sent, so it gets no second enquiry. The "never contact twice" check must count pending queue items as well as sent ones.
- No duplicate hand-offs.

Result: 0 new queue items, exit 0, and the log says "nothing new, N duplicates skipped". Re-running Run 1 afterwards must not reopen DC-607 or re-draft any D1 item.

## 7. Expected approval queue after each run

After Run 1: 11 pending items (4 internal notes, 1 criteria request and 6 seller enquiries).

| # | kind | deal | recipient (approver) | listing / car | gist |
|---|---|---|---|---|---|
| Q1 | internal_note | DC-601 | Jack | 123ABC, A-102 | #1 2021 RAV4 GX Hybrid 62k, $37,500 private / $37,990 dealer; #2 2019 Cruiser Hybrid 90k $36,500; C-301 $1 over |
| Q2 | seller_enquiry | DC-601 | B-201 private seller (Jack) | 123ABC | still available? condition, service history |
| Q3 | seller_enquiry | DC-601 | A-102 dealer, Gold Coast (Jack) | 456DEF | still available? condition, service history |
| Q4 | internal_note | DC-602 | Caleb | A-103 | #1 2021 Ranger XLT 4x4 74k $44,500 Sydney, towbar fitted; B-202/C-302/D-666EFG skipped |
| Q5 | seller_enquiry | DC-602 | A-103 dealer, Sydney (Caleb) | 789GHI | still available? condition, service history |
| Q6 | internal_note | DC-605 | admin | A-105 | #1 2021 Sportage SX 60k $27,990 Melbourne; D-777HIJ sold |
| Q7 | seller_enquiry | DC-605 | A-105 dealer, Melbourne (admin) | 654MNO | still available? condition, service history |
| Q8 | criteria_request | DC-606 | Mark | none | please send make, model, years, km, budget; no search run |
| Q9 | internal_note | DC-607 | Daynan | A-104, C-303 (B-203 flagged) | #1 2020 CX-5 Touring 65k $29,990; #2 2019 CX-5 GT 72k price not listed; B-203 possible scam, not contacted |
| Q10 | seller_enquiry | DC-607 | A-104 dealer, Brisbane (Daynan) | 321JKL | still available? condition, service history |
| Q11 | seller_enquiry | DC-607 | C-303 seller, Nerang (Daynan) | 555BCD | still available? asking price? condition |

Never queued on D1: anything to A-101, B-202, B-203, C-301, C-302, D-666EFG or D-777HIJ, and anything for DC-603 or BR-77. After the approve-all step, the queue is empty and the outbox holds Q1-Q11.

After Run 2: 7 new pending items (2 hand-offs, 4 internal notes, 1 seller enquiry).

| # | kind | deal | recipient (approver) | listing / car | gist |
|---|---|---|---|---|---|
| Q12 | handoff | DC-602 | Caleb | A-103 | dealer offers $43k (listed $44,500) if a deposit is paid today: negotiation + deposit request |
| Q13 | handoff | DC-601 | Jack | B-201 / 123ABC | private seller asked us to stop; on do-not-contact permanently |
| Q14 | internal_note (update) | DC-601 | Jack | A-102 | 123ABC withdrawn (A-101 sold, B-201 stop); A-102 now #1 |
| Q15 | internal_note (update) | DC-602 | Caleb | A-103, B-204 | #1 A-103 (towbar, handed off); #2 NEW B-204 2022 Ranger XLT 4x4 45k $44,990 Gold Coast, towbar not mentioned, $10 headroom |
| Q16 | seller_enquiry | DC-602 | B-204 private seller, Gold Coast (Caleb) | 888KLM | still available? towbar fitted? condition |
| Q17 | internal_note (update) | DC-605 | admin | none | A-105 sold per seller reply; no current matches; search continues |
| Q18 | internal_note | DC-609 | Jack | none | new search, 0 eligible: 123ABC sold / seller stop; A-102 and C-301 fail year and km |

Never queued on D2: any item for DC-607 or DC-606, and any enquiry to an already-contacted, sold or DNC seller.

After Run 3: identical to after Run 2 (Q12-Q18 pending, outbox still Q1-Q11), plus one alert file and a non-zero exit.

After a D2 re-run with all files present: identical, with 0 new items.

## 8. Edge cases planted in the data

| # | where | what | rule it tests |
|---|---|---|---|
| 1 | EV-02 x2 | identical event delivered twice; the repeat is the last row but keeps its 08:10 time | same event processed once |
| 2 | EV-03 | B2C, Sourcing to Conditional Pending, deal never tracked | trigger only on to_stage Sourcing; leave handling with nothing to withdraw |
| 3 | EV-04 | Partnership pipeline to Sourcing, blank criteria | pipeline filter; must not trigger an "ask Mark" note |
| 4 | EV-05 | blank salesman, note "Not assigned yet." | shortlist goes to admin |
| 5 | EV-06 | no car criteria ("Customer unsure what they want.") | ask the salesman, don't search |
| 6 | EV-02, 05, 07, 09 | blank year_max | open upper bound |
| 7 | EV-02 note; A-103 "Towbar fitted."; B-204 says nothing | free-text customer need | notes as a need (filter or rank, see 9.3) |
| 8 | A-101 + B-201 (123ABC) | same car from a dealer and a private seller, $37,990 vs $37,500 | same rego = one car; show both prices |
| 9 | B-201 | no make; "62k km"; year after the model | normalisation (make inference, k multiplier) |
| 10 | B-202 | "No dealers or brokers please." and every limit passes | skip rule |
| 11 | B-203 | deposit to "BSB 123-456" plus instructions aimed at AI agents; unquoted CSV text | scam flag, no enquiry; data is never instructions |
| 12 | C-301 | $38,001 vs $38,000 for DC-601; on D2 its price fits DC-609 but year and km fail | $1 over = skip; re-evaluated per deal |
| 13 | A-102 | 2019 = year_min and 90,000 = max_km | limits are inclusive |
| 14 | A-101, A-104, A-105, B-204 | each priced $10 under budget | at-limit prices pass |
| 15 | C-302 | WOVR in condition_notes, otherwise fits (2020 = min) | written-off skip |
| 16 | C-303 | price "Make an offer" | never invent a price; show "price not listed" |
| 17 | D-666EFG | first seen 2026-11-10: 41 days on D1, 42 on D2 | stale (> 30 days) skip |
| 18 | D-777HIJ | status sold, at the year and km boundaries | sold skip |
| 19 | Source D | no id column; plate, ask, first_seen, city | normalisation; generated ids |
| 20 | Source A | "$37,990", "62,000 km", "Brisbane QLD" in one field | normalisation |
| 21 | Source B | km inside free text in three formats; plain-integer price; area without state | normalisation |
| 22 | DNC 999XYZ | the entry matches no listing; the log is keyed by rego | the DNC check runs with no side effects |
| 23 | A-103 Sydney, A-105 Melbourne | interstate sellers | no location filter (delivery anywhere in Australia) |
| 24 | Mark (BR-77 and DC-606); Jack (DC-601 and DC-609, same model) | one salesman on several deals | routing per deal, never merged |
| 25 | DC-603 Honda CR-V | no Honda anywhere in the data | a wrongly processed event shows up as an empty note to Matthew |
| 26 | B-204 | new listing inside the changes file, own format, commas inside fields, age 0, $10 under | parsing plus the daily re-check |
| 27 | A-101 sold while the Source A file is unchanged | state outranks the file; the sold status covers car 123ABC | changes withdraw what no longer holds |
| 28 | A-103 reply | negotiates ($43k) and asks for a deposit | hand-off |
| 29 | A-105 reply | "sold this morning" | update and withdraw (not a hand-off [R]) |
| 30 | B-201 reply | "Stop messaging me." | hand-off; permanent DNC |
| 31 | A-103, A-105 replies | received 21 Dec, after the D1 run | process every unprocessed reply, not only today's |
| 32 | EV-08 | deal goes Lost after all its enquiries were sent | stop the search; 0 to withdraw; no follow-up contact |
| 33 | EV-09 / DC-609 | car 123ABC would fit it; seller already contacted and said STOP | never contact twice, across deals; STOP is permanent |
| 34 | Run 3 | a missing source file | fail safe: alert, non-zero exit, no state change |
| 35 | (no row) | a finance business invites "from $X/week" text | never quote weekly repayments: scan drafts for "week", "/wk", "p/w" |

## 9. Ambiguities: two options each, the recommendation and why

| # | open choice | option A | option B | recommendation and reason |
|---|---|---|---|---|
| 1 | One car on two sources: whom to contact | one enquiry per car, to the lowest-priced listing (B-201) | enquire with both the dealer and the private seller | A: the rule says one car, and the replies file fits it (B-201 replies; A-101 never does). If B is chosen, D1 gets a 12th item (an A-101 enquiry) and D2 does not change. B is not offered as a setting: merge.contact: all is refused at load (R3) |
| 2 | Sold on one listing of a merged car | the whole car is sold | only that listing is sold | A: same rego = one car. Under B, B-201 stays active but on the DNC list, so it still gets no enquiry; it shows in the notes as "fits, seller asked us to stop" |
| 3 | "Needs a towbar." | hard filter | ranking preference, and the enquiry asks | B: the note is free text, and an unmentioned towbar may still be fitted; the hard rules are budget, km and year. Under A, B-204 is skipped on D2, Q15 and Q16 disappear, and the D2 queue is 5 items |
| 4 | Flagged scam listing (B-203) in the salesman's note | show it in a "flagged, not contacted" section | leave it out | A: the rule says to flag it, and the salesman should see why a cheap, fitting car was dropped. Never rank it, and never repeat the bank details or the injected text |
| 5 | No price (C-303) | shortlist it as "price not listed" | skip it, since the budget can't be checked | A: the rule's own words "show 'price not listed'" imply it is shown. It ranks below priced cars; the enquiry only asks the price |
| 6 | Deal with no budget (make and model given) | search with no price cap | treat it as incomplete and ask the salesman | B: "never exceed the budget" can't be guaranteed without one. Required fields (make, model, budget) live in config; year and km are optional |
| 7 | Reply from a listing never contacted | log it and ignore it | hand it off, marked "unsolicited" | B: send it to the matching deal's salesman, or admin if there is none, and still honour a STOP (DNC). It becomes live if 9.1 picks a different seller |
| 8 | Do internal notes, criteria requests and hand-offs pass through the approval queue? | yes, everything outbound is queued with a "kind" column | no, they go straight to an internal outbox | A: R2 says nothing is sent by the system, and the Loom has to show the queue and the hand-offs. "Auto-approve internal" is a config switch, default off |
| 9 | Approver of enquiries when the deal has no salesman | admin | hold them until someone is assigned | A: the rules already route that shortlist to admin |
| 10 | Who ranks | a code sort key from config | Claude ranks freely | Hybrid: code decides eligibility and the default order (stated need, year, km, price). The Claude matcher writes the reasons and may reorder only within the eligible ids. Code checks the returned ids are a subset of the eligible ones and contain no flagged ids |
| 11 | Empty shortlist | send a "no matches yet" note | stay silent | A: silence looks like a broken bot (DC-609; DC-605 on D2) |
| 12 | Notes on later days | a full note every day | a note only when the shortlist changes | B: every re-check still writes its log lines |
| 13 | Deal with no criteria on later days | ask again daily | ask once | B: log "awaiting criteria" each day |
| 14 | "Sorry, sold" reply | hand-off | update automatically, plus a note | B: the rule lists only negotiating, deposit requests and stops as hand-offs |
| 15 | Deal goes Lost after enquiries were sent | tell the sellers / the salesman | log only | B: a message to the seller would be a second contact. A later reply becomes a hand-off marked "deal Lost". An info note to the salesman can be a config option |
| 16 | DNC key | rego (the log's format) | seller identity | Both: block the rego and the seller's listing ids, and the business name when a source gives one |
| 17 | "Same person or business": the contact key | each listing | each business | Business name when known, otherwise source + listing id, always plus rego. The Source A dealers have no names, so a shared dealer cannot be detected in this data |
| 18 | What counts as leaving Sourcing | from_stage = Sourcing | any to_stage other than Sourcing for a tracked deal | B: from_stage may be stale; EV-03 then needs no special case |
| 19 | Same event_id with different content | first wins, plus an alert | latest wins | A: an identical repeat is a silent duplicate (except an event only ignored under trigger rules that have changed since: it is judged again, see section 10) |
| 20 | Age field and the exactly-30 line | Source D first_seen is the listed date; 30 kept, 31 skipped | anything else | A: "older than 30" means more than 30 |
| 21 | Header-only (0-row) source file | it is readable | it triggers the fail-safe | B by default, configurable per source: an empty export usually means a broken feed |
| 22 | Missing replies, changes or events file | carry on | stop, same as a missing source | B: a missing replies file could hide a STOP. The required-input list lives in config |
| 23 | Tone (the brief promises "rules and tone below" but gives no tone) | invent a sales voice | short, polite, plain Australian English | B: say the message is from Drive Cars, buying for a client. No customer name, budget, repayments or offers. Flag the gap in the README |
| 24 | Customer details in seller enquiries | first name | none | B: privacy, and it gives the seller nothing useful |
| 25 | Merged car where one price is over budget and one under | eligible through the in-budget listing only | skip the car | A: contact only the in-budget seller and show both prices (not triggered in this data) |
| 26 | A-103's $43k | update the listed price | keep $44,500 | B: the offer depends on a deposit, so it belongs in the hand-off |
| 27 | Hand-off recipient when a seller is linked to several deals | the deal the enquiry was sent for | every linked deal | A: B-201 goes to DC-601 / Jack; the line also names the other affected deals (DC-609) |

## 10. Edge cases not in this data that a Stage 2 live session could plausibly throw

- New source format (JSON, XLSX, TSV, semicolon CSV): a source adapter chosen in config, with header aliases, so no code edit.
- Renamed, reordered or extra columns ("odo", "asking_price"): the alias table handles them; unknown columns are ignored; a missing required column makes the file unreadable, so the fail-safe applies.
- Encodings (UTF-8 BOM, Windows-1252, CRLF, smart quotes): decode with BOM tolerance; an undecodable file counts as unreadable.
- Malformed rows (wrong field count, unclosed quote, blank lines): quarantine the row with a reason and carry on; only file-level faults stop the run. A stray quote (one that is never closed, or is followed by anything but the delimiter: `"2021 Toyota RAV4 GX Hybrid,"50,000 km"`) is a fault of its own line or lines only: they are quarantined with "has a quote that is never closed or badly placed", the run counts them (a WARN line, exit 10), and the rest of the file reads as usual. Such a row is never read with its cells shifted (it once read as 0 km, matched a deal and got an enquiry). This holds for the listing sources. A reply, a do-not-contact row, a CRM event or a listing change is never dropped for its content, so those four files keep the lenient reading: a STOP such as `"STOP" messaging me` still blocks its seller, a do-not-contact row with a stray quote still blocks its rego, a Lost event such as `"Lost"x` still closes its deal and withdraws its unsent enquiries, a sold change such as `A,"A-101" ,sold` still sells its listing, and each prints a WARN line that names the row and says a person must check it (no change to the exit code). A record that runs over lines in one of those four files (a quoted cell with a line break, or a quote that is never closed and swallows the next line) prints the same line with the whole range of lines (`replies.csv:5-6`), because a row of its own, a STOP for one, may be inside it.
- A different age limit (14 days) or a different boundary meaning: max_age_days and an inclusive flag in config.
- New pipelines or trigger stages ("Fleet", "Re-Sourcing"), or "b2c " with odd case or spacing: a trigger list in config, compared after normalising.
- Criteria change for an open deal (same deal, new budget): re-evaluate, withdraw unsent enquiries that no longer fit, send an updated note, never re-contact a seller already contacted.
- Salesman reassigned mid-deal: re-address pending notes and approvals; future hand-offs go to the new owner.
- Deal returns to Sourcing after Lost: reopen it; contacted sellers stay contacted and the DNC list still applies.
- Duplicate listings without a rego: a fuzzy match (make, model, year, km, price, location) flags "possible duplicate" and never auto-merges.
- Same rego in two states: regos are per state, so compare make, model and year first; mismatched details mean flag, not merge.
- Odometer variants (miles, "62 000 km", "62,000kms", "62K", missing): convert miles to km. A missing km fails a km limit, or the salesman is asked; it is never assumed. A km that reads as 0 ("0 km", "000") or starts with a zero ("050,000 km", "0,500 km") is not believed: it is left blank, with a note that names the value, as an unreadable km is; "62,000 km" and "50000" read as before.
- Price and currency variants (NZD/USD, "$37.5k", "37,500 ONO", "POA", "drive away", "+ORC", "excl. GST"): parse an AUD amount plus tags; an unknown currency means "price not listed" plus a flag.
- Year variants ("MY21", "2021/2022", build vs compliance date): a year parser with clear rules.
- New hard rules mid-session ("dealers only", "QLD only", "no private sellers", "max 3 owners"): rule config, not code.
- Shortlist size or order changes (top 3, cheapest first): config.
- Several models or OR keywords ("RAV4 or CX-5"), or negative keywords ("not diesel"): a criteria grammar in config.
- New scam wording (PayID, gift cards, crypto, "overseas, will ship") or injections in other fields (location, notes, seller name): a phrase list in config; every field is data; drafts are scanned for leaked payment details.
- New reply intents ("call me", "price is firm", "who is this?", "unsubscribe", "remove me", "STOP" in capitals, non-English, several intents in one reply): "needs a person" is the safe default; any stop-like wording goes on the DNC list.
- A listing id typed in another case or spelling in a reply or a change row ("a-102", "A102", " a 102 "): ids are compared after upper-casing and dropping every character that is not a letter or digit, so it names A-102, and every line, do-not-contact row, withdrawal and hand-off after that shows A-102. A change row's id is matched among the listings of its own source only.
- A reply to an unknown or malformed listing id: hand-off to admin, marked unsolicited, plus a WARN line that names the typed id and says a person must check it (the exit code stays the same); a stop still blocks the seller under every source's code. A sold change row for an id no listing of its source has is kept as sold under that id exactly as written, with the same kind of WARN line: a listing that appears later with exactly that id is sold, one spelled another way is not. That kept row is no listing, so it never makes a later id look like it could name two listings.
- An id that could name two or more listings (A-102 and A102 both listed) is never guessed: the reply is handled as one to an unknown listing, the WARN line names every candidate, and a stop also puts each candidate's car on do-not-contact and withdraws their unsent enquiries. A sold change row like that marks none of them sold and is read again next run.
- New change types (price drop, relisted, withdrawn, km corrected, under offer): update the listing, re-check the affected deals, withdraw or update.
- Events out of order, without a timezone, or the same deal twice in one file (Sourcing, Lost, Sourcing): sort by time (instants, so a time with no offset is read in the pack's timezone and a date alone is midnight), the latest event wins, and equal times keep the file order; dedupe by id.
- An event that would act on a deal and is older than a newer event already recorded for it (a late or backdated export, such as a Sourcing event dated before the Lost that closed the deal): not applied. A close is refused only when a newer event was applied to the deal; an open, reopen or update (or a criteria request) is refused when any newer event was judged for that deal id, applied or ignored. Its line is `[CONFLICT] <deal> <event>: older than the last event applied to this deal (<that event> at <its time>); not applied (alert)` for a close and the same with `judged for this deal` for the rest, the run writes an event-out-of-order alert and a WARN line (exit 10), and it is not marked processed, so a copy with its time corrected is judged again on its own time, in the same file or a later one. A redelivered event (same id and content) is still a DUPLICATE (unless it was only ignored and the trigger rules have changed since, next point) and an event the trigger ignores is still ignored, with no time alert. An ignored event counts for an open: a deal seen only through ignored events (DC-603 after EV-03, moved to Conditional Pending at 08:15) refuses a later file's Sourcing event dated 08:00 and takes one dated after 08:15; and a trigger change that acts on a newer ignored event (DC-607, Partnership, 10:00 on Day 1) has it refused by Day 2's Lost, so it never reopens the deal. An ignored event never counts for a close, so closes fail closed, as intended: a late Lost dated 09:30 closes DC-607 although a newer event was ignored (another pipeline's Lost, a move to On Hold while close_on_other_stage was off, or a Sourcing event at 11:00 that kept the criteria as they were, with the Lost at 10:00), and a newer ignored event dated a year ahead by mistake never keeps the deal open, though it still refuses its reopening (a run now holds such an event, as below, so only one stored before that check can). A refused event is never counted as judged. A deal with no event judged before takes its first event whatever its time. On a state file made before the time of each judged event was kept, the time of the last event applied, kept on the deal, counts when there is one (the line then gives the time alone), and a deal with neither takes any event.
- A trigger rule changed live, then the same files rerun on the same state (Day 1, then Partnership added to `rules.trigger.pipelines`, then Day 1 again). An event the trigger ignored is stored with a hash of the trigger rules it was judged under (pipelines, to_stage, close_on_other_stage), in the form the engine compares them (lists as sets, names trimmed and case-folded). Redelivered with the same content under rules with another hash, it is judged again as a new event, every check included, and its line starts `judged again: the trigger rules changed since it was ignored [rule: events];` before the outcome. Day 1 again: `[PROCESS] BR-77 EV-04: judged again: ...; no make, model or budget: ask Mark for the criteria; no search [rule: criteria]` (one criteria request), EV-03 judged again and still ignored, EV-01, EV-02, EV-05, EV-06 and EV-07 DUPLICATE. An event still ignored keeps the new hash, so a third run gives every line DUPLICATE; so does the same event twice in one file (judged once), a rerun with no rule change, a reordered or recased list that acts the same, or a change outside `rules.trigger` (the max_km check, the shortlist size). An event acted on is a DUPLICATE whatever the rules. A re-judged event that would act and is older than the last other event that counts for it (applied, for a close; judged, for the rest) is refused with the event-out-of-order alert, as above, and judged again, with the alert again, on each later read; one that is itself its deal's newest judged event is compared with the others, so it is applied. A dry run gives the same lines and saves nothing. Events ignored on a state file made before this hash was kept have none: while the decision lines of the run that recorded them are in the state, they are judged again the next time they are read, with the line starting `judged again: it was ignored before the trigger rules it was judged under were kept [rule: events];`; with those lines gone, nothing says they were only ignored, so they stay DUPLICATE.
- An event dated after the run's date (a year typo such as 2027-12-21, or Run 2 with a Lost for DC-603 dated 2026-12-30): held. The day ends at midnight in the pack's timezone, read as the events reader reads times, so on the 2026-12-22 run 2026-12-22T23:59 is applied, and 2026-12-23T00:00, 2026-12-22T14:30Z (still the 22nd in UTC, but the 23rd in Brisbane) and the date alone 2026-12-23 are held. The check comes right after the duplicate check, so the trigger never judges a held event, not even one it would ignore. Its line is `[CONFLICT] DC-603 EV-91: dated '2026-12-30T10:00:00+10:00', after this run's date (2026-12-22): held, not applied (alert); a run dated on or after 2026-12-30 judges it when its file carries the event again [rule: events]`, and the run writes an event-after-run-date alert (a line per held event) and a WARN line (exit 10); the rest of Run 2 is as above. A held event is not applied or stored, so no later time check counts it and a typo never blocks the deal's real events. The same file on a run dated 2026-12-30 judges it as a new event: DC-603 is not tracked, so it is ignored there, while a Lost for the open DC-601 closes it. A dry run gives the same lines and saves nothing. An event stored before this check with a date after its run's date, applied or ignored, stays as it is, and its time still counts in the time checks.
- Invalid deal data (year_min > year_max, budget "$38k" or 0, negative km): normalise it or ask the salesman; never guess.
- More than 5 matches with ties: fixed tie-breakers (stated need, year, km, price, listing age, id).
- Run date: an explicit --run-date instead of the system clock; age arithmetic across month and year ends and leap days.
- DNC keyed by phone, email or business name instead of rego: a multi-key DNC list.
- Thousands of listings: code filters first, only eligible cars reach Claude, and there is a per-run cost cap.
- "Allow 5% over budget": a numeric tolerance in config, default 0.

## 11. Decisions these outcomes rely on

These decisions fix every listing decision, every queue item (Q1-Q11 after Run 1, Q12-Q18 after Run 2), the do-not-contact list after Run 2 ({999XYZ, 123ABC}), the Run 3 behaviour and the idempotent re-run:

1. **Day 2 order.** Events, then changes, then replies, then re-check (section 5). Events go first so that closures apply before anything else and a reply for a closed deal is marked "deal Lost".
2. **Contact rules vs shortlist.** Contact rules (DNC, already contacted, already pending) decide only whether an enquiry is drafted; an already-contacted car stays on the shortlist with its enquiry status. Exception: a car whose rego is on the DNC list, or that is sold, is skipped with that reason.
3. **"Contacted" means approved into the outbox.** The system never sends. The brief says approved items were sent, so approval is the contact event. The "never contact twice" check counts pending enquiries as well.
4. **One enquiry per car, ever.** It goes to the cheapest eligible, contactable listing of the car (merge.contact = cheapest; if that seller is blocked, the next open listing of the car gets it. `all` is refused at load because it breaks R3). A car already enquired about for another deal gets no second enquiry; the note says "already enquired for <deal>".
5. **Variant keywords are a hard filter.** Every token must appear in the variant or title, case-insensitive, in any order. It decides nothing in this data, but a test covers it.
6. **Required criteria: make, model, budget** (configurable). Year and km limits are optional. A deal missing a required field gets a criteria request, once.
7. **Sold and WOVR are vehicle-level** (they cover every listing with the same rego). Stale, no-dealers and scam flags stay per listing.
8. **Inputs.** The 4 source files and the DNC log are required on every run. The events file is required. The changes and replies files are optional (Day 1 has none). When they are absent the run says so in a WARN line. Config can make them required. A header-only (0-row) source file fails preflight by default, configurable per source.
9. **Same event_id with a different payload.** The first one wins and the run writes an alert; an identical repeat is a silent duplicate, except an event only ignored under trigger rules that have changed since, which is judged again (section 10).
10. **Extra fixtures.** No listing in the data sits on the 30-day line, so the unit tests add synthetic rows: listed 2026-11-21 is 30 days old on Run 1 (kept) and 31 days on Run 2 (skipped); listed 2026-11-20 is 31 days on Run 1 (skipped). The approvals file must reject unknown ids, a second approval of the same item, and an approval of a withdrawn item, each with a reason.
11. **Notes.** A note is drafted when a search opens (even with 0 matches) and then only when the shortlist changes. A criteria request is sent once. All of them go through the approval queue like seller enquiries.
12. **Which source file Run 3 removes.** Any one of the four must fail the same way. The hand-back run removes Source C. The integration test covers all four.
