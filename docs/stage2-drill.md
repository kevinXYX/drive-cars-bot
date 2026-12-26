# Stage 2 drill: changing the rules while the client watches

In Stage 2 the client gives a new business and unseen data, we run the system on it, and then he changes the rules while he watches. This page rehearses that on the made-up rental business in `packs/rehearsal` (Quokka Keys, a rental-property finder for tenants). It lists the twelve changes he is most likely to ask for. Each one is a config edit and nothing else: no code changes.

Every item below was run on a scratch copy of the pack on the fake backend, and the effect shown is copied from that run. The committed pack is never edited.

## Set up

Make a fresh scratch copy before each item, so one edit never carries into the next.

```powershell
function New-Drill {
    $script:drill = Join-Path $env:TEMP "quokka-drill"
    Remove-Item -Recurse -Force $drill -ErrorAction SilentlyContinue
    New-Item -ItemType Directory $drill | Out-Null
    foreach ($part in "config", "skills", "bots", "data") { Copy-Item -Recurse "packs/rehearsal/$part" $drill }
}
```

Run these from the repository root. Make the edit in the scratch copy (`$drill`), then check it and preview Day 1. `--root` points at the scratch copy, and a relative `--inbox` is read from it.

```powershell
python -m drivecars --root $drill doctor --backend fake
python -m drivecars --root $drill run --date 2026-12-21 --inbox data/day1 --backend fake --dry-run
```

A dry run saves nothing, so you can edit and run again at once. Each run prints one decision line per request and listing, then a summary. Compare the lines named in "What changes" with the unedited run.

The unedited Day 1 run for the 2026-12-21 date:

- Four requests are searched and one is held (TR-106 has no criteria, so its manager Dana is asked for them).
- Shortlists: TR-101 is P-102, property 12WATTLEST, S-204. TR-102 is P-104, S-206, P-105. TR-105 is S-210, P-109. TR-107 is S-208, P-107, S-209.
- `would queue 16 new items (4 internal_note, 11 agent_enquiry, 1 criteria_request)`.

The rules live in two places in `skills/rental-search/SKILL.md`: prose for people, and the `drivecars-rules` block that the code reads. Edit the block. If the client asks for a change in the live session, change the matching prose line too, so the file still tells the truth. `doctor` checks the block and every template, and a wrong value stops with the file, the key and the problem (exit 3).

The paths below are inside the scratch copy. `SKILL` means `skills/rental-search/SKILL.md`.

## 1. A different age limit

"Listings up to 30 days old are fine."

Edit `SKILL`, the `stale` check:

```diff
-    max_days: 21
+    max_days: 30
```

Run Day 1 (the commands above).

What changes: P-103 was skipped as 26 days old and is now a match, so TR-101 gets a fourth property.

```
-[SKIP] TR-101 P-103: listed 2026-11-25 is 26 days old, over the 21-day limit [rule: stale]
+[MATCH] TR-101 P-103: 2 is at the 2 minimum bedrooms; ... $580 is $120 under the $700 max weekly rent; ... enquiry to P-103
-[RANKED] TR-101 shortlist: P-102, property 12WATTLEST, S-204 (matcher)
+[RANKED] TR-101 shortlist: P-102, P-103, property 12WATTLEST, S-204 (matcher)
```

The summary changes to `would queue 17 new items (4 internal_note, 12 agent_enquiry, 1 criteria_request)`.

## 2. Agencies only (the dealers-only change)

"Only agencies. No owner-managed listings." This is the rental version of "dealers only".

Edit `SKILL`, the `agent_type` check. The `allowed` list on the `agent_type` check is the first one in the file:

```diff
   - id: agent_type
     type: in_set
     item: agent_type
-    allowed: []                      # empty = all; e.g. [agency] for "agencies only", or excluded: [owner]
+    allowed: [agency]
```

What changes: owner-managed listings are skipped by a check, and their enquiries are gone.

