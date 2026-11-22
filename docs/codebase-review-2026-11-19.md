# FairNest implementation review — 19 November 2026

## Remediation — 20 November 2026

The 20 reviewed bug items have been addressed. Original findings below are retained as review history; this table supersedes their earlier status and verification notes.

| Item | Resolution |
|---|---|
| 1. Account status scope | Enable/disable/unlock require full target hostel scope; privileged accounts protected; scope denials audited. |
| 2. Role overwrite | Target hierarchy and existing grant scopes checked, old grants superseded, revoked grants idempotent. Role/status mutations share a transactional RBAC lock, including last-super-admin count-and-change checks. A real concurrent-demotion regression preserves one active super admin. |
| 3. Stale group applications | Transactional membership changes invalidate submissions. Window closure also rejects mismatched legacy member snapshots. |
| 4. Partial expiry | Expiry, inventory release, application outcome, audit, and notifications commit together. Periodic cascade scans recover work after an interrupted release. Failure rollback/retry is tested. |
| 5. Unresolved final holds | Finalization resolves holds before closing and releasing inventory locks. Acceptance checks cycle/deadline; settlement rejects holds in both active and closed cycles. |
| 6. Late manual assignment | Active-cycle/deadline checks run before and inside assignment transactions; holding requires live inventory. |
| 7. Reset delivery | Complete expiring links enter a leased SMTP outbox with retry/backoff. Successful/expired events clear token payloads. Reset consumption is transactional. |
| 8. Lost activation tokens | Every import gets an email event and returned activation token. Super admins can download all links or reissue an activation through the UI/API. Tested beyond the old 20-token cutoff. |
| 9. Cross-account cache | Logout/account changes cancel and clear private queries; session generations prevent old responses restoring prior state. Frontend regressions cover in-flight requests. |
| 10. Simulator hostel leakage | Explicit eligible hostel IDs constrain ranked choices and fallback. Minimal and 30-seed generated regressions pass. |
| 11. Live decay | Ledger-backed carry-over runs on release opening after prior settlement. Overlapping releases cannot fade the same settled outcome twice. First participation has no settled history to decay. |
| 12. Lost preference updates | Database updates include the expected version; transactions serialize group/application changes. Concurrent edits produce one success and one conflict. |
| 13. Poll-dependent deadline | Writes validate server time and serialize with closure through a cycle revision write. |
| 14. Stranded claims | Open/allocation claims commit with their resulting state. Old claims older than five minutes recover in the worker. Schedule/edit/reopen/cancel changes are transactional. |
| 15. Refresh race | Rotation/successor creation/replay revocation are transactional. Replay errors follow committed family revocation. Bootstrap/interceptor calls share a refresh promise. |
| 16. Incomplete verification | Persisted application/room/policy snapshots support frozen replay. Input hashing covers room descriptors and policy; current-input or stored-snapshot tampering fails verification. Legacy hashes remain supported. |
| 17. Validation | Shared release validation checks enums, credit bounds, positive freeze duration, timestamps, and minimum windows. Missing draft times default to a bounded 24-hour opening. Invalid resource IDs return 404. |
| 18. Scoped reads/audits | Application reads, role/account lists, audit JSON/CSV, and credit histograms enforce hostel scope. Audit filtering precedes pagination. Denied scope requests are audited. |
| 19. Membership races | Retryable group transactions serialize on the cycle; concurrent invitations cannot overfill groups. Membership queries exclude inactive history. |
| 20. Confirmation metric | The denominator counts every offer, including unsuccessful cascade offers; a deterministic regression checks this. |

Request timing middleware is now registered; `python -m simulator.experiments --all` works; frontend session tests run in CI.

Validation uses a temporary local MongoDB replica set on port 27119, separate from application data. SMTP tests use a fake sender; no real emails were sent. Final check results are recorded below after verification.

### Final verification

- Backend: `python -m pytest -q --tb=short` — **170 passed**, including real MongoDB transactions and the new review regressions.
- Concurrency: competing room holds increased from 20 to **200**; exactly one wins. The three concurrency tests passed again after this change.
- Simulator: `python -m pytest tests -q` — **9 passed**, including hostel isolation and the corrected confirmation denominator.
- Frontend: `npm test` — **3 passed**; `npm run lint` and `npm run build` passed.
- Changed backend Python files pass Ruff and Black checks; `git diff --check` passes.
- Simulator CLI smoke check: `python -m simulator.experiments --all --cycles 1 --seeds 1 --no-plots --out /private/tmp/fairnest-review-simulation` generated CSV and summary JSON for all eight configured runs. This is a smoke check, not the planned statistical evaluation.

