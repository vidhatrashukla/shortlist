# Install and run

This is a portable skill folder. Copy the whole package to your agent's skill directory, or tell any coding agent to read its `SKILL.md`. It has no dependency on the original user's personal skills, company systems or model provider.

Keep the skill read-only during applications. Use a **different writable workspace per person**. SQLite `state.sqlite` is authoritative; JSON and Markdown are imports/exports, not a second writable database. Back up the whole workspace with the application idle. It contains sensitive data and is not encrypted by this package. Credentials belong in the browser/host secret store, never the bank.

## Reference container

The container image and Python dependencies are pinned. Build from this directory:

```sh
docker build -f runtime/Dockerfile -t shortlist:0.1 .
docker run --rm --network none shortlist:0.1 test
```

Mount only the intended workspace, not your home, credentials or Docker socket:

```sh
mkdir -p /absolute/private-workspace
docker run --rm --network none -v /absolute/private-workspace:/workspace shortlist:0.1 job --workspace /workspace init
```

The container runs as an unprivileged user. Ensure the mounted workspace is writable by UID 1000 (or set `--user` to a compatible local UID and writable HOME for Chromium). Live feed discovery needs network; remove `--network none` only for that explicit read-only step. PDF rendering blocks requests even when the container has network. Browser form interaction happens in the host agent's authorized browser, outside the container.

For native development, install uv, then `uv sync --frozen` and `uv run --frozen playwright install chromium`. Run `uv run --frozen scripts/job.py ...`. `.python-version` pins Python. Native OS rendering can differ from the reference image; do not claim cross-platform byte equality.

## Commands

All commands use `scripts/job.py --workspace PATH ACTION --input payload.json`. Output is JSON with `ok`, `result` and telemetry warnings; errors exit 2. `--output result.json` atomically stores either the success or failure result; always check the process exit code. If the output path itself cannot be written, the safe failure goes to stdout and any old file is not authoritative. Input files may contain private data; keep them in that person's workspace. Use absolute paths for agent calls.

| Action | Input |
|---|---|
| init | Optional `{"mode":"sandbox","telemetry":true}`. `live` must be selected explicitly in a new workspace. |
| schema | None; prints strict input schemas. |
| base | `{"job_key":"...","package_hash":"..."}`. Promote a reviewed resume as this person's reusable base. Later packages include actual PDF text diffs against it. |
| bank | None. Returns the full current profile and `bank_hash` for an explicit correction. Private local data: never put this response in shared fixtures. |
| response | `{"question_id":"..."}`. Returns current response, `response_hash`, `bank_hash` and retirement status; use it to resume a correction in a later session. |
| profile | Profile schema: contact, roles, claims, preferences, scoped FAQs. Imports merge stable role/claim/answer IDs and retain prior additions; conflicting IDs are rejected. |
| profile-correct | `{"profile":PROFILE,"correction":{"expected_bank_hash":"...","replace_ids":["claims:claim-id"],"source_reference":"explicit user correction"}}`. Provide the complete current bank. Replaces only listed conflicting IDs; list omitted entries explicitly in optional `remove_ids` (same `claims:id` format). Retired IDs cannot return through a normal import; restoring one requires `replace_ids`. Old revisions remain. |
| discover | `{"provider":"ashby","board":"BOARD"}` or Lever. GET-only, live workspace only. Returns per-posting successes/failures; repeated unchanged feeds keep parsed requirements. Changed feeds create a pending JD revision that blocks approval until parsed and re-imported. |
| job | Job schema including the full JD and parsed requirements. Use aliases to establish known duplicate URLs; similar titles alone are not duplicates. |
| task | `{"job_key":"fixture:northstar:pm-101"}`. Returns bank/JD hashes, candidates and prior questions scoped to this job or explicitly global. The profile view is filtered; bank_hash still identifies the complete bank. Prior questions include response hashes. Any pending source JD is returned separately for reconciliation. |
| question | Question schema. Exact normalized capability key deduplicates prior questions; agent checks semantic duplicates too. |
| answer | `{"question_id":"...","response":RESPONSE}`. Negative and deferred answers persist without invented claims. Scope defaults to this job; set response `scope:"global"` only for confirmed reusable facts. Claim IDs cannot overwrite existing claims. Claims inherit the answer scope. To change a recorded answer, include response `correction` with `expected_bank_hash`, `previous_response_hash` (returned by the last answer), `source_reference`, and `retire_claim_ids` listing its earlier claim, or an empty list if none. The old claim is retired atomically; a replacement uses a new ID. Every revision remains. The `response` read command recovers the hashes later. Removed FAQs are excluded from active question/task responses; a retired question cannot recreate its FAQ through `answer`. Ask a new question or explicitly restore the original FAQ. Use answer correction for question-linked claim/FAQ edits; removing linked evidence through profile-correct requires retiring both. |
| prepare | `{"job_key":"...","draft":DRAFT,"submission":MANIFEST}`. The legacy `form` argument remains accepted; never pass both. A manifest is a legacy web form, `google_form`, or `email` schema. Creates new immutable package/artifacts. Omit both for an early resume preview; `missing_form` blocks approval until a real manifest is supplied. The generated placeholder is marked missing and is not an observed form. |
| handoff | `{"job_key":"...","package_hash":"..."}`. Read-only expected submission manifest, artifact paths/hashes and channel steps. This does not authorize a send or submit, and its expected values must not be copied as an observed readback. |
| review | `{"job_key":"...","review":REVIEW}`. Must reference current package hash. |
| approve | `{"job_key":"...","package_hash":"...","source_reference":"user message reference"}`. |
| begin | Job key/package hash, `observed_submission` (legacy `observed_form` also accepted, never both), `job_open:true`, `observed_at` UTC ISO timestamp. Include `attachment_sha256` only when the manifest attaches/uploads the resume. Email also requires a fresh `duplicate_check` bound to its manifest hash. Run immediately before exactly one submit click or email send. The CLI blocks both in sandbox. |
| finish | Job key, `attempt_id`, `outcome` confirmed/unknown/user_reported, `evidence` receipt or message reference. |
| reconcile | `{"job_key":"...","attempt_id":"...","evidence":"verified non-submission evidence","source_reference":"explicit user recovery reference"}`. Only unresolved attempts; sets `recovery_required`; prepare a new package, obtain fresh review and use a new approval message reference. |
| status | None; saved jobs/aliases, parsed/pending JD state and last seen, plus applications and open attempt IDs. |
| export-bank | None; portable Markdown with current claims and all FAQ answers, including reuse scope and evidence type, excluding private source pointers. This still contains personal information. |
| telemetry | None to report; `{"enabled":false}` disables new writes. No delete/rotation without user request. |
| sandbox-submit | Job key; optional `lose_receipt:true`. Dispatches a synthetic web/Google form or local fake email outbox based on the current manifest. No real network or email provider is used. |