```
-[MATCH] TR-105 S-210: 1 is at the 1 minimum bedrooms; $650 is at the $650 max weekly rent; enquiry to S-210
+[SKIP] TR-105 S-210: agent type owner is not agency [rule: agent_type]
-[RANKED] TR-105 shortlist: S-210, P-109 (matcher)
+[RANKED] TR-105 shortlist: P-109 (template)
-[FLAGGED] TR-107 P-108: possible scam (...) [rule: upfront_payment]; ...
+[SKIP] TR-107 P-108: agent type owner is not agency [rule: agent_type]
```

Checks run before the scam flags, so the owner-posted scam listing P-108 is now skipped by its agent type rather than flagged. The summary changes to 15 items (4 internal_note, 10 agent_enquiry, 1 criteria_request).

## 3. One state only

"Queensland only."

Edit `SKILL`, the `state` check. This is the second `allowed: []` line, the one under `item: state`:

```diff
   - id: state
     type: in_set
     item: state
-    allowed: []                      # empty = all; e.g. [QLD]
+    allowed: [QLD]
```

What changes: every New South Wales and Victorian listing is skipped, and a request left with nothing gets the empty-shortlist note.

```
+[SKIP] TR-102 P-104: state NSW is not QLD [rule: state]
+[SKIP] TR-102 S-206: state NSW is not QLD [rule: state]
+[DRAFTED] TR-102 write: no properties fit: the empty-shortlist note from the template
+[SKIP] TR-105 S-210: state VIC is not QLD [rule: state]
+[RANKED] TR-107 shortlist: S-208, S-209 (matcher)
```

TR-102 and TR-105 have no matches left, and TR-107 loses P-107 (Paddington NSW). The summary changes to 10 items (4 internal_note, 5 agent_enquiry, 1 criteria_request). The words "no properties fit" are the engine's empty-shortlist text with the pack's own plural for a unit (`unit_plural: properties` in `config/pack.yaml`).

## 4. A different shortlist size

"Only the top two."

Edit `SKILL`, the `shortlist` block:

```diff
 shortlist:
-  size: 5
+  size: 2
```

What changes: the third property of each shortlist drops off and is not contacted.

```
-[RANKED] TR-101 shortlist: P-102, property 12WATTLEST, S-204 (matcher)
+[RANKED] TR-101 shortlist: P-102, property 12WATTLEST (matcher)
-[RANKED] TR-102 shortlist: P-104, S-206, P-105 (matcher)
+[RANKED] TR-102 shortlist: P-104, S-206 (matcher)
-[RANKED] TR-107 shortlist: S-208, P-107, S-209 (matcher)
+[RANKED] TR-107 shortlist: S-208, P-107 (matcher)
```

The summary changes to 13 items (4 internal_note, 8 agent_enquiry, 1 criteria_request).

## 5. Order by price

"Cheapest first, then the earliest date."

Edit `SKILL`, `shortlist.default_order`: swap the two middle keys.

```diff
   default_order:
     - stated_need
-    - {field: available_from}
     - {field: weekly_rent}
+    - {field: available_from}
     - {field: id}
```

What changes: the shortlists keep the same properties in a new order, and the enquiries are numbered in that order.

```
-[RANKED] TR-101 shortlist: P-102, property 12WATTLEST, S-204 (matcher)
+[RANKED] TR-101 shortlist: S-204, property 12WATTLEST, P-102 (matcher)
-[RANKED] TR-102 shortlist: P-104, S-206, P-105 (matcher)
+[RANKED] TR-102 shortlist: P-104, P-105, S-206 (matcher)
-[RANKED] TR-105 shortlist: S-210, P-109 (matcher)
+[RANKED] TR-105 shortlist: P-109, S-210 (matcher)
```

The summary stays at 16 items. TR-102 still puts P-104 first because it meets the stated courtyard need, and a stated need ranks before price.