The remaining plan deliverables are separate: experiment sweeps/95% confidence intervals and analysis, measured load/NFR evidence, and HA/failover/restore exercises still need completion. This remediation does not claim those evaluation deliverables are finished.

## Subsequent evaluation

The full evaluation is now recorded in [the simulation report](06-simulation-report.md) and [the system/NFR report](05-test-report.md): 1,380 seeded runs, three-node elections and restart recovery, actual backup/restore, and 5,000-student/1,500-room checks. The simulator suite now has 18 passing tests; the last complete live backend run passed 178. Later in-process telemetry/unit checks pass, but two newly added live operational tests remain unrun following a declined permission request. Burst and concurrent-accept latency targets remain unmet; the reports preserve those failures. SMTP provider setup, Docker runtime validation, and human usability validation are not claimed complete.

## Scope and evidence

Reviewed the implementation plan against the backend API/service/repository/worker paths, allocator and fairness engine, frontend routes/auth/API usage, simulator, test inventory, deployment configuration, CI, and project documentation. This is a source review with limited local execution, not an end-to-end certification. Findings describing races or interrupted processes are inferred from the code and still need replica-set regression tests.

The original plan includes payments. `docs/adr/0005-zero-payment-group-consent-model.md` explicitly supersedes that part with unanimous group acceptance. Payments are therefore an intentional scope change, not missing work, unless the original course specification still requires them.

No application source was changed by this review.

## High-priority bugs

### 1. Account-management endpoints bypass hostel scope

**Status:** Fixed on 19 November 2026. Enable/disable/unlock share an account-management guard: ADMIN may manage only STUDENT/WARDEN accounts whose complete hostel scope they manage; privileged/unassigned accounts require SUPER_ADMIN. Hostel-scope denials are audited with request ID and IP. The existing last-super-admin disable protection remains. Validation: 52 new HTTP regression cases with mocked repositories plus 28 existing unit tests passed; no live MongoDB integration run (Docker unavailable).

**Source:** `backend/app/api/routes/admin.py:211–242`.

`enable_user`, `disable_user`, and `unlock_user` check the caller's ADMIN role but do not check the target's hostel or sufficient role hierarchy. An admin of hostel A can disable a student/admin in B by ID. Enable/unlock can also target a SUPER_ADMIN, unlike disable's explicit SUPER_ADMIN protection. This violates the central hostel isolation requirement.

**Fix:** Centralize target-account authorization and hierarchy checks, including audited scope denials, and test every status action across hostels and roles.

### 2. Role grants can overwrite a more privileged account

**Status:** Fixed on 19 November 2026 for the reviewed authorization paths. ADMIN grants now reject privileged target accounts, privileged reserved grants, and existing wardens/grants outside their complete managed scope. Grant and revoke paths check the target's current SUPER_ADMIN role before demotion and reject demoting the last active SUPER_ADMIN. Validation: 38 new HTTP regression cases with mocked persistence; 118 tests passed including the first fix and existing unit tests. Live MongoDB concurrency/transaction behavior remains unverified; the existing count-based last-super-admin protection is not a transactional concurrency guarantee.

**Source:** `backend/app/services/user_service.py:153–234`.

An ADMIN is allowed to grant WARDEN within their own hostel. The service subsequently overwrites any existing target user's `role` and `managed_hostel_ids` without checking the target's current role. This lets an ADMIN demote another ADMIN or even the last SUPER_ADMIN to WARDEN. The last-super-admin protection in disable/revoke does not protect this path.

**Fix:** Enforce target hierarchy, protect the final super admin on every role mutation, and reconcile previous grants when replacing a single-role account.

### 3. Group membership changes leave submitted applications stale

**Source:** `backend/app/services/group_service.py:52–112`, `133–174`, `178–200`; `backend/app/services/allocation_service.py:256–294`.

Inviting, accepting, or removing a member updates the group/memberships without invalidating or synchronizing its existing SUBMITTED application. Example: submit a pair, remove one member, and let the window close without resubmitting. Allocation uses the application's old `group_size=2`, but builds acceptance members from the current membership collection. One student can then confirm the double room. Settlement still uses the old `member_ids`, potentially changing credits for someone who left or joined another group. Adding a pending invite can likewise leave an application eligible for allocation despite an incomplete group.