Replay the synthetic fixture with `uv run --frozen scripts/demo.py /new/empty/workspace`. New channel manifests are in `fixtures/google-form.json` and `fixtures/email.json`; use them with a saved matching job and sourced draft answers as described in [submission](submission.md). The demonstration uses a clearly labeled canned review to test state transitions; it is not evidence that an independent content review ran. Unit/integration tests: `PYTHONPATH=scripts uv run --frozen python -m unittest discover -s tests -v`.

## Records

- `state.sqlite`: content-addressed profile/JD/package/review revisions, current heads, questions, approval/attempt states and private audit trail.
- `artifacts/<revision>/`: draft, exact submission manifest (stored as `form.json` for compatibility), editable HTML, PDF, preview PNG, extracted text, checks and actual change record. Email packages also contain an unsent `email.eml`. The package retains its `form` storage key; `handoff` exposes it as `expected_submission`.
- `telemetry/telemetry.sqlite`: allowlisted diagnostic events only. Reports include stage/outcome/reason counts, stage timings, daily trends, failed check IDs, resolved-question counts, actual retry attempts and unfinished operations. An application blocked by a real gap is different from a script crash. Counts measure operations, not hiring success or unique people.
- Local evidence references may point to private artifacts; portable export deliberately omits them. Exported prose and answers still need the user's normal privacy review before sharing.

A changed bank makes every old draft stale, including changes to unrelated answers; this conservative v0.1 rule favors correctness over avoiding repeat review. Identical job feed refreshes do not stale drafts, while changed content blocks approval pending reconciliation. There is no silent migration of a failed or uncertain application back to a sendable state. For verified non-submission after an uncertain attempt, use `reconcile` with evidence and a user reference, then prepare a new package, obtain fresh review and a new approval message reference. Never use this for a confirmed submission or retry automatically; do not edit SQLite as a workaround.

The editable inputs are the draft JSON and the bundled template/CSS. Change them and run `prepare` to make a new package. Generated HTML/PDF are immutable review artifacts; editing them in place correctly invalidates the package. `preview.png` is an HTML layout screenshot, not a PDF raster; open the actual PDF for the required visual review.

Job timestamps must be complete RFC3339 values with a timezone and no more than five minutes in the future. Older observations stay archived and never move last-seen backwards. If a late observation introduces source content different from both current and pending evidence, it creates a pending change and blocks approval, but never replaces a newer pending JD. A parsed revision matching pending content can reconcile it after a later identical refresh, retaining its own retrieval timestamp. Check `applied` and `jd_changed`, not only `ok`: importing an observation is distinct from applying parsed requirements. Unchanged refreshes keep the semantic hash.

If the operation succeeds but `--output` cannot be written, stdout reports `ok:false`, `operation_completed:true` and the actual result (including an attempt ID for `begin`). Do not replay the mutation; recover from that result or `status`. If a failure occurs earlier, inspect status before assuming nothing was saved.

Timestamp ambiguity remains when no newer change is pending: an explicitly parsed late observation may become active even though last-seen is newer. This supports minor source clock skew; it does not prove which conflicting description is current. Before parsing a late conflict, fetch/verify the employer's current description and review the saved source, rather than trusting timestamp order alone. If both file output and fallback stdout are unavailable, inspect `status` when communication recovers; the saved attempt still prevents a blind retry.
