# Dashboard fixes — investigation and implementation plan

Status: **issues 1-7, 9 and 10 implemented 2026-12-13; issue 8 deferred**
Date: 2026-12-13
Behaviour source of truth today: `docs/railway-dashboard-implementation-spec.md`.
This document proposes changes to it; where it conflicts, the spec still wins until
this plan is approved and the spec is updated in the same change.

Scope: ten reported dashboard defects. No trading, planning, order-placement, retry,
notification-delivery, or persistence-semantics change is in scope. Every change below is
dashboard presentation, one authentication recovery path, and one history query window.
Issue 8 (duplicated run-result notes) is deferred and documented separately in
`docs/notes-issue.md`; the other nine issues are implemented.

---

## 1. Signing in after an idle logout returns `Request rejected.`

### What happens today (traced, then reproduced)

`POST /login` (`rebalancer/app/web/routes.py:308`) calls
`AuthenticationService.validate_anonymous_post` (`auth.py:106`), which:

1. reads the browser's session cookie and looks up the **anonymous** session row that
   `GET /login` created (`auth.py:47-61`);
2. requires the request to be same-origin;
3. compares the submitted `csrf_token` field with that session row's stored CSRF hash.

Any failure returns `None`, and the route answers `403 Request rejected.`
(`routes.py:132-133`). The login form's token is therefore only valid while the
*exact anonymous session row* that rendered the page still exists and is still the one
the cookie points at.

Three things invalidate that pairing, all of them ordinary:

- **The login page outlives its session.** Anonymous sessions are pruned on every
  request once `last_seen_at` is 30 minutes old (`auth.py:21`, `sqlite.py:1352`).
  A login page left open (which is exactly what happens after "I came back and found
  myself signed out") submits a token whose row is gone.
- **Any navigation to `/login` with an unknown cookie mints a new session.**
  `get_session(ensure=True)` (`auth.py:75-81`) creates a fresh anonymous session and
  overwrites the single browser cookie. Two page loads from the same stale cookie
  (two tabs, a re-navigation racing the Overview poller's redirect, a restored tab)
  each mint a session; the browser keeps the last cookie, while the tab the user is
  looking at holds the other session's token.
- **A restart clears all sessions** (`state.invalidate_sessions()` in `app/main.py`).

Reproduced with the dashboard test client against the real web app:

| scenario | result |
| --- | --- |
| expired session → `GET /` → `GET /login` → submit that page's token | `303` (works) |
| anonymous login page older than 30 minutes → submit its token | `403 Request rejected.` |
| two `GET /login` from one stale cookie, submit the visible (older) page | `403 Request rejected.` |

The user's recovery — "go back, refresh, submit again" — works because a refresh renders
a page whose token matches the cookie again; that is what makes the failure look
intermittent. A single-tab poll-driven redirect to `/login` renders a valid page, which is
why it does not fail every time. So the defect is deterministic for a stale page and the
"refresh fixes it" symptom follows directly from it.

### Proposed fix

**Approved by Faisal on 2026-12-13.**

`POST /login` keeps the same-origin check as a hard requirement and always succeeds in
authenticating when the credentials are correct and the browser page's token is stale:

- `validate_anonymous_post` requires `same_origin(request)`;
- if the presented session exists and the token matches → unchanged behaviour;
- if the session is unknown/expired, or the token belongs to a session the cookie no
  longer points at → obtain a fresh anonymous session (`get_session(ensure=True,
  rotate_csrf=True)`), log one debug line (`"stale sign-in page token; continuing"`,
  no token or cookie values), and continue to `login()`;
- cross-origin, or a request with no usable `Origin`/`Referer`, still returns `403`.

`login()` already rotates the session ID and re-sets the cookie
(`auth.py:150-163`), so the response is unchanged for the browser.

**Security consequence, stated plainly:** the CSRF field on the sign-in form stops
being a blocking control. What still blocks a forged sign-in is the same-origin check
plus the password (constant-time compare, 5-failures/15-minutes throttling). Login CSRF
— logging a victim's browser into an attacker's account — has no effect here because
there is exactly one identity (`admin`) and one password; an attacker who knows the
password does not need the victim's browser. Authenticated state-changing POSTs
(logout, account saves, imports, work submission, notification settings) keep the full
session-bound CSRF requirement and are untouched.

Why not simply mint a fresh token and ask the user to submit again: that trades one
rejected sign-in for another sign-in attempt, which is the reported complaint. Why not
make the login token a stable per-browser double-submit cookie: that is the stricter
alternative (it keeps a real token check and is also race-free) but adds a second
cookie and cookie-lifecycle code for a control that protects nothing here. Recorded as
the fallback if the reviewer prefers it. **This is question 1 at the end.**

### Edge cases and unintended effects

- Wrong password on a stale page: still `401` with "Invalid username or password." and
  still counts toward the throttle; the response now carries a fresh anonymous session.
- Missing dashboard password: unchanged — every login fails (`auth.py:139-148`).
- No cookie at all (cookies blocked): the fresh anonymous session is created and its
  cookie is sent on the `303`; if the browser refuses cookies the user still cannot stay
  signed in, as today.
- `_csrf_tokens` in-memory rotation makes every open login page's token stale after the
  recovery, which is harmless because a token is no longer required to be current. The
  map is pruned together with the session rows (`prune_sessions` returns the deleted
  hashes), so an unauthenticated client cannot grow it without bound.
- A signed-in browser re-posting the form with a wrong password or a stale token keeps
  its session's CSRF token: an authenticated context is returned unchanged, so other open
  pages do not start failing with `Request rejected.`
- Nothing else calls `validate_anonymous_post`, so no other POST loosens.

### Tests

- New: anonymous login page expired in the database → submit its token → `303`,
  authenticated cookie, one authenticated session row.
- New: two page loads from one unknown cookie, submit the older page's token → `303`
  (regression test for the race).
- Update `tests/test_web.py:311` `test_login_rotates_session_and_invalid_csrf_or_origin_changes_nothing`:
  a "bad" token with a valid session now succeeds (rename and split into
  "stale token is a recoverable expired page" + "cross-origin post is rejected and
  creates no session"). The cross-origin assertion must keep `403` and must assert no
  new authenticated session row exists.
- New: cross-origin `POST /login` from a cookie-less client → `403`, no `Set-Cookie`,
  no session row.
- New: six wrong passwords submitted from an expired page → `401` ×5, then `429`, proving
  the recovery does not bypass throttling.
- Keep `tests/test_web_acceptance.py:2703` logout/expiry/restart expectations unchanged.

### Documentation

- Spec §10.1 line 465 ("Every state-changing request, including login ... requires a
  session-bound CSRF token") → state the login exception and its reason.
- Spec §9.1 login row (line 361) → note the recovery.

---

## 2. Readiness: remove "Delivery has not been verified."

One literal in `rebalancer/app/application.py:287-289`:
`"Notifications are configured. Delivery has not been verified."` →
`"Notifications are configured."`

The badge (`Configured`, success tone) and the Settings link are unchanged; the
Notifications page still explains that saving makes no external call (spec §9.3,
lines 422-437). No test or document contains the removed sentence.

Edge case: a delivery that actually fails is not communicated anywhere today, so this is
copy-only and hides nothing that was previously shown elsewhere.

---

## 3. Accounts → Import / Export: explain why Import is missing

`accounts.html:108-120` renders either Export (accounts exist) or the import form. In the
Export branch, add one line before the export copy:

> `Import is not available because you have existing accounts.`

Rendered as `<p class="muted small">`, same styling as the surrounding help text.
Only shown when the panel is visible and `stored_account_ids` is non-empty — i.e. exactly
the case where the import capability is withheld. `POST /accounts/import` already
refuses when accounts exist? It does not: it validates via `application.import_accounts`
→ `AccountManager.import_yaml`. The panel is the only gate. Not changing that (out of
scope), noted as an observation.

Tests: extend the existing accounts-page acceptance coverage to assert the sentence is
present with stored accounts and absent on an empty installation (the import form is
present instead). Docs: spec §"Keep YAML parsing…" (line ~496) and README line 92
mention "Export instead of Import"; add the sentence.

---

## 4. Overview → Recent Runs: column order, links, strategy line

Current row (`status.html:64-73`): `Account | Requested | Type | Status | Outcome`, the
Account cell links to `/runs/{id}`, and the date is plain text.

Change to:

| Requested | Account | Type | Status | Outcome |
| --- | --- | --- | --- | --- |
| `<time>` linked to `/runs/{run_id}` | Account number linked to `/accounts/{account_id}/view`, with the run's strategy display name beneath in smaller type (`<span class="table-secondary">`) | as today | as today | as today |

Why the strategy comes from the run, not the account: it is the strategy the run actually
executed, and retained runs keep executing after an account is re-assigned or removed.

Account link availability must match the account page's own rule
(`routes.py:645-648`: account exists **and** is in the current trading mode). Implement by
replacing `DashboardStatus.recent_runs: tuple[StoredRun, ...]` with a small typed view
model:

```python
class RecentRunRow(BaseModel):
    run: StoredRun
    account_available: bool
```

built in `RebalancerApplication.status()` from `state.list_runs(limit=10)` and the
current-mode account set. Removed accounts and other-mode accounts render as plain text,
like the run detail page does today.

Edge cases: no recent runs → existing empty state unchanged; a configured account with a
run from the other trading mode → plain text (no dead link); the caption stays
"Ten most recent runs"; `Type`, `Status`, `Outcome` semantics unchanged.

Tests: new assertions in `tests/test_web_acceptance.py` for column order
(`Requested` first), the date linking to `/runs/`, the account linking to
`/accounts/{id}/view` with the strategy name in a `table-secondary` span, and the
no-link cases for a removed account and another-mode account.

Docs: spec §9.4 route line 363 and the Overview paragraph; README line 92.

---

## 5. Run results → Run facts → Account link

`run_detail.html:65` links the account number to `/accounts#account-{{ id }}` (an anchor
on the Accounts page). Repoint it to `/accounts/{{ view.account_id }}/view`, keeping the
existing rule that removed accounts and other-mode accounts render as plain text
(`routes.py:982-990`). Rename the template flag `account_card_available` →
`account_page_available` so the name stops implying a card anchor. The
`id="account-…"` anchors on `accounts.html` stay (harmless, still valid deep links).

Tests: `tests/test_web_acceptance.py:1763`, `1786`, `1797` assert the old anchor; update
them to the account page URL and to the new plain-text assertions. Docs: spec line 439
("The Account number links to its card").

---

## 6. Run results: allocations before Sells and Buys

New section between the Run facts panel and the Sells/Buys grid, showing exactly three
things: **Strategy allocations**, **Optimized allocations**, **Estimated remaining cash**.

Data already stored on `RunRecord` (`rebalancer/app/results.py:162-194`):

| label | source | format |
| --- | --- | --- |
| Strategy allocations | `record.raw_weights` (validated, normalised strategy weights, before scaling and replacement sets) | per-symbol percentage, two decimals (`25.00%`) |
| Optimized allocations | `record.targets` (final target weights actually used for order planning, after scaling and replacement sets) | same |
| Estimated remaining cash | `record.estimated_cash_remaining`, falling back to `run.estimated_cash_remaining` | `$1,234.56` |

Presentation additions in `run_detail_presentation.py`:

```python
class AllocationView(_ViewModel): symbol: str; weight: str
class AllocationsView(_ViewModel):
    strategy: Optional[tuple[AllocationView, ...]] = None
    optimized: Optional[tuple[AllocationView, ...]] = None
    estimated_cash_remaining: Optional[str] = None
```

with `RunDetailView.allocations`. Symbols are ordered alphabetically in both lists so the
two can be compared row by row (weights are fractions; `f"{weight:.2%}"`).

When does the section render?

- Both allocations present, cash absent (e.g. run failed during pricing) → two tables,
  cash shown as `Not recorded` (consistent with the page's existing "label unknowns"
  rule, spec line 439).
- `raw_weights`/`targets` absent (`None`, failed before target validation) → `Not
  recorded` for that block; if all three are absent, omit the whole section. A recorded
  empty mapping (`{}`, the valid "hold nothing" strategy) is not missing data: it renders
  `No allocations.` and keeps the section. Details still carries "Raw strategy
  allocations" for invalid input.
- Preview runs get the section too: they plan exactly the same way live runs do.

`raw_allocations` (the literal API payload) is **not** used as a fallback for the strategy
list: it may contain non-numeric or duplicate weights that were rejected, and showing
them as allocations would present invalid input as a plan. Details already exposes it.

Markup/CSS: one `panel` whose body is a new `.allocation-grid` (two allocation tables and
the cash figure), stacking to one column at the existing 52rem breakpoint; the tables
reuse the compact table typography, the cash value uses the metric value style. No new
JavaScript.

Tests: presentation tests for the view model (percent/money formatting, alphabetical
order, missing versus recorded-empty, preview runs); acceptance tests asserting the
section appears before the `Sells` panel, contains the three labels, renders
`No allocations.` for a recorded empty strategy, and is absent when nothing was recorded.

**Confirmed by Faisal on 2026-12-13:** "optimized allocations" means the planned target
weights used for order planning, not achieved post-trade weights (which are not recorded
anywhere). No new stored field is needed.

---

## 7. Run results: drop redundant order-status lines

`SellActivityView.evidence_lines` (`run_detail_presentation.py:229-241`) emits
`Application status FILLED · Broker status Filled`; `BuyActivityView.evidence_lines`
(`:253-259`) emits `Broker status Filled`.

Rule: hide the status line when it carries no information —

- sell: hide when the application status and the broker status both normalise to
  `filled`; show the line whenever either differs (a disagreement is exactly the
  evidence a user must see);
- buy: hide when the broker status normalises to `filled`; show otherwise (`Submitted`,
  `Inactive`, error codes).

Comparison is case-insensitive on the stripped stored string (`order.status` is written
as `FILLED`; broker text arrives as `Filled`). `broker_error` stays its own line. Nothing
about what is stored or logged changes — this is a display filter in the view model, and
the worker log lines that record statuses are untouched.

Tests: presentation test for the filled/not-filled matrix on both order types; the
acceptance test at `tests/test_web_acceptance.py:1799` keeps asserting
"Broker status Submitted" for an accepted-but-not-filled buy and gains an assertion that
a filled sell shows no status line.

---

## 8. Run results → Notes: deferred

Faisal deferred this issue on 2026-12-13; it needs a focused change of its own and is not
part of this implementation. The issue itself — the duplicated and inconsistently worded
notes, where each sentence comes from, and the measured inventory — is recorded without a
proposed fix in `docs/notes-issue.md`.

What was implemented here, and is not the notes issue: the redundant
`Application status FILLED · Broker status Filled` / `Broker status Filled` lines were
removed from the order rows (§7), and run-page copy now says "broker" instead of "IBKR"
(`docs/notes-issue.md` §6).

## 9. Run results → Details: JSON in `<code>`

`_investigation` (`run_detail_presentation.py:686-762`) builds `InvestigationItemView`
values, some of which are `_json(...)` blobs (raw strategy allocations, initial
positions, raw/scaled weights, targets, trimmed symbols, recorded prices).

Add `is_json: bool = False` to `InvestigationItemView`, set it for every `_json(...)`
item, and render:

```jinja
<dd>{% if item.is_json %}<code>{{ item.value }}</code>{% else %}{{ item.value }}{% endif %}</dd>
```

CSS: one rule for `code` inside `.detail-grid` — monospace stack, 0.8rem, subtle surface
background, small radius, `overflow-wrap: anywhere`, and normal weight (the surrounding
`dd` is 600). No behaviour change, and values stay server-rendered and escaped.

Edge cases: the strings can be long (prices); wrapping plus `anywhere` keeps the grid
from overflowing, and the panel is already inside a `<details>` block.

Tests: presentation test asserting `is_json` is true for JSON items and false for
"Execution stage"/"Final broker evidence"; acceptance test asserting `<code>` appears
around a recorded price/weights value and not around the execution stage.

---

## 10. Account details: history window anchored on the newest record

`RebalancerApplication.account_history_preview` (`application.py:506-549`) filters both
lists to `now - 7 days`:

```python
cutoff = utc_now_text(datetime.now(timezone.utc) - timedelta(days=RECENT_HISTORY_DAYS))
```

so a dormant account's last activity (your 2026-11-01 example) is filtered out and the
card claims "No activity in the last seven days", while `/activity` and `/runs` still
show it. Retention is 365 days; nothing is deleted.

Change the anchor from *now* to *the newest retained record in that list*:

1. fetch `HISTORY_PREVIEW_LIMIT + 1` rows (unchanged queries, `newest_first` for work
   items);
2. `anchor` = the first row's ordering timestamp (`finished_at or started_at or
   created_at` for activity, matching the query's own ordering; `requested_at` for runs);
3. `cutoff = anchor - RECENT_HISTORY_DAYS`;
4. show the first `HISTORY_PREVIEW_LIMIT` rows at or after `cutoff`;
5. `more_*` stays `fetched > HISTORY_PREVIEW_LIMIT` **or** `has_work_items_before` /
   `has_runs_before(cutoff)` using the anchored cutoff.

Result: up to seven days of history ending at the newest record, at most ten rows, with
`View more` still leading to the full 50-per-page history. The newest record is always
inside the window (the cutoff is seven days before it), so the two
"No activity/No Runs in the last seven days" empty states become unreachable and are
removed from `account_view.html:84-93, 119-127`; the remaining empty states ("No activity
yet", "No Runs yet", enabled/disabled variants) stay.

The anchored cut must not be applied to the paged routes — they read all retained rows
(`application.py:551-573`) and already page correctly.

Edge cases: no records at all → empty state as today; a burst of >10 records inside the
window → ten shown, `View more` (as today); a single old record → shown, no `View more`;
records newer than the anchor cannot exist (the anchor *is* the newest); the anchor uses
the query's ordering field, and every terminal row has `finished_at` set, so ordering and
filtering cannot disagree with what the row displays.

Tests: rewrite `test_activity_preview_window_excludes_older_records`
(`tests/test_web_acceptance.py:1350`) into "preview includes the newest retained records
regardless of age"; update `test_account_view_caps_the_window_and_labels_time` (`:1424`,
the 10-day-old run must now be visible, no "No Runs in the last seven days" text); add a
case with one record 60 days old plus one two days old, asserting only the two-day-old
record appears, that it is the anchor of the window, and that `View more` is shown.

Docs: spec lines 384 and 420, `docs/architecture.md:29`, `README.md:92` — replace "the ten
newest records from the last seven days" with "the ten newest retained records spanning at
most seven days back from the newest one".

---

## 11. Files

| file | change |
| --- | --- |
| `rebalancer/app/web/auth.py` | login recovery path (`validate_anonymous_post`); pruned sessions dropped from the CSRF map |
| `rebalancer/app/web/routes.py` | run-detail account link and back link use the shared availability rule |
| `rebalancer/app/state/sqlite.py` | `prune_sessions` returns the deleted session hashes |
| `rebalancer/app/application.py` | notifications copy; `RecentRunRow`; anchored history window |
| `rebalancer/app/run_detail_presentation.py` | allocations view, status-line filter, `is_json`, broker wording |
| `rebalancer/app/web/templates/run_detail.html` | account link, allocations section, `<code>` for JSON |
| `rebalancer/app/web/templates/status.html` | Recent Runs columns, links, strategy line |
| `rebalancer/app/web/templates/accounts.html` | import-unavailable sentence |
| `rebalancer/app/web/templates/account_view.html` | remove unreachable empty states |
| `rebalancer/app/web/static/dashboard.css` | `.allocation-grid`, `code` in detail grids |
| `tests/test_web.py`, `tests/test_web_acceptance.py`, `tests/test_presentation.py` | as listed per issue; run-detail presentation tests updated for allocations, status-line filtering, JSON rendering and broker wording |
| `docs/railway-dashboard-implementation-spec.md`, `docs/architecture.md`, `README.md`, `CHANGELOG.md` | wording and behaviour updates above |

## 12. Verification

1. `PYTHONPATH="rebalancer:$(ls -d packages/*/src | paste -sd:)" python -m pytest -q
   --capture=sys tests` (baseline on `develop` before this change: 505 passed, 98 s).
2. `./tools/validate.sh` — suite, `docker compose config`, production-image smoke test.
3. Manual/browser QA on a local instance: idle-logout → sign in once; Overview table
   ordering and links; run detail with a preview that has allocations, a recorded-empty
   strategy, and a failed run without them; run detail for a failed, an interrupted and a
   running run; account page for a dormant account; Import/Export panel with accounts
   present.
4. No Gateway, broker, or notification connection is required or used.

## 13. Decisions and open questions

Resolved 2026-12-13:

1. **Sign-in:** approved — a stale sign-in page no longer blocks a correct password; the
   same-origin check stays mandatory. (§1)
2. **"Optimized allocations":** the planned target weights, after scaling and replacement
   sets. (§6)

3. **Notes:** deferred on 2026-12-13. Recorded as an issue, without a proposed fix, in
   `docs/notes-issue.md`.

---