**Fix:** Atomically invalidate submission whenever membership changes; require resubmission and validate accepted members/group size at close and allocation.

### 4. Hold expiry is not transactional or recoverable

**Source:** `backend/app/worker.py:23–79`.

The worker marks an allotment EXPIRED first, then separately releases inventory, forfeits the application, notifies members, and runs cascade. A process crash or DB failure after the first write leaves a HELD room attached to an inactive allotment. Future expiry scans only select HELD allotments, so they will not repair that room. The invariant job reports inconsistencies but does not repair them.

**Fix:** Commit expiry, inventory release, application outcome, and a durable cascade event together. Retry event delivery after restart.

### 5. Final deadline can close and settle a cycle with unresolved holds

**Source:** `backend/app/worker.py:205–247`; `backend/app/services/allotment_service.py:681–714`.

The final-deadline branch closes a cycle regardless of remaining HELD inventory and clears `is_live`. Settlement checks for active holds only when the initial cycle status is ALLOTMENT_ACTIVE, so the resulting CLOSED cycle bypasses the guard. `accept_allotment` also has no cycle-state check: a hold whose individual expiry is later can confirm after settlement. Those credits were not settled correctly, and the room lock has already been released for another release.

**Fix:** Resolve outstanding holds atomically at the final deadline, reject acceptance after finalization, and enforce the no-HELD invariant for both CLOSED and ALLOTMENT_ACTIVE settlement.

### 6. Manual assignment accepts closed, settled, or cancelled cycles

**Source:** `backend/app/services/allotment_service.py:371–474`.

The service checks that the cycle exists but never checks its status/deadline. An UNALLOTTED application in a SETTLED cycle with AVAILABLE inventory can receive a new HELD allotment. Inventory holding does not require `is_live=True`. This reopens finalized outcomes without a corresponding lifecycle or credit transition.

**Fix:** Restrict manual assignment to an active allotment phase and recheck cycle/application state inside the transaction.

### 7. Password reset cannot deliver a usable reset link

**Source:** `backend/app/services/auth_service.py:247–272`; `backend/app/worker.py:276–301`.

Forgot-password stores only the token hash on the user and only the first eight token characters in the outbox. The complete token required by reset is lost. There is also no email/outbox-dispatch job in the worker. The HTTP response claims a reset link was sent, but the user cannot complete this flow.

**Fix:** Implement a deliverable reset-link payload and SMTP/outbox dispatcher with retry/backoff and appropriate secret handling.

### 8. Bulk import discards most activation tokens

**Source:** `backend/app/services/user_service.py:115–149`.

Every new user receives a hashed activation token, but only the first 20 raw tokens are returned; no activation email is queued. Importing the planned 300 students leaves the remaining 280 without a usable activation path. Re-import updates existing users without reissuing tokens.

**Fix:** Deliver activation links to every new account and add a controlled resend flow. The UI also needs an administrator-facing delivery/export workflow if email is intentionally unavailable.

### 9. React Query data survives account changes

**Source:** `frontend/src/auth/AuthContext.jsx:17–22`; `frontend/src/main.jsx:9`; student/account query keys.

The QueryClient persists across logout/login, while `clearSession` only clears auth state. Keys such as `my-credits`, `my-allotment`, `sessions`, `notifications`, and `cycles` do not include the user ID. On a shared browser, the next account can receive cached information from the previous account, including during the 30-second freshness period.

**Fix:** Cancel and clear private queries on logout/session changes, and partition account-specific query keys by identity.

### 10. Simulator can allocate across hostel and gender boundaries

**Source:** `simulator/simulator/generators.py:168–208`; `backend/app/allocator/core.py:174–198`.

The simulator generates empty preferences when no rooms fit in a group's hostel, but can still set ANY_ELIGIBLE. The shared fallback infers hostel restrictions exclusively from choices; with none, every hostel is eligible. Unlike the application, the simulator combines rooms from multiple hostels in a single allocation call.

**Reproduced:** With 200 students, 100 beds, group probability 0.4, max group size 4, and seed 2, generated group `g0104` from `H_M2` received a room in `H_F1`; `g0056` crossed from `H_F2` to `H_F1`. A minimal one-male-group/one-female-hostel-room case also returned the female-hostel room.