## 6. A budget tolerance

"Allow $10 over the maximum rent."

Edit `SKILL`, the `rent` check: add one line under `limit`.

```diff
   - id: rent
     type: max
     item: weekly_rent
     limit: max_rent
+    tolerance: 10
     if_missing: price_not_listed
```

What changes: S-203 ($710 against a $700 maximum) is no longer skipped.

```
-[SKIP] TR-101 S-203: $710 is $10 over the $700 max weekly rent [rule: rent]
+[MATCH] TR-101 S-203: ... $710 is $10 over the $700 max weekly rent, inside the $10 tolerance [rule: rent]; ... enquiry to S-203
-[RANKED] TR-101 shortlist: P-102, property 12WATTLEST, S-204 (matcher)
+[RANKED] TR-101 shortlist: P-102, property 12WATTLEST, S-203, S-204 (matcher)
```

The summary changes to 17 items. A percentage works the same way: `tolerance: "5%"` (quoted) lets in the same listing and shows `inside the 5% ($35) tolerance`.

## 7. A new skip phrase

"Skip anything that says corporate lease only."

Edit `SKILL`: add a check after `share_only`, before the `agent_type` check. It has its own reason, so the skip line says what happened.

```diff
     patterns: ['\b(room only|single room|share ?house|shared (house|accommodation)|rooms? for rent)\b']
+  - id: corporate_only
+    type: pattern
+    fields: [title, notes]
+    reason: corporate lease only
+    patterns: ['\bcorporate lease\b']
   - id: agent_type
```

What changes: S-206 ("Corporate lease only." in its notes) is skipped.

```
-[MATCH] TR-102 S-206: 4 is 1 over the 3 minimum bedrooms; ... enquiry to S-206
+[SKIP] TR-102 S-206: corporate lease only [rule: corporate_only]
-[RANKED] TR-102 shortlist: P-104, S-206, P-105 (matcher)
+[RANKED] TR-102 shortlist: P-104, P-105 (matcher)
```

The summary changes to 15 items (4 internal_note, 10 agent_enquiry, 1 criteria_request).

## 8. A new scam phrase

"Keys couriered after signing, owner overseas: that is a scam."

Edit `SKILL`: add a flag at the end of the `flags` list, after `prompt_injection`, with its own reason.

```diff
       - '</?(system|instructions?|assistant)>'
+  - id: keys_by_post
+    reason: possible scam (keys sent after signing, owner overseas)
+    fields: [title, notes]
+    patterns: ['\bkeys? (will be )?(couriered|posted|mailed)\b', '\bowner (is )?(currently )?overseas\b']
```

What changes: S-209 ("Owner currently overseas, keys will be couriered after signing.") is flagged, never ranked and never contacted. It also appears in TR-107's note under "Flagged, not contacted".

```
-[MATCH] TR-107 S-209: 2 is at the 2 minimum bedrooms; price not listed [rule: rent]; ... enquiry to S-209
+[FLAGGED] TR-107 S-209: possible scam (keys sent after signing, owner overseas) [rule: keys_by_post]; not ranked and not contacted
-[RANKED] TR-107 shortlist: S-208, P-107, S-209 (matcher)
+[RANKED] TR-107 shortlist: S-208, P-107 (matcher)
```

The summary changes to 15 items (4 internal_note, 10 agent_enquiry, 1 criteria_request).

## 9. A new reply intent

"If an agent asks for an application form or references, sort that as its own thing."

This one needs Day 1 saved first, because replies only make sense after enquiries went out. Run Day 1 for real on the scratch copy, approve, edit, then preview Day 2:

```powershell
New-Drill
python -m drivecars --root $drill run --date 2026-12-21 --inbox data/day1 --backend fake
python -m drivecars --root $drill approve --all --by "Casey Approver"
```

Edit `SKILL`: add the intent under `replies.intents`, before `available`:

```diff
+    application_request:
+      action: handoff
+      combine: union
+      patterns: ['\bapplication( form)?\b', '\breferences?\b']
     available: {action: log}
```

```powershell
python -m drivecars --root $drill doctor --backend fake
python -m drivecars --root $drill run --date 2026-12-22 --inbox data/day2 --backend fake --dry-run
```

What changes: P-105's reply ("Please send your application form and references.") gets the new intent, and its hand-off to the manager says so.

```
-[TRIAGED] TR-102 reply P-105: other; actions: handoff
+[TRIAGED] TR-102 reply P-105: application_request, other; actions: handoff
```

The Q20 hand-off summary reads `replied. Application request and unclear reply; needs you.` and its intents line reads `Intents: application_request, other.` Every other line is unchanged. The pattern adds the intent. The fake triage bot knows only the built-in intents, so it still adds `other`. Without the edit the same hand-off reads `replied. Unclear reply; needs you.`

## 10. A new source format

"Here is a third feed, a CSV from a partner site, with its own column names."

Two edits. First, put the file in the Day 1 inbox of the scratch copy (`data/day1/partner_feed.csv`):

```csv
ref,street_address,locality,region,beds,baths,garage,rent_weekly,pet_policy,move_in_date,first_listed,advertiser,advertiser_email,blurb
N-301,9 Gum Tree Ln,West End,QLD,2,1,1,$610 pw,yes,2027-01-08,2026-12-18,agency,n-301@lettings.example,Bright unit near the river.
N-302,14 Sandpiper Pl,West End,QLD,2,1,1,$690,no,2027-01-12,2026-12-15,agency,n-302@lettings.example,Quiet street.
```

Second, edit `config/sources.yaml`: add an entry under `listing_sources`, before the `aliases:` line. Each listing field names a column of the new file and a parser; the code letter (`N`) is the prefix of its listing ids.

```diff
+  partner:
+    label: Partner feed (CSV)
+    file: partner_feed.csv
+    code: N
+    format: csv
+    id: {column: ref}
+    fields:
+      address:          {column: street_address,   parse: text}
+      suburb:           {column: locality,         parse: text}
+      state:            {column: region,           parse: text}
+      bedrooms:         {column: beds,             parse: int}
+      bathrooms:        {column: baths,            parse: int}
+      parking:          {column: garage,           parse: int}
+      weekly_rent:      {column: rent_weekly,      parse: money}
+      pets_allowed:     {column: pet_policy,       parse: enum}
+      available_from:   {column: move_in_date,     parse: date}
+      listed:           {column: first_listed,     parse: date}
+      agent_type:       {column: advertiser,       parse: enum}
+      agent_email:      {column: advertiser_email, parse: key}
+    text: {title: blurb}
+    status: null
+    empty_file: fail
+
 aliases: {}
```

What changes: the new listings go through every rule at once, with no other edit.

```
+[MATCH] TR-101 N-301: 2 is at the 2 minimum bedrooms; ... $610 is $90 under the $700 max weekly rent; ... enquiry to N-301
+[MATCH] TR-101 N-302: ... $690 is $10 under the $700 max weekly rent; ... enquiry to N-302
+[RANKED] TR-101 shortlist: P-102, N-301, property 12WATTLEST, N-302, S-204 (matcher)
+[SKIP] TR-102 N-301: different suburb: West End (wanted Newtown or Marrickville) [rule: suburb]
```

The summary changes to 18 items (4 internal_note, 13 agent_enquiry, 1 criteria_request). A listing file is required on every run, so a real change also puts `partner_feed.csv` in each later inbox (the Day 2 run fails its input check without it, exit 2).

## 11. A new required field

"A request needs a move-in date before we search."

Edit `SKILL`, the `criteria` block:

```diff
 criteria:
-  required: [suburbs, max_rent]
+  required: [suburbs, max_rent, move_in_by]
```