**Fix:** Carry explicit eligible hostel IDs in allocator inputs or run the simulator per hostel, and reject applications that the live application would reject. Add scope assertions to every simulated cycle.

## Additional correctness and implementation gaps

### 11. Credit decay is implemented only in the simulator

`backend/app/allocator/core.py:359` defines `apply_carry_over`; `simulator/simulator/engine.py` invokes it between cycles. The live backend services/worker never apply it. The plan's §9.6 and ADR-0004 describe inter-cycle damping, so the app and simulator model different credit histories.

Implement one idempotent, ledger-backed carry-over event per applicable student/cycle, with a defined rule for overlapping releases.

### 12. Application version checking is not atomic

`backend/app/services/group_service.py:367–379` compares a previously read version and then writes through `backend/app/repositories/core_repos.py:112`, whose update predicate contains only `_id`. Two requests with the same version can both pass and overwrite each other. Put the expected version in the database update predicate and return VERSION_CONFLICT on no match.

### 13. Application deadlines depend entirely on worker polling

`backend/app/services/group_service.py:480–490` checks only cycle status, not `apply_close_at`. After the published deadline, users can still submit/edit until the 30-second worker poll runs, or indefinitely if it is down. The status check and application write are also separate, allowing a request to race the closing transaction. Enforce the time window at the write boundary and coordinate submissions with cycle closure.

### 14. Interrupted lifecycle claims can stay stuck forever

`backend/app/services/allocation_service.py:224–227` writes ALLOCATING before the commit transaction. `backend/app/worker.py:145` similarly claims scheduled openings as APPLICATIONS_OPEN_PENDING. Exceptions are handled, but process termination never executes those handlers. No lease/reconciliation job resumes these states; normal allocate/open endpoints reject them. Add recoverable claims or durable jobs and restart tests.

### 15. Refresh rotation is a read-then-write race

`backend/app/services/auth_service.py:129–166` reads an unrevoked token, revokes it, and inserts a successor without an atomic claim/transaction. Two concurrent requests can both observe it as unrevoked and create two successors. The frontend mount refresh is also independent of the interceptor's refresh promise. Make rotation atomic and test concurrent refresh, including multiple browser tabs.

### 16. Verification uses mutable data and incomplete input hashing

`backend/app/services/allocation_service.py:48–86`, `90–174`, `428–479` hash applications and free room IDs but omit room descriptors and allocation policy. Verification rebuilds inputs from current room documents/inventory/cycle policy instead of an immutable run snapshot. Renaming a room can change FLOOR/fallback replay; altering an omitted input that does not change winners can still pass verification. Persist and hash the full canonical input snapshot, including room ordering metadata and policy.

### 17. Cycle/request validation can be bypassed

Cycle creation/update routes accept plain dictionaries. `create_cycle`, `update_cycle_impl`, and `open_cycle_impl` do not enforce the scheduling endpoint's minimum window rules, ordered timestamps, positive bounded freeze hours, or policy enums/bounds. A draft can open with no closing time or an invalid policy. Invalid ObjectId strings in most repositories raise uncaught errors and become HTTP 500. Use validated request models consistently and validate again before opening.

### 18. Scope leaks remain in read APIs and audit enforcement

`backend/app/api/routes/admin.py:122` lists all role grants for any ADMIN. `get_application` in `backend/app/api/routes/groups.py:200` checks membership only for students and never checks staff hostel scope. Audit JSON and CSV endpoints likewise omit scope filtering. The fairness report's credit distribution loads every credit account even for a scoped caller. `audit_scope_violation` exists but is not called by the guards. Scope reads consistently and implement the plan's audited denials.

### 19. Invite/group writes are not atomic

`create_group`, `invite_member`, and `accept_invite` perform related writes separately. Concurrent invitations can bypass the four-slot check; concurrent accepted membership conflicts can raise unhandled duplicate-key errors after other invites were already declined. Reinvites create new membership documents, while `find_membership_by_user_group` uses an unsorted `find_one`, which can return an older LEFT/DECLINED record. Group member lists are capped at ten records, including history. Use transactional membership changes and unambiguous current-membership queries.

### 20. Simulator confirmation rate omits unsuccessful cascade offers

`simulator/simulator/engine.py:248` divides confirmations by initial offers plus **successful** cascade confirmations. Failed cascade offers are absent from the denominator, inflating the acceptance statistic. Count all offers if this metric is intended as the fraction of offers confirmed, and define room/student utilization separately.

## Remaining work against the implementation plan

| Phase | What exists | What remains |
|---|---|---|
| 1: Foundation | FastAPI, React, Mongo replica-set Compose, CI | Validate clean setup and startup recovery; align dependency/runtime tooling |
| 2: Auth and RBAC | Activation, login, refresh, sessions, role grants, hostel scope helpers | Fix authorization/role hierarchy, token delivery, refresh races, and account cache isolation |
| 3: Rooms and releases | Comma-list preview, rooms/floors, schedule/open/extend/reopen/cancel | Uniform input validation, robust lifecycle claims, complete scoped audit behavior; preview currently returns room numbers without overridden capacities |
| 4: Groups and applications | Invitations, solo/group applications, ranked rooms/floors, submit/withdraw | Membership/application consistency, atomic versions/group changes, deadline enforcement |
| 5: Allocation | Shared deterministic weighted allocator, tiers, preview/run, seed reveal and verification | Immutable full input snapshots, crash recovery, rollback/concurrent lifecycle regression coverage |
| 6: Confirmation and credits | Unanimous acceptance, decline, revoke, cascade, expiry/grace, settlement, in-app notifications | Transactional expiry and durable cascade retry, final deadline handling, manual assignment guards, live carry-over; worker has no automatic settlement job |
| 7: Simulator and evaluation | Shared allocator, five policy variants, eight named runs, CSV/JSON/plots, determinism tests | Fix hostel violations and metric denominator; implement the actual plan's experiment sweeps, confidence intervals, app-vs-real-DB cross-check, full invariant checks and interpretation report |
| 8: Hardening and evidence | CI, security headers, health probes, structured logging infrastructure, docs | Load scripts and recorded p50/p95/p99 results, complete T1–T27 evidence, frontend workflow tests, failure/restart/restore tests, measured NFR table and final test/simulation reports |

The simulator's S1–S8 labels are not equivalent to plan §17.4: it mostly names policy comparisons, while the plan requires group-share sweeps, room popularity/Zipf skew, confirmation-rate sweeps, a 50-cycle long run, parameter sensitivity, gaming, and room-size/fill-rule experiments. `skewed.yaml` changes initial credits, not popularity. Preference generation currently shuffles uniformly; no Zipf generator is present. CSVs/plots are supported, but no committed quantitative result/analysis report was found.

The advertised `python -m simulator.experiments --all` has no CLI entry point in that module. `python -m simulator.run ...` is the implemented entry point. Update the plan or implement the promised command.

The concurrency test uses 20 competing room holds, not the plan's 200. Existing integration/security tests cover useful flows, but they do not establish all T1–T27 acceptance conditions. In particular, the scoped-account, membership-edit, interrupted expiry/claim, concurrent refresh/version, and live carry-over cases above need coverage.

`TimingMiddleware` is defined but never registered in `main.py`, so the described per-request timing logs are absent. `/metrics`, HA Compose, load/chaos scripts and measured failover evidence were not found. The plan marks some monitoring/HA items optional; distinguish these from mandatory correctness and measured test evidence.

## Checks performed

- Parsed all 97 backend/simulator Python files with Python's AST parser: passed.
- Directly invoked 10 allocator, 5 fairness, and 6 simulator test functions: 21 passed. These executions bypassed pytest collection/fixtures; they are not a full test-suite run.
- Reproduced the simulator scope violation with both a minimal input and default-sized generated input at seed 2.
- Attempted `python3 -m pytest backend/tests/unit -q`: unavailable because the host Python has no pytest installed.
- Attempted Docker status: the Docker daemon is not running, so replica-set integration/concurrency tests were not executed.
- Frontend dependencies are absent (`frontend/node_modules` does not exist); frontend build/lint/browser flows were not executed.

## Recommended order

1. Close account/role authorization holes and account cache leakage.
2. Fix submitted group consistency, expiry/finalization, and post-settlement mutation.
3. Finish activation/reset delivery and live credit carry-over.
4. Add atomic version/token/lifecycle behavior and restart recovery.
5. Correct simulator scope/metrics and complete evaluation experiments.
6. Run real replica-set, frontend, concurrency, load and recovery checks; publish measured evidence and reconcile the plan/docs.