What changes: TR-105 has no move-in date, so it stops being searched and its manager (admin) is asked for it. TR-106 is asked for the date as well.

```
-[PROCESS] TR-105 EV-05: Tenant to Searching: search opened [rule: trigger]; no manager, so the notes and approvals go to admin [rule: routing]
+[PROCESS] TR-105 EV-05: no move in by: ask admin for the criteria; no search [rule: criteria]
-[PROCESS] TR-106 EV-06: no suburbs or max weekly rent: ask Dana for the criteria; no search [rule: criteria]
+[PROCESS] TR-106 EV-06: no suburbs, max weekly rent or move in by: ask Dana for the criteria; no search [rule: criteria]
+[HOLD] TR-105 criteria: missing move in by [rule: criteria]
+[QUEUED] TR-105 Q9: criteria_request to admin (approver admin)
```

The summary reads `requests: 3 searched, 2 held` and `would queue 14 new items (3 internal_note, 9 agent_enquiry, 2 criteria_request)`. The field must already exist in `config/pack.yaml` under `request_fields`; a field that does not exist is a config error that `doctor` names.

## 12. New routing

"Requests with no manager go to the leasing lead, not to admin."

Two edits. First, add the role to the vocabulary in `config/pack.yaml`:

```diff
   owner: manager             # the client manager who owns the request
   admin: admin
+  leasing_lead: leasing lead
```

Second, edit `SKILL`, the `routing` block:

```diff
 routing:
-  no_owner: admin                    # a request with no manager: the note and the approvals go to admin
+  no_owner: leasing_lead             # a request with no manager: the note and the approvals go to the leasing lead
```

What changes: TR-105 has no manager, so its note and enquiries now go to the new role.

```
-[PROCESS] TR-105 EV-05: ... no manager, so the notes and approvals go to admin [rule: routing]
+[PROCESS] TR-105 EV-05: ... no manager, so the notes and approvals go to leasing lead [rule: routing]
-[QUEUED] TR-105 Q9: internal_note to admin (approver admin)
+[QUEUED] TR-105 Q9: internal_note to leasing lead (approver leasing lead)
```

Q10 and Q11 change the same way, and the summary stays at 16 items. The sign-off on those enquiries is still `routing.admin_signer` ("The Quokka Keys team"); change that value too if the client wants a different signature. A role name takes letters, digits and underscores, and a name that is not in the vocabulary is a config error.

## What needs code

None of the twelve. All were done by config edits and confirmed on a scratch copy.

A pack names its own fields and words, so the engine holds none of them. A date limit saved with a request (a "move in by" date) is compared with a listing's date as an ISO date. The internal note prints the fields that the pack's `display.note_line`, `note_listed` and `note_flagged` templates name.

The engine prints none of the first business's words, apart from the names of the parsers a source column may use (`vehicle`, `km`, `catalog_text`), which one doctor message can name. Every word that names the business's things comes from `config/pack.yaml` (the request, unit and counterparty words with their plurals, `sold: leased`, `condition_topics`, the note line templates and `labels`), so a hand-off reads `Listing: P-101 / property 12WATTLEST`, a stop reads "property 3MANGOCT and the agent added to do-not-contact", and the fake backend's draft text asks about "condition and lease terms". A test scans both rehearsal days, and a copy where a day-2 event closes a request before its reply, for the first business's words. The engine's own ids (a queue kind, a reply action, a count, a rule id, an attention flag) are shown as the pack's `labels` say, so the summaries above read `agent_enquiry`, the counts read `requests_searched`, and a gone item is tagged `[LEASED]`; the engine keeps the ids as its internal keys. A pack with a missing word, an unknown `{placeholder}` in a line template or a label for an id the engine does not know does not load, and the error names the file and the key. What is still the same for every business (the word "listing", the MCP server's tool names, parser names such as `km`, the ids in the machine files) is listed in the README under "What comes from the pack, and what does not".
