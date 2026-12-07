# 0.16.0 TEST — Storage baseline

- Record training WAL deferrals and terminal pauses in the opt-in RAM trace.
- Retain compatible frozen training preparations from 0.15.28.

# 0.15.28 — Resume training after recurring source WAL pressure (test candidate)

- Count consecutive WAL interruptions without durable copy progress. Preserve the frozen job and previously saved model. A matching explicit retry can recover a stopped 0.15.27 job.
- Private finalization may proceed through soft source WAL pressure. Source reads still yield for maintenance and hard WAL and disk guards still apply.
- Show incomplete training in History diagnostics and surface committed rows and WAL budget in the worker export.

# 0.15.27 — Group training writes in RAM

- High-memory workers group more private copy pages per atomic cursor commit. Low-memory and corruption recovery cadence remains conservative.
- Private training copies omit runtime-only retention indexes. Storage diagnostics distinguish committed copy pages from SQLite cursor commits.
- A rejected history replay reports whether a new model and real replay, persisted and benchmark samples were available. The previously saved model is preserved and the next training job can run.

# 0.15.26 — Storage redesign development checkpoint (TEST ONLY)

- Schedule routine WAL copies around pending frames or newly observed commits. Reuse an idle WAL allocation and continue processing frames after a long reader releases its snapshot.
- Save generation-bound Correct point receipts in the same full-sync transaction as the label and feedback. A retry can recover a committed result after a lost response. The dialog keeps the selected point and its request ID while the outcome is uncertain.
- Expose SQLite integrity status, typed error counts, checkpoint timings and process I/O windows up to 24 hours. Quarantine corrupt runtime storage and pause further Control dispatch and maintenance in the runtime process.

# 0.15.25 — Preserve sensor receipts, coalesce eligible poll writes (TEST ONLY)

- A ready FIFO prefix of 128 small REST confirmation rows from the same poll can use one native journal write instead of two 64-row turns, only when foreground is idle, no training or optional collector is active, no evidence windows are pending, and the original prune boundary is preserved.
- Keep all receipt keys, values, event/received times, native protection calculation, journal limits, retry ordering and explicit drain behavior. Never deduplicate distinct receipt timestamps or delay a small batch to fill it.
- Expose successful expanded poll batches/rows and maximum observed batch size in the existing RAM-only journal diagnostics. No schema, replay, model or retention change.

# 0.15.24 — Reuse SQLite free pages before compacting (TEST ONLY)

- Routine age retention and pressure diagnostic GC keep the same tables, predicates, causal seeds, training fences and batch limits.
- In normal operation reserve 10% of current pages (bounded to 64–4096 pages) for reuse, and reclaim at most 32 excess pages per 15 minutes. No vacuum when no eligible free pages, while normal training is active, or while WAL pressure awaits checkpoint.
- Actual filesystem reserve pressure bypasses the normal reserve and cooldown, within the existing 32-page bound; hard pressure and unavailable samples are not bypassed.
- Expose RAM-only counters for vacuum calls, runs, skips, reclaimed pages, observed freelist and selected policy. No schema migration, full VACUUM, retention reduction, model change or Rebuild.

# 0.15.23 — RAM-first worker status transport (TEST ONLY)

- On Linux with verified /dev/shm tmpfs, each supervised worker gets its own private bounded status mailbox. Parent reads the newest atomic status; existing UI cadence and watchdog progress tokens stay unchanged.
- Persist first status, stage transitions, completion, a status checkpoint at least every 30 seconds while updates arrive, and final pending status before the result. On RAM transport failure or unsupported platform, use the previous guarded disk status path.
- Keep job descriptors, rollback data, result files, recovery generations, publication guards and storage admission for durable writes unchanged. No model rebuild. Predecessor CI must pass before deployment.

# 0.15.22 — Adaptive context checkpoint durability (TEST ONLY)

- Save adaptive presence restart metadata and historical replay checkpoint in one guarded SQLite transaction, including the existing checkpoint retention operation.
- Publish metadata cache only after successful commit. Failure leaves the previous durable model and replay checkpoint intact and allows normal retry.
- Suppress unchanged SQL updates, including same-timestamp checkpoint retries. Room belief save, 60-second cadence, exact JSON, causal replay selection and 30-day checkpoint retention remain unchanged.
- No changes to inference, training fences, Correct, Candidate, models, or WAL policy. No Rebuild.

# 0.15.21 — Storage Health (TEST ONLY)

- Read Linux process write_bytes and cancelled_write_bytes at most once per 30 seconds in the existing WAL maintenance worker. No additional worker, SQL, filesystem writes or persistent metric history.
- Diagnostics shows rolling write rates (5/60 min), observed write bytes, allocated WAL and the existing training worker counter. Missing/stale samples are explicit; these are OS accounting values, not NAND wear or a complete add-on total.
- Preserve checkpoint scheduling, write admission, model integrity, replay fences and all retention settings. No Rebuild.

# 0.15.20 — Storage wear fixes on 0.15.19 (TEST ONLY)

- Keep the existing advanced archive and FeatureJournal no-op suppression and pointwise protection segments; additionally suppress redundant updates on the compatibility window path.
- Skip unchanged durable Provenance events, history links and processed markers without changing merge precedence, bulk writer admission, error recovery or RAM deduplication.
- Port seven targeted tests from PRs #383 and #384. Preserve training fences, Correct integrity, Candidate, observation timestamps, retention settings and existing models. No rebuild requested.

# 0.15.19 — Correct interactivity and Candidate integrity (TEST ONLY)

- Mark points immediately and keep the chart in place while reading point details or saving labels.
- Write a Correct label and the associated feedback journal atomically. Report SQLite contention as a retryable response.
- Sign migrated classifier data in its persisted JSON representation. Verify affected older models against their original checksum.
- Bind durable Correct to the selected parent's model and configuration. Keep saved labels available after a failed build.

# 0.15.16 — Frozen training observation window (TEST ONLY)

- Retention-only protection updates no longer invalidate historical feature observations.
- Scoped SQLite guards detect changes to required rows, record the first affecting operation, and preserve the previous model on failure.
- Exhausted training retries release the slot and require a new request.

# 0.15.15 — Transparent long-running history preparation (TEST ONLY)

- Show current history entity, its seven-day timestamp cursor percentage, number of completed entities and moving source rows/s; clearly label time cursor vs overall train percentage.
- Replace ambiguous 'Counting preparation work' message; warn if no cursor progress for 120 s. Never block preparation to calculate record totals.
- All copying, model/Correct semantics and disk safety remain unchanged.

# 0.15.14 — SQLite writer contention (TEST ONLY)

- Acquire source fence in a single immediate transaction. Retry native BUSY/LOCKED outside connections with bounded backoff and preserved committed scratch.
- Preserve SQLite error classification across worker process boundary, retry unpublished children, retry atomic publication without relearning.
- Keep seven-day replay, prior model and Correct. Expose retry stage and failure trace.

# 0.15.13 — Seven-day training and metadata recovery (TEST ONLY)

- Cap explicit history and sparse replay to seven days, even with persisted older settings; retain existing archive and Correct.
- Copy only in-window history plus one causal seed per entity, target provenance and required context observation events. Salvage corrupted required metadata through covering keys or physical rowid reads; exclude unmapped/unsafe inputs rather than infer user intent.
- Keep worker isolation and atomic publication; fix retention protection on scheduling fixtures.

# 0.15.12 — Training throughput and scoped prefix (TEST ONLY)

- Guard selected historical entities instead of invalidating training for unrelated archive changes; genuine changes in the frozen input still fail closed, now checked during preparation.
- Defer routine retention of training inputs while an isolated worker is supervised; storage pressure and other safety gates remain authoritative.
- Avoid no-op single-row history UPSERTs. Copy private scratch via bounded WAL/NORMAL batches and seal to standalone DB before publication; source durability settings unchanged.

# 0.15.11 — Generation finalization watchdog (TEST ONLY)

- Distinguish indexed history copy from index construction and integrity validation. Actual SQLite VM progress during named finalization operations keeps the watchdog informed; stalled ordinary keysets still fail closed.
- Split the RAM-admitted SQLite cache between source and generation; no change to history scope or training semantics.
- Align static UI version with add-on version.
- Adopt a provably compatible, abandoned 0.15.10 preparation on explicit Rebuild. Preserve the exact frozen interval and validated committed checkpoint; otherwise rebuild normally. Watchdog failures retain an explicit-retry marker.

# 0.15.10 — Training generation capacity (TEST ONLY)

- Separate normal copy capacity from the 512 MiB corruption-recovery budget. Bound the generation using source size, parent storage policy and actual destination filesystem free space; preserve HA reserve.
- Larger history keyset pages (512 vs 128), adaptive reduction for large payloads, unchanged cursor and snapshot consistency. Report generation size, limit and actual throttle time.
- Preserve committed scratch after SQLITE_FULL; surface a storage-specific error with capacity diagnostics. No history retention, Correct or policy changes.

# 0.14.237 — Recorder wire comparison for Pi 5 (TEST ONLY)

## 0.15.5 — Spójny odczyt treningu przy bieżących zapisach

- Budowa indeksu RAM i kontekstu replay korzysta z krótkich snapshotów odczytu. Obejście uszkodzonego indeksu zachowuje snapshot pomimo zapisów innych procesów. Test workera obejmuje ukończenie treningu w trybie Shadow.

## 0.15.4 — Odczyt archiwum przy uszkodzonym indeksie

- Po SQLITE_CORRUPT odczyt historii ponawia to samo zapytanie ze skanowaniem tabeli. Wznowienie strumienia zachowuje kolejność rekordów i sprawdza rewizję bazy. Log dodatku zawiera ślad błędu workera i zadania treningowego.

## 0.15.3 — Trening z zapisanego archiwum po błędzie importu

- Błąd uszkodzenia SQLite przy zapisie historii lub metadanych pokrycia pozwala użyć zapisanego archiwum, gdy dane celu dają się odczytać. Rebuild zachowuje istniejący model w tym scenariuszu i wskazuje Resume.

## 0.15.2 — Zapytania Recorder podczas treningu

- Trening korzysta z tego samego odczytu bez stanu początkowego co discovery, również po podziale zapytań. Po 32 kolejnych HTTP 500 przygotowanie kończy się przed resetem uczenia.

## 0.15.1 — Ochrona modelu podczas przygotowania treningu

- Błąd uszkodzenia lokalnej bazy SQLite podczas importu historii przerywa przebudowę agenta przed resetem modelu, benchmarku i kursora.

## 0.15.0 — Kandydat do testów wydajności treningu

- Replay przyczynowy ogranicza kopiowanie stanu przy wygaśnięciu hipotez i wykorzystuje aktualny pomiar rozmiaru kursora, gdy nie przybyły żadne obserwacje.

## 0.14.240 — Discovery z częściową historią Recorder

- Izolacja błędów HTTP 500, zapis luk i ochrona klasyfikacji oraz treningu przed niepełnymi danymi.

## 0.14.239 — Ręczna diagnostyka Recorder HTTP 500

- Pięć kontrolowanych odczytów historii z kontenera dodatku, z raportem HTTP, czasu i liczby rekordów.

## 0.14.238 — Recorder discovery avoids start-state SQL lookback

- Discovery requests `skip_initial_state` in every chunk, including the initial and minimum slice, rather than requesting synthetic carry-forward states from HA Recorder. The default HA history endpoint otherwise performs a separate unbounded start-state SQL lookback that can fail on large Recorder databases even for a tiny time window. This is a targeted recovery hypothesis; live HA Core HTTP 500 root cause is **not confirmed** without the matching Core traceback.
- One-microsecond overlap preserves changes at split boundaries; the archive's unique constraint avoids duplicate rows. Full target requests still include attribute-only transitions using `significant_changes_only=0`.
- Focused tests cover the baseline query failure case and full-attribute fidelity. The discovery/fresh-install contract is unchanged.

- Log the encoded History REST target, UTC failure time and the comparison target using the historical Home Assistant significance default.
- The comparison target is diagnostic data only. HomeMind issues no additional requests from this diagnostic.
- The cause of the reported HTTP 500 remains unconfirmed.

# 0.14.236 — Pi Recorder HTTP 500 diagnostics (TEST ONLY)

- Isolate HTTP 500 by entity and time without sleeping between child requests.
- Suspend automatic discovery on a failing minimum slice or exhausted split budget. Successful coverage is retained and the operator can run Rescan.
- Correlate each failing request in the add-on logs with the HA Core traceback. The origin of the reported HTTP 500 remains unconfirmed.

# 0.14.235 — Pi Recorder integrity and recoverable discovery (TEST ONLY)

- Fail closed when any Recorder slice is skipped or discovery is cancelled: neither `initial_discovery_complete` nor `manual_discovery_refresh` may be advanced on incomplete data. Deep completion is persisted only after both older and recent windows finish.
- Record successful entity/time intervals in a bounded, persisted *performance hint*, separate from the original archive. On restart, request only uncovered portions, including holes between successful ranges, while preserving the original archived rows and agents.
- Restrict repeated discovery HTTP 5xx/429 attempts per pass; retain the existing 120-second cooldown and single Recorder worker. Surface sanitized request shape (entity count, window size, switches) without leaking entity IDs, date ranges, tokens, URLs or state attributes.
- HTTP 500 underlying cause is still NOT PROVEN: obtain Home Assistant Core traceback and validate on a Pi clone before treating this as solved. No policy, Candidate, Correct/Undo, Training, Universal, or HA control modifications. Gate D still BLOCKER.

# 0.14.234 — Pi Recorder diagnosis and retry safety (TEST ONLY)

- First Raspberry Pi 5 run of 0.14.233 showed repeated "Recorder background request failed; pausing discovery for 120 s". The screenshot alone does NOT reveal the underlying exception.
- Classify Recorder failures into transient timeout/network/HA server pressure versus terminal HTTP 400/401/403/404 and local oversized response/HTTP 413/414. Record **sanitized**, actionable category, HTTP status, exception type, retryability and last failure in the existing resource-guard status; never log token, query URL or entity ID.
- Preserve 120-second overload cooldown for transient failures. Existing safe recursive splitting now immediately handles locally oversized history responses instead of waiting 120 seconds to split. Avoid repeated automatic discovery requests on terminal HTTP errors; explicit manual Rescan re-enables a new attempt after the user fixes HA configuration.
- No policy, inference, models, Candidate, Correct/Undo, Collector default or history-coverage admission behavior was intentionally changed. The original Recorder failure root cause remains **UNKNOWN** until the new structured error is observed.
- Pi manual-install package is strictly for isolated/test HA after CI (Python 3.11/3.13 + AMD64 image + QEMU ARM64 + ZIP checksums); Gate D and production acceptance remain BLOCKER.

# 0.14.233 — Raspberry Pi validation candidate (TEST ONLY)

- Based on the retained 0.14.232 Universal/runtime source from PR #369. **No inference, training, evidence, scheduler, or storage logic changes.** This branch only updates version metadata, adds a gated test-package artifact and ARM64-emulated image smoke, and supplies the Pi validation/rollback procedure.
- Gate D remains **BLOCKER (9/13 timing pairs)** despite 2.36–2.61× aggregate evidence throughput. Candidate Recovery, production composition, actual-data migration, retention/rollback, 4 h soak and physical Pi/HA acceptance remain OPEN. **Not a stable release.**
- Keep `universal_observer_enabled`, `universal_action_observer_enabled` and `universal_training_collector_enabled` at their shipped default false. Use a restored test HA instance / copied full add-on data, with no physical control until separately authorized and verified.
- Install ZIP artifacts are generated only after both Python CI versions, the existing image smoke and the ARM64 emulated import smoke pass. ZIPs include `SOURCE_COMMIT.txt`, `MANIFEST.sha256` and separate `.sha256` files.
- See `docs/PI_VALIDATION_0_14_233_PL.md` for manual backup, installation, observation, failure and full-data rollback instructions.

# 0.14.232

- Stage 1 from the exact 0.14.230 predecessor: bound repeated SQLite session syntax classification to 512 immutable boolean results with a 2048-character key limit. Every SQL operation, data read, budget check and commit still executes.
- Correct the composed ingress benchmark's storage startup and Root lineage, match production BLAS/interpreter settings, retain finite-window samples, separate warmup/teardown, replay identical event payloads, and add opt-in bounded lock/SQL/features/model/Tournament probes with wall/thread/process CPU accounting.
- Add active Candidate, concurrent isolated policy fitting/model writes, and Correct history/label/undo fixtures. These are host synthetic workloads; full HistoryManager replay, installed Raspberry Pi and physical HA acceptance remain separate.
- Version 0.14.231 is already used by PR #347; this independent Stage-1 branch stays based on d460e0e and uses the next unoccupied numeric version. No stable release or automatic merge.

# 0.14.230

- Snapshot only event/retry routing owners under Engine.lock instead of copying every household dependency set on every scheduler pass. Preserve shared atomic states/revisions, per-target FIFO retry, event clocks and Executor validation.
- Add bounded p50/p95/p99 timing aggregates with retained sample counts and explicit insufficient-p99 flags. Opt-in spans include thread and process CPU; trusted timing-only export is available at /api/debug/runtime-log/timings.
- Add serial paired 0/1/3/4/5/10/20-agent host benchmarks through RuntimeCompositionRoot and Engine ingress, using chronologically fitted/calibrated normal policies without confidence overrides. Preserve raw samples and decision/snapshot hashes. Candidate, concurrent training, Correct, long soak and Pi acceptance are separate unfinished stages.

- Validation: 2817 local tests OK (433.865 s), same count on Python 3.11/3.13 CI, compileall, 22 JS files, UI/entrypoint and CI Docker build/start. Five paired scheduler series preserve snapshot SHA; at 20 agents scheduler p95 is 0.977 -> 0.299 ms. Whole-Root p95 remains mixed, including a 4-agent regression; product/Pi acceptance is open. Detailed tracing has measurable overhead and stays off by default.

# 0.14.229

- Share immutable causal input memory charges across queued and executing G0 devices using bounded weak chunk interning. Per-agent policy/runtime bytes and output semantics remain independent; current memory, FIFO edges and explicit gaps remain accounted.
- Dispatched Root policy lookup no longer synchronizes optional Tournament membership before decision. The causal observer synchronizes its captured Root; only successful sync records the source fingerprint. Explicit calls and promotion guards remain synchronous.
- Recognize native SQLITE_BUSY as optional-observer backpressure. Skip expensive capture during bounded retry cooldown and invalidate missing observation continuity; real failures still surface.
- Yield retained context-row microbatches when explicit training admission arrives. Coalesce shared evidence protection by entity across separate agent windows, preserving exact pointwise expiry, links and rollback semantics.
- Add real Engine 1/3/4/5-device and actual SQLite shared-evidence benchmarks plus scaling/causality/priority regressions. Validation: 2810 local tests OK (400.918s), 68 focused tests, shipped entrypoint/UI, compileall and 22 JS checks. Three paired host repetitions at 1/3/4/5 G0 devices preserve decision/evidence SHA; shared protection updates at five devices are 72000 -> 20800. Exact-source CI passed Python 3.11/3.13, required benchmarks and Docker build/start. Target Pi p95 and fifth-agent training remain open.

## 0.14.228

- Queue exact Candidate outcome evidence before Live; persist pairs/counters atomically on the existing writer with generation-epoch and retry guards.
- Recover transient 5000 ms export-status failures without resubmitting the job; reuse a private read-only SQLite session and bounded indexed raw windows.
- Make legacy Correct label-ID normalization read-only; stop background retries of a latched corrupt raw audit batch.
- Increase default optional observer RAM ceilings under host/cgroup headroom limits. SQLite corruption still requires offline diagnosis; target Pi/Control latency is unverified.

# 0.14.227

- Stop retrying corrupt raw-event audit writes after native SQLITE_CORRUPT/NOTADB detection. Keep accepted failed batches for recovery and expose new audit acquisition gaps while live deduplication/origin use bounded RAM caches. Transient busy/storage retry behavior and synchronous command persistence stay intact.
- Poll-state delivery uses RAM-only provenance lookup, avoiding historical audit queries on the ingress path. Explicit historical reads retain their durable lookup.
- Display raw-audit corruption, retained events and gap counts in fast diagnostics. Keep native errors when independent deferred queues are drained together.
- Add a read-only offline database-copy checker and controlled ingress-under-corruption regressions. This release contains no database repair, model rebuild or automatic quota increase. Validation: 2787 local tests OK (531.081s), 72 focused tests, actual HA handler under held writer/corruption, zero HA service calls, read-only checker file hashes, UI diagnostics, entrypoint, compileall and 22 JS checks. Exact-source GitHub CI passed on Python 3.11/3.13, required benchmarks and Docker build/start. Database recovery and target Pi acceptance remain open.

# 0.14.226

- Resolve observed Correct history/point reads without synchronizing lineage, creating roots, loading or hashing full policy models. Read identity/config and actual recorded evidence only. Missing root metadata gets a read-only descriptor; a retained model is unnecessary for viewing evidence.
- Remove full workflow-status admission from Correct opening/reconnect/save-refresh/undo-refresh. Populate the title and generation/config from the chart response; workflow mutations retain their existing resolver and model/safety guards.
- Coalesce repeated pending reads for the same view/range. Retain the last rendered chart on failure and reject stale results after closing/switching views.
- Add actual final-route HTTP with both Store.lock and a SQLite writer occupied, forbidden-model-read assertions and a real UI-function SVG-render/retry harness. Validation: 2777 local tests OK (282.573s), 26 focused tests, six legacy training/live tests, actual HTTP with writer locks held, UI script/SVG checks, entrypoint, compileall and 22 JS syntax checks. GitHub CI passed on Python 3.11 and 3.13, including image build/start and all required smoke/benchmark steps. Controlled .225 regressions reproduce the lock and status-first dependencies; target Pi acceptance remains open.

# 0.14.225

- Collect rolling latency trend points every 5 s in a bounded RAM sampler owned by Engine, including when the panel is closed. Idle windows remain gaps; no new disk writes.
- Remove index/context/SQLite refresh from the Current/Desired HTTP read path. Runtime scheduling remains responsible for refreshing complete agent configs.
- Keep pending and in-flight archive/decision batches visible to read-only history until commit, restoring retained rows on rollback. Preserve original HA event and actual decision timestamps.
- Prevent delayed Live replies from overwriting newer Current snapshots or completed Desired independently. Export HA state time, receipt time and current snapshot time separately.
- Shorten the former default REST fallback from 10 s to 2 s only while websocket realtime is unavailable, with no overlapping poll jobs. Preserve other custom intervals and healthy websocket safety-resync cadence. Wake Current readers immediately after REST state acceptance.
- Add closed-panel sampler, blocked-writer visibility, delayed-reply and fallback scheduling regressions. Validation: 2772 local tests OK (342.768s), 54 focused tests, 20 scheduler/freshness tests, shipped-entrypoint real HTTP, UI VMs, compileall and 22 JavaScript syntax checks. Exact-source GitHub CI is queued; Docker smoke passed for an identical addon subtree. Four controlled regressions fail on .224 and pass here. Target Pi latency acceptance remains open.

# 0.14.224

- Receive Resume/Rebuild requests on a bounded asynchronous admission service. A RAM receipt is distinct from successful durable training queue admission; status reads do not wait for Store.lock.
- Run the original explicit mutation routes on the admission worker, preserving Candidate guards, Control release, durable waiting state and storage admission. Retryable diagnostic batches yield while explicit admission is pending and retain all uncommitted rows.
- Reconcile lost acknowledgements through read-only request status. Repeated request ids cannot change action/agent or execute the mutation twice within the bounded result retention window. Pending actions cannot silently upgrade to destructive Rebuild.
- Keep Close/Escape usable, provide Check request, and require explicit reconfirmation after request loss/restart. Reconfirmation reuses the original request id. No automatic POST retry.
- Add a real HTTP regression through the shipped entrypoint with two interrupted SQLite checkpoints and a deliberately held Store lock; verify both workers start after release and Candidate rebuild rejection remains authoritative. Validation: 2762 local tests OK (367.330s), entrypoint, both UI VMs, training-action UI VM, compileall, 22 JavaScript syntax checks, Python 3.11/3.13 CI and Docker. Real HTTP restart/contention regression passes; target Pi acceptance remains open.

# 0.14.223

- Add a subtle overview latency sparkline: rolling 60-second p95 history, up to 10 minutes, bounded RAM only, no additional polling or disk writes. Missing samples remain gaps.
- Raise previous default training RSS ceilings to 1536 MB per worker, still capped by host memory fractions and parallel headroom. The large-RAM profile permits 128 MB SQLite cache. Migrate former defaults (1024/768/64); retain other explicit custom limits.
- Bound empty-result replay cache entries as well as cached row count, preventing unbounded negative-key accumulation during persistent training.
- Build bounded per-chunk transition indexes for dense sources that overflow the full-window index. Preserve fallback, temporal ordering and late-arrival semantics.
- Reuse complete detached state frames across observer captures while retaining replacement and in-place correction validation.
- Disk allocation remains operator-controlled: supplied exports already show 70%, about 50 GiB database capacity and zero blocked writes. Validation: 2757 local tests OK (338.731s), entrypoint, both UI VMs, compileall, 22 JavaScript syntax checks, Python 3.11/3.13 CI and Docker. Component benchmarks and a desktop fixture preview pass; target Pi acceptance remains open.

# 0.14.222

- Remove the shipped startup wrapper's synchronous training start from HTTP admission. The queue worker wakes on enqueue and owns preparation.
- Run rebuild sensor selection inside the registered training session, expose the preparation phase, and honour cooperative cancellation before replay/reset. Preserve model, cursor and benchmark if cancelled during selection.
- Replace queue-path aggregate agent reads with indexed configuration reads.
- Keep pending dialog Close/Escape usable. Bound acknowledgement waiting at 30 seconds; an unknown outcome does not automatically retry a potentially destructive mutation.
- Regressions exercise the shipped entrypoint with blocked HistoryManager preparation, real session registration/cancellation, and pending/timeout UI states. Final local validation: 2751 tests OK (355.393s), entrypoint, both UI VMs, compileall and 21 JavaScript checks. Device acceptance remains open.

# 0.14.221

- Replace native browser confirm/alert in Resume and Rebuild with a document dialog that remains visible in an embedded panel. Keep explicit destructive rebuild confirmation.
- Show pending, accepted and server error states inline, prevent duplicate admission while pending or accepted, and keep refresh failures separate from successful queue admission.
- Regression checks cover native dialogs unavailable, cancel, duplicate click, server error, refresh error, and paused durable state/queue admission after restart. Final validation: 2749 local tests OK (374.252s), entrypoint, both UI VMs, compileall, 21 JS checks and native-dialog-unavailable UI harness. Exact-source CI passes Python 3.11/3.13, workflow checks and Docker.

# 0.14.220

- Use headroom-aware, cgroup-bounded RAM staging for explicit Recorder preparation (up to 1024 rows / 1 MiB input per transaction and 1536 MiB parent RSS ceiling). Low-memory and discovery paths keep 128 rows.
- Retain the current Recorder response while waiting up to 300 seconds for database headroom. Retry outside Store/SQL locks, never publish incomplete coverage, and preserve normal admission and rollback.
- Prevent database-pressure training restart loops with a cooldown and an 85% resume watermark. Expose the effective preparation profile and queue retry state.
- Final validation: 2747 local tests OK (366.829s), entrypoint, both UI VMs, compileall and 21 JS syntax checks. Exact-source CI passes Python 3.11/3.13, workflow checks and Docker. Healthy local component: 63 to 8 transactions for 8000 rows, identical history; whole Pi training and runtime latency remain unverified.

## 0.14.219 (2026-10-19, draft)

- Index provenance receipt order so restart warming no longer sorts the entire event audit table; retain the same 8192-row query, processed-event deduplication and command/context recovery. Optional index DDL retains storage admission and safe query fallback.
- Expose bounded, nested per-installer startup elapsed/CPU timing and live progress, including failed installation, without debug trace or changing initialization order.
- Reuse a complete detached registry snapshot after native strong-identity and nested-value validation; charge its witnesses/container to the existing bounded cache. Preserve in-place corrections, replacement types and returned-container ownership.
- Keep derived Confidence cache writes off Store/SQLite lock waits; always return the fresh computed report, retaining durable epoch creation/final locking and full write admission.
- Full local validation passes: 2736 tests in 393.571s, entrypoint, both UI VMs, compileall and 21 JavaScript checks. Exact executable-source CI passes Python 3.11/3.13, workflow benchmarks and Docker. General Root, target Pi/microSD startup and device performance acceptance remain open.

## 0.14.218 (2026-10-19, draft)

- Separate Candidate decision-history persistence from Candidate inference. Use one persistent writer connection and bounded batches of immutable observed results; retain exact retry, byte/item admission, explicit gaps and shutdown durability. No new prediction worker or HA ownership is added.
- Bound the production Candidate evidence buffer to 1024 items and a configurable 4 to 64 MiB (16 MiB default). Accepted records stay charged until commit. Full-buffer observations remain explicit gaps.
- Take each deferred Candidate payload at FIFO admission rather than detaching a stale batch in advance. Preserve the exact parent frame, generation checks and causal pairing.
- Avoid an Explore table probe and fresh agent reads when the standard Teaching matcher's own cache proves there are no labels. Custom matchers and nonempty label sets retain their full path.
- Use bounded multi-VALUES writes for Candidate/context rows; bound context transactions by complete payload size as well as row count and yield Store between commits.
- Compute exact nonoverlapping maximum protection ranges before updating journal observations. Preserve closed boundaries, disjoint gaps, duplicate window IDs and expiry reversals. Older SQLite/nonfinite intervals retain the prior SQL path.
- Keep pending history explicit; Correct never substitutes an older durable Desired for a newer observation awaiting commit. Measure enqueue-to-Candidate RAM publication separately from persistence.
- Return bounded sample protection as one native SQLite result row, avoiding repeated GIL handoffs while Store is held; retain exact REAL precision and transactional freshness.
- Queue possible false-early returns before Candidate RAM publication; group FIFO observations by Root for epoch-checked idempotent quality writes. Pending quality evidence vetoes Promote. No prediction replay or automatic readiness grant.
- Pause only the managed no-op storage progress callback inside SQLite-enforced read-only queries. Preserve external cancellation, page/WAL/payload admission, callback restoration and rollback.
- Avoid idle lifecycle/backup work and duplicate request-local Candidate-list summaries. Preserve fresh single-agent status and authoritative promotion checks.
- Prune bounded groups of stale string window IDs natively, and use bounded VALUES for archive and Teaching history without changing retention, receipt/revision or transaction semantics.
- Group quality counters for at most four Roots in one reserved transaction. Recheck each generation and current offline gate inside it; retain exact rollback and postcommit acknowledgments. Decision transactions remain capped at 32 observations.
- Reuse the final same-card Confidence summary on list requests, and preserve the atomic pending-evidence Promote veto through later decoration. Single status and promotion remain fresh.
- Retain WAL frame/backlog and allocated-file diagnostics separately in full-runtime reports; host auto-allocation is reported explicitly.
- Full local functional validation passes: 2717 tests, shipped entrypoint, both UI VMs, compileall and 21 JavaScript syntax checks. Sustained paired performance acceptance remains pending. No physical HA or production-startup gain is claimed.
- Exact-source CI passes 2717 tests on Python 3.11 and 3.13, additional workflow benchmarks and Docker. Five paired host runs show decision p95 15.17 to 9.98 ms for 3-active Shadow and 125.20 to 80.88 ms for 3-active Control. The 20-active result remains inconclusive; full-plan, target Raspberry Pi/microSD, device and production-startup acceptance are open.

## 0.14.217 (2026-10-18)

- Start the staged performance plan with a shipped-entrypoint benchmark: real Root policies, passive blocked Candidate generations, 778 HA states, 3 or 20 eligible agents, optional UI and trace load. External HA transport is local and never reaches a real installation.
- Remove the redundant User Promotion observation joins when the stable blocked-evidence contract is installed. Keep promotion and physical Control validation unchanged.
- Batch fresh explicit device mappings instead of issuing one SELECT per HA entity for every resource descriptor. Preserve shared-device/manual-hold arbitration and immediate mapping visibility; use no permission cache.
- Resolve resource conflicts/manual holds from fresh resource keys and one bulk target-mapping read, without repeated whole-home capability scans. Reuse one Candidate-list HTTP connection while keeping independent helper transactions and fresh cross-connection reads.
- Skip Explore session SQL when RAM proves there is no active experiment; do not consume Explore outcome budget on an empty finish. Read active sessions in one statement instead of probing sqlite_master first, without a lifecycle TTL cache.
- Rebuild changed Home Context routes from the existing revision-checked agent configuration rather than rereading all agents. Keep configuration expiry independent from routing churn and preserve forced/revision invalidation.
- Skip Candidate episode-edge SQL for deferred queue receipts without observed prediction results; retain episode evaluation for real Parent/Candidate bundles.
- Admit event/timer target snapshots only to available workers, coalescing waiting changes in RAM with FIFO fairness. Preserve Candidate root queue position on payload replacement and reject publication if the generation changes during prediction.
- Split cumulative optional context writes into bounded commits and yield Store between them. Drain feature-journal background work in bounded turns, retaining explicit full flush barriers. Use guarded batch admission with fresh entry/exit/commit checks, payload/page/WAL limits and rollback.
- Group overlapping evidence-window protection updates by entity set while preserving the exact pointwise maximum, inclusive boundaries, gaps, duplicate-ID semantics and retention. Bound statement parameters for older SQLite builds.
- Bulk-insert journal records/links and reuse an exact common protection maximum when it covers the complete sample range. Preserve partial-window fallback, writer reservation, admission and atomic rollback. At a full queue, expose rejection of a new optional decision-retention window as a gap instead of blocking Executor; retain accepted evidence and manual-correction durability.
- Refresh visible Candidate decision tiles at 100 ms, expire the extra UI cache after 100 ms and fetch the first card immediately. Keep hidden/no-card suppression and shared requests in flight. The benchmark uses this faster UI profile for both sources.
- Final local regression: 2651 tests pass; full CI suites on Python 3.11 and 3.13, image build/smoke, entrypoint, frontend VMs, compileall and 21 JavaScript syntax checks pass. Five alternating host pairs with the 100 ms UI profile reduce Root decision p95 from 16.5 to 13.7 ms at 3 Shadow roots and 419.6 to 109.4 ms at 20. These are synthetic host results, not physical HA latency.
- Performance acceptance remains open: a sustained 20-Root workload grows Candidate/retention queues and reports explicit optional retention gaps. Control comparisons have no service requests in the measured window. A dedicated Shadow-thread experiment was rejected and is not installed. Preserve the first local join-timeout failure and clean rerun evidence in QA_RETRY.
- Add correlated ws.recv-to-Engine/worker/decision/release clocks beside existing latency keys, separate Home Context lock wait from locked work, and include hot-path stage metrics in runtime exports.

## 0.14.216 (2026-10-18)

- Remove full archive scans from restart/readiness and training-bound lookup; exact indexed seeks preserve legacy cursor seeding.
- Refresh diagnostic archive totals in bounded, cancellable background pages; release readers between pages, preserve training/replay authoritative SQL.
- Share bounded detached state/registry records across Tournament frames with deep correction detection and conservative active-frame RAM charging.
- Reuse pure canonical observation values in a bounded immutable cache; keep event/receive cutoff, ages, source quality and photometric evidence fresh.
- Export startup storage phases and capture substage timings, and mark cached/pending archive overview in diagnostics.

## 0.14.215

- Isolate large optional policy JSON/checksum preparation and independent Candidate/Tournament classifier fits in one private persistent compute process. Keep Control and HA exclusively in the main process. Limit native BLAS to one background thread, lower child CPU priority, bound pipe frames to 16 MiB and enforce a configurable 256-1024 MiB child virtual-memory limit on Linux. Break failed optional observations instead of retrying heavy CPU locally.
- Reuse detached temporal history in a bounded RAM cache, invalidating only changed entities and late journal metadata. Remove full-history pickle encoding from each target-worker observation; retain event-time cutoffs and charge history retained by active/pending frames.
- Detach live policy numeric state before JSON/checksum work; encode Home snapshots outside belief locks. Reuse verified canonical encodings during SealedPolicy admission without caching checksum verdicts.
- Cache bounded timezone-aware HA timestamp parsing in RAM. Keep naive timestamps dependent on the current local timezone and preserve sensor/decision/HA timing semantics.

## 0.14.214

- Move Engine-dispatched Sensor Tournament observation, candidate fitting and persistence off target workers. Root Control and Root Shadow return after queuing a detached event-time frame, so optional work cannot occupy the target until the next sensor event.
- Add a bounded FIFO RAM budget (`runtime_tournament_ram_mb`, default 64 MiB), with container/host headroom admission, active-frame accounting and explicit future-evidence gaps on overflow, storage pause, errors or model replacement. Preserve accepted samples and trained models.
- Coalesce redundant sensor refreshes at the same target value while retaining observed target transitions in FIFO order. Preserve future labels when manual/held Root keeps its previous decision, using the new observation time.
- Freeze Root decision, policy weights, temporal samples, Home forecast and event time. Keep fresh checksum verification, candidate fitting and label order; retain synchronous original promotion/probation and Control-to-Shadow requalification.
- Export queue depth, memory charge, capture cost, lag and gaps. Reuse bounded SQLite pages on the observer worker and complete it before shutdown persistence flushes.

## 0.14.213

- Deliver main Current/Desired tiles with bounded RAM revision waits instead of adding the next 500ms poll interval after a ready decision. Publish one completed prediction record before optional observers; keep Current physical and independent.
- Explain when Current changed after the displayed decision and when the existing statistical OFF confirmation is active. Preserve prediction values and confirmation safeguards.
- Reuse the existing bounded SQLite page cache in Candidate worker passes, returning leases before idle waits and retaining independent fresh transactions. Avoid repeated generation lookups for already-instrumented Root policies.
- Add separate live-card idle-wait/snapshot timing and notification diagnostics to runtime exports.

## 0.14.212

- Wake passive Candidate Shadow at its pending observation deadline instead of waiting for the three-second idle poll. Preserve coalescing, realtime quiet time, heartbeat, storage admission and root deduplication.
- Preserve worker wake signals posted during maintenance, including bounded deferred-queue backlog.
- Share bounded entity descriptors across Candidate generations within one causal observation. Retain separate policy predictions, semantic cache keys and frozen parent context; nothing is reused across events.
- Reuse complete-label moments within each Sensor Tournament screening call with bit-exact statistical results and unchanged fresh-label learning.

## 0.14.211

- Automatically reclaim disposable diagnostics in bounded background transactions. Start proactively at 85% database use, reclaim toward 80%, and preserve the existing 90% recording pause and configured storage allocation.
- Keep referenced feature windows/events, manual/command/experience decisions, models, preferences, calibration evidence and 14-day replay history. Collect orphaned journal deadlines after their windows disappear.
- Skip optional Tournament work during storage pauses and invalidate transient paired predictions at gaps. Yield optional observations to other active foreground decisions while retaining target-edge and anti-starvation behavior.
- Show automatic cleanup progress in Runtime debug.

## 0.14.210

- Reduce synchronous Sensor Tournament screening work after each authoritative decision: validate each label once and each feature pair once, retaining the exact statistical result and summation order.
- Preserve every independent target label, candidate checksum and learned policy; no observation interval, HA guard, memory/storage budget or 14-day retention change.
- Add randomized statistical parity checks and an independent-source benchmark with 96 sensors, 96 examples and four trained challenger policies.

## 0.14.208

- Pause optional Candidate Shadow inference when its bounded evidence buffer is full; retain exact queued observations and resume from fresh contexts after persistence recovers.
- Distinguish capacity/storage gaps from genuine model failures, including passive observations and paired-outcome persistence. Break comparison lead continuity across gaps.
- Expose pause reason, skipped observations and recovery counters in runtime diagnostics. Preserve configured database/WAL/free-space limits and 14-day retention.

## 0.14.207

- Restore Current from observed physical values in decision history when raw target archive acquisition lags. Merge by observation time, prefer exact HA events on a tie, and apply the same sources to point inspection and Candidate/direct-parent charts. Never replace Current with Desired or replay a model into history.
- Retain a proven pre-ON illumination observation after the 24-sample live deque rolls over. Bound the cache to 256 target/sensor pairs and require the same HA state-change epoch and causal query/knowledge times. A new visit, missing marker, startup already ON or absent observation cannot borrow an old baseline.
- Renew stateful presence evidence on a genuinely new HA event even when the value remains ON. Keep original state duration, stale-event poll decay, PIR decay, OFF/unavailable handling and causal cutoffs.
- Apply the existing six-second learned OFF confirmation to the hybrid Tiny MLP decision path as well. Sustained OFF and explicit user/preference/experiment paths keep their prior behavior; ON remains immediate.
- Label chart axes, export retained photometry counters, and add source-paired reproductions plus long-stay regression coverage. These checks do not prove the exact contents of the user's HA history or fitted model.

## 0.14.206

- Read cold episode comparisons through compact covering SQLite expression indexes instead of rereading large audit JSON. Preserve complete results, audit validity checks, revision invalidation, transactions and fresh-query fallback if optional indexes are unavailable.
- Give pending routed sensor events priority over due optional Tournament observations, with a configurable maximum of 5000 ms since the last successful observation. Target events, availability/value edges, new policy/schema and failed attempts bypass deferral. Keep foreground control and all Executor guards unchanged.
- Export deferred-for-realtime and retry counters. Keep bounded schedules, storage admission, WAL limits and retention. Initial index creation is a one-time startup cost; Full Rebuild is not needed.
- Add independent-source cold comparison benchmark and regressions for external mutations, rollback, low-space fallback, queued events and complete target labels. Host benchmark results do not establish Pi or physical actuation latency.

## 0.14.205

- Admit the first sensor event without the former default 25 ms debounce. Preserve target-local coalescing and backpressure; custom delays remain configurable.
- Sample optional Tournament candidate observations at a configurable 1000 ms interval. Always admit target events/value/availability changes, new policies/schemas and failed-observation retries. Foreground policy/Executor runs on every admitted event. Candidate context sampling changes; target labels and own-command filtering remain covered.
- Fix entity descriptor sharing when cached candidates retain an older agent configuration object with identical feature semantics. Keep target/property/profile, exact state/history/time, semantic contract, lags and exclusions isolated. Retain full checksum verification on each candidate use.
- Export candidate scheduling counters and per-observation cached descriptor counts. Setting runtime_shadow_observation_interval_ms to 0 restores full candidate cadence.

## 0.14.204

- Share schema-position-independent entity descriptors across candidate policies during one synchronous Shadow observation. Each policy still receives owned vectors, labels and nested metadata.
- Keep strict agent/state/temporal identity, causal timestamp, semantic contract, lag and exclusion boundaries. Bound reuse to 256 entries, discard on scope exit and fall back to fresh computation on mismatch or capacity.
- Preserve full checksum verification per candidate, prequential scoring, post-label learning and promotion gates. No retraining is required.
- Add independent-source parity and component benchmarks; measured host results are not a Raspberry Pi latency guarantee.

## 0.14.199

- Reuse worker-owned SQLite connections for provenance, feature-journal and context persistence while retaining independent transactions and rollback/admission checks.
- Read bounded Tournament event bookkeeping once per observation; refresh on the next observation and publish in-frame state only after commit.
- Compare registry entries by identity and all semantic fields. Timestamp/order changes refresh metadata without rebuilding topology or clearing live presence hysteresis; nested caller mutations remain detectable.
- Report StoragePressure as a throttled runtime pause instead of an agent-error storm. Wake the existing checkpoint worker for WAL pressure, with a one-second attempt floor.
- Before TRUNCATE, allow already-admitted background writers to drain for configurable storage_wal_quiesce_ms (default 100, range 0–500). Preserve zero native busy timeout, incomplete-checkpoint guards, cooldowns and disk/WAL quotas.

## 0.14.198

- Skip timestamp-alignment UPDATE when the Candidate decision is already anchored to Root context time.
- Retain immutable observed Candidate decisions and finalized Tournament episodes in bounded RAM queues (128 items / 4 MiB each); retry writes without replaying predictions or changing episode endpoints.
- Drain on existing workers and explicit shutdown barriers. Export pending evidence and retry counters. RAM-only evidence is lost on abrupt process termination; capacity exhaustion and non-transient failures remain explicit gaps.
- Restrict cooperative WAL rejection to retained batches; native short timeouts still protect unbuffered Tournament observations. Retry drift monitoring with the latest runtime snapshot after transient storage contention.
- Preserve storage admission, features, labels, policy learning and promotion gates. No retraining is required.

## 0.14.197

- Share the bounded observed-pool census through the full production Shadow observation, including outer quality/timing decorators. Nested candidate scopes reuse the same thread-local frame.
- Retain durable ids within one observation, union current pending keys in RAM, and invalidate synchronous counts after new inserts. Fresh schema/promotion reads and the next observation remain independent.
- Add full process-wrapper, nested-scope, pending-growth, exception, limit and thread-isolation regressions plus a paired 96-sensor observer benchmark with exact learning parity.

## 0.14.196

- Coordinate retryable background writes with WAL reclamation before model encoding or SQLite lock waits, retaining complete pending evidence in RAM.
- Preserve native SQLite failures in combined feature-journal drains; retry BUSY quietly while reporting mixed I/O errors.
- Apply StorageRetry cooldown to fast-light and context persistence; producer wakeups cannot bypass it. Reads, explicit durability barriers, active transactions, learning and disk guards retain their contract.
- Add native contention, recovery and storage rollback regressions plus a controlled maintenance-admission benchmark.

## 0.14.195 (2026-10-14)

- Bufor observed_pool liczy wspólny niezmienny obiekt JSON jeden raz dla tego samego wiersza i kolumny w wersji oczekującej oraz zapisie w toku.
- Ogranicza fałszywe przekroczenie limitu RAM i wymuszone czekanie na writer w wątku reakcji agenta. Domyślny limit 16 MiB pozostaje bez zmiany.
- Różne obiekty z równym tekstem i inne wiersze nadal są liczone osobno. Błąd zapisu zachowuje najnowsze pełne liczniki i próbki.
- Diagnostyka pokazuje liczbę współdzielonych obiektów, referencji i uniknięte podwójne naliczenie. Zawiera optymalizację snapshotów z .194.

## 0.14.194 (2026-10-14)

- Snapshoty Shadow zachowują niezmienny model przez referencję, zamrażając jedynie bieżące metadane.
- Zapis JSON współdzieli gotowy fragment zweryfikowanego modelu; checksum i pola bookkeeping pozostają kompletne.
- Fragment JSON i kanoniczne bajty wspólnie mieszczą się w dotychczasowym limicie 64 MiB. Brak miejsca na fragment zachowuje szybką weryfikację i wcześniejszą ścieżkę zapisu.
- Format SQLite, harmonogram zapisu, liczba zapisów, uczenie oraz ochrony dysku pozostają zgodne.

## 0.14.193 (2026-10-14)

- Odczyty SQLite na współdzielonym połączeniu nie powtarzają trzech PRAGMA zajętości bazy po każdym SELECT.
- Świeży pomiar stron przed nowym zapisem oraz po commit/rollback; DDL i mutujące PRAGMA również odświeżają pomiar.
- Liczba sensorów odczytywana raz na pełną obserwację Shadow, razem z odczytami statusu przed i po ocenie. Schemat i promocja pozostają świeże.
- Diagnostyka: liczba pomiarów stron oraz pominiętych pomiarów po samych odczytach.

## 0.14.192 (2026-10-14)

- Niezmienne źródła modeli kontekstowego Shadow w RAM: świeży SHA przy każdym użyciu bez powtarzanej serializacji.
- Limit kanonicznych buforów 64 MiB, 64 modele i 2 MiB na model; zgodny format zapisu oraz bezpieczny powrót do dotychczasowej ścieżki.
- Indeks replay 192 MiB przy limicie workera 768 MiB; większy indeks przejść i podział dostępnej pamięci między workerami.
- Zgodne cechy, predykcje i aktualizacje modeli w porównaniu z .191.

## 0.14.191 (2026-10-13)

- RAM: kompletne statystyki puli sensorów i ich jakości scalane do zapisu co około 30 sekund. Limit domyślnie 16 MiB i 4096 wierszy na bufor, także dla zapisu w toku. Przepełnienie wymusza dotychczasowy zapis do SQLite; brak plików tymczasowych.
- Shadow: liczba sensorów odczytywana raz na obserwację i współdzielona w RAM. Schemat/model pozostają świeże; cache jest usuwany również po wyjątku.
- Weryfikacja modeli: jeden przebieg po memo zamiast dodatkowych kopii i skanów. Świeży SHA kanonicznego JSON i wykrywanie mutacji pozostają przy każdym użyciu.
- Diagnostyka: zajętość i limit buforów RAM, liczba zapisów po przepełnieniu oraz trafienia cache metadanych obserwacji. Jawny zapis i zamknięcie wymuszają opróżnienie buforów.

## 0.14.190 (2026-10-13)

- Correct: klasyfikator binarny startuje od wag, normalizacji i odrzuceń rodzica. Aktualizuje tylko nierozwiązane punkty; wcześniejsze poprawne punkty są chronione przed regresją.
- Ograniczony zbiór poprawnych historycznych decyzji i ostatnich zgodnych obserwacji rodzica/Current zabezpiecza granicę ON/OFF. Niedopuszczalna aktualizacja przywraca klasyfikator rodzica i blokuje bramkę Correct.
- Start: niezatwierdzony stary kandydat z potwierdzoną w porównaniu utratą całej klasy wraca do Correct z zachowaniem rodzica, ID i punktów. Unieważniony wynik offline zapobiega ponownemu wybraniu błędnego dziecka jako bazy.
- Diagnostyka pokazuje rzeczywiste dopasowanie przed korektą, liczbę nowych aktualizacji i próbek stabilizujących. Brak zmian schematu i pełnego treningu dla zgodnego modelu.

## 0.14.189
- Correct sprawdza schemat zainstalowany w runtime, zamiast klasy v11 zachowanej przez wcześniejszy import. Prawidłowy model v12 jest korygowany jako kopia rodzica bez pełnej przebudowy.
- Niezaakceptowany kandydat po błędnym `schema_upgrade_rebuild` wraca do Correct, jeśli jego rodzic ma zgodny model. Zachowane są ID i etykiety; aktywnego treningu ani zaakceptowanego kandydata nie przerywamy.
- Rozszerzenie kontekstu zachowuje wersję cech, klasyfikator Desired, współczynniki odrzuceń i cały ogon obserwacji domu. Replay używa trackera zainstalowanego w runtime.
- Szczegóły w docs/RELEASE_0_14_189_PL.md.

## 0.14.188
- Fragmenty jednego workera współdzielą statystyki trajektorii dla identycznego okna po sprawdzeniu pełnego odcisku danych źródłowych. Zmiany historii, checkpointu, mapowania lub wiarygodności sensorów powodują ponowną budowę.
- Zapytania replay poza RAM rozdzielają nowe zdarzenia i późny odbiór. Używają istniejącego indeksu czasu odbioru, z zachowaniem kolejności oraz limitu próbek.
- Bez nowych indeksów na dysku, zwiększenia limitów RAM, zmiany sensorów, nagród czy cech modelu. Model z .187 może korzystać z Resume.
- Szczegóły w docs/RELEASE_0_14_188_PL.md.

## 0.14.187
- Replay dekoduje powtarzane próbki sensorów przez ograniczony cache w pamięci procesu: do 512 wpisów i 1 MiB jednostek budżetu na tracker. Duże atrybuty omijają cache, a zamknięcie trackera go czyści.
- Klucz obejmuje stan, atrybuty, użytkownika, czas i encję, więc korekty historii i metadane odbioru z FeatureJournal nie używają starego odczytu.
- Dobór sensorów, korelacja jasności, historia, nagrody i modele pozostają zachowane. Aktualizacja nie wymaga Rebuild modelu wytrenowanego w .186.
- Szczegóły oraz lokalny pomiar A/B w docs/RELEASE_0_14_187_PL.md.

## 0.14.186
- Rebuild ocenia ponownie niewyuczony schemat szybkiego agenta, również przy zachowaniu poprzedniego doboru sensorów.
- Automatyczna jasność i stan słońca są oceniane na wejściach obecności przy wyłączonej lampie, przed akcją, w treningowej części historii. Brak dowodu zależności nie dodaje jasności do modelu; jawne wejścia i warunki HA są zachowane.
- Ocena warunków jasności nowych modeli korzysta z pomiaru otoczenia sprzed zapalenia lampy, zgodnie z cechami modelu.
- Lokalne kanały obecności, energii i odległości mają pierwszeństwo przed niepotwierdzoną jasnością. Do 9 sensorów w istniejącym wymiarze 128, bez zwiększania rozmiaru modelu lub retencji.
- Po aktualizacji wykonaj Rebuild wybranego agenta i sprawdź wyniki w Shadow. Szczegóły w docs/RELEASE_0_14_186_PL.md.

## 0.14.185
- Import Recorder współdzieli pomiary pojemności w krótkiej transakcji, z zachowanymi kontrolami wejścia/wyjścia/commit i granicami 50 ms / 1 MiB. Rozmiar pliku jest odczytywany jednym stat(), bez dodatkowego exists().
- Identyczny wynik UPSERT nie przepisuje wiersza historii ani jego rewizji. Zmiany stanu, atrybutów, użytkownika, źródła i czasu odbioru nadal unieważniają cache replay.
- Benchmark względem 0.14.184: pierwszy import 1,086–1,148x, ponowienie 1,300–1,433x; 40% mniej pomiarów miejsca i 74–76% mniej przyrostu WAL przy ponowieniu. Pomiar lokalnego komponentu, nie pełnego treningu na Pi.
- Zachowane partie 128 wierszy, dane, modele, limity i retencja. Aktualizacja i restart, potem Resume, bez Full Rebuild. Szczegóły w docs/RELEASE_0_14_185_PL.md.

## 0.14.166
- Import odpowiedzi Recorder zapisuje najwyżej 128 wierszy w jednej transakcji. Każda partia zwalnia SQLite i Store.lock przed przerwą budżetu treningu.
- Jedno połączenie na import zachowuje osobne commit/rollback. Zapisany fragment przetrwa anulowanie lub późniejszy błąd; ponowienie uzupełnia dane istniejącym UPSERT.
- Zachowane próbkowanie sensorów, końcowy stan grupy, kolejność i pochodzenie danych. Store.archive_batch pozostaje atomowe dla pozostałych użytkowników.
- Nowy ślad history_archive_import podaje liczbę zatwierdzonych wierszy i partii. 12 regresji; pełny zestaw 1977 testów.
- W benchmarku 9600 wierszy z checkpointem w tle: mediana szczytu archive_batch około 112 → 16 ms, przy czasie całego importu 120 → 124 ms na Windows. W Linuksie wystąpiła też próbka 204 ms mimo 128 wierszy; ograniczamy liczbę wierszy, bez gwarancji czasu I/O.
- Aktualizacja i restart, bez Rebuild. Modele, wagi i kontrakt v26 pozostają zgodne.

## 0.14.165
- Wątek HA używa istniejącego Store.connection_session przez czas trwania WebSocket, zamiast otwierać i konfigurować SQLite osobno dla każdego odczytu.
- Każde zdarzenie nadal wykonuje świeże SQL. Transakcje zatwierdzają się i wycofują niezależnie; oczekiwanie na WebSocket nie utrzymuje transakcji ani Store.lock. Połączenie zamyka się przy rozłączeniu, błędzie lub zatrzymaniu.
- 11 nowych regresji na rzeczywistym wątku HA, w tym odczyt zmian z drugiego procesu, brak przypięcia WAL, wcześniejszy commit przy późniejszym rollbacku, izolacja wątków, Candidate i timeoutów. Pełny zestaw 1965 testów.
- Benchmark 32 świeżych zapytań z 9 agentami: dopasowana encja około 47,3 → 22,6 ms, niezwiązana około 20,9 → 0,86 ms, wraz z otwarciem/zamknięciem sesji. Sprawdza pełną zgodność danych i liczbę połączeń 32→1; pomiar komponentu.
- Aktualizacja i restart, bez Rebuild. Trening v26, wagi i kwalifikacja sterowania pozostają zgodne.

## 0.14.164
- CI: gdy pobranie bazowego python:3.13-alpine z Docker Hub się nie powiedzie, runner pobiera tę samą linię obrazu z public.ecr.aws/docker/library/python. Pełne budowanie i testy obrazu nadal są wymagane; domyślny Dockerfile pozostaje bez zmiany źródła.
- Most ręcznych korekt pobiera świeże konfiguracje tylko dla zmienionej encji zamiast wszystkich agentów. Nowy indeks target_entity/created_at; nie dekoduje benchmarków niezwiązanych urządzeń.
- Ten sam filtr ukrytych Candidate i zakres procesu treningowego; wszystkie właściwości urządzenia pozostają obsługiwane. Warunki pochodzenia korekty, kwalifikacji, echa własnej komendy i uczenia wyłącznie Candidate pozostają zgodne.
- Metryka manual_lifecycle_lookup i ślad z encją/liczbą dopasowanych agentów. Odczyt nie korzysta z cache konfiguracji; widzi zmiany zapisane przez inny proces.
- 13 nowych regresji; pełny zestaw 1954 testów. Benchmark porównuje zwracane konfiguracje i liczbę dekodowanych wierszy, z otwarciem połączenia i aktywnym WAL keeperem. Dla syntetycznych 9 agentów: dopasowana encja około 3,5 → 1,3 ms, niezwiązana 3,5 → 0,56 ms; wynik komponentu.
- Aktualizacja i restart, bez Rebuild. Trening v26, wagi, decyzje i kwalifikacja sterowania pozostają zgodne.

## 0.14.163
- Pełny świeży obraz zawartości modelu powstaje przez natywny Pickler z odrzucaniem redukcji niestandardowych, buforów i typów spoza obsługiwanych builtins. Nie ma osobnej pętli Pythona po każdej wadze liczbowej. Bajty obrazu pozostają zgodne z 0.14.162.
- Każda weryfikacja nadal oblicza SHA256 wszystkich kanonicznych bajtów. Pełne porównanie zawartości cache, odłączony snapshot i limit RAM pozostają zgodne; bez cache wyników weryfikacji.
- Osobne metryki context_candidate_features i context_candidate_predict, także przy błędzie fazy, ułatwiają rozdzielenie pozostałych kosztów Shadow.
- 20 nowych regresji; pełny zestaw 1941 testów. Benchmark porównuje pełne SHA i JSON z zamrożonym 0.14.162. Mediany powtórzeń: checksum około 2,2×, zapis JSON Shadow około 1,7–1,8× szybciej; pomiar komponentów.
- Aktualizacja i restart, bez Rebuild. Trening v26, wagi, decyzje i kwalifikacja sterowania pozostają zgodne.

## 0.14.162
- Globalne czyszczenie FeatureJournal wybiera najstarsze niechronione zdarzenia przez indeks; dopiero brakujące miejsca wybiera z chronionych. Bez sortowania całej tabeli z CASE. Jawne rowid zachowuje dotychczasową kolejność remisów received_time.
- Indeks pokrywający received_time/protected_until/event_key oraz indeks wygasania feature_windows. Retencja, limity, kompletne rekordy, okna dowodowe i atomowość transakcji pozostają zgodne.
- Background state puli pomija COUNT, który wcześniej był zaraz zastępowany odczytem ID. Wynik obejmuje unikalne rekordy trwałe i RAM, zachowując świeży odczyt bazy i limit.
- 10 nowych regresji, pełny zestaw: 1921 testów. Benchmark porównuje każdą zachowaną encję zdarzenia z zamrożonym 0.14.161: prune około 5,5–6× szybciej, cały zapis 128 zdarzeń z prune około 2–2,7× szybciej, także z kosztem nowych indeksów.
- Aktualizacja i restart, bez Rebuild. Trening v26, modele, checksum i decyzje pozostają zgodne. Pomiary dotyczą komponentów, nie prognozy całego HA.

## 0.14.161
- Zmiana wartości sensora koduje świeżą historię, lecz wykorzystuje niezmienione JSON przykładów i screeningu. Nowa niezależna etykieta zawsze przelicza oba pola; snapshoty pozostają kompletne i niezmienne.
- Pusta kolejka Correct czeka na sygnał po trwałym zapisie zgłoszenia. Fallback 30 s zastępuje odczyty co 250 ms; wybudzenie i recovery pozostają natychmiastowe. Stop nie czeka na fallback.
- 10 nowych regresji: identyczne trwałe wiersze względem poprzedniej implementacji w trybie synchronicznym i batch, krótkie wizyty, own-command leakage, restart, wybudzenie i stop. Całość: 1911 testów. Benchmark zachowuje identyczne bajty snapshotów; kodowanie całej sekwencji około 5,1–6,2× szybsze.
- Aktualizacja i restart, bez Rebuild. Trening v26, pełna weryfikacja checksum, zasady decyzji i kwalifikacji pozostają zgodne. Wynik komponentu nie oznacza takiego samego przyspieszenia całego runtime.

## 0.14.160
- P0 nie tworzy starszych przycisków Shadow → Control, Wrong decision i Teach, nie podpina handlerów ani nie aktualizuje starego przełącznika. Podstawowy renderer app także oddaje pusty slot akcji. Przyciski należą wyłącznie do aktualnego workflow.
- Wszystkie 21 skryptów z indeksu jest dostępne od uruchomienia HTTP, przed inicjalizacją backendu. W 0.14.159 pobieranie skryptu workflow podczas startu mogło nie udać się przed rejestracją tras, mimo ukończenia DOMContentLoaded.
- Jawna lista nazw JS, istniejąca kontrola trusted client i bramki API pozostają; nie udostępniamy dowolnych plików. Zachowana bariera UI oraz niezależne odczyty Live/status.
- 5 nowych regresji transportu, w tym prawdziwy entrypoint z zatrzymaną inicjalizacją; test P0 zakazuje tworzenia i obsługi dawnych przycisków. Całość: 1901 testów. Aktualizacja i restart, bez Rebuild.

## 0.14.159
- Odczyty statusu, Live i Candidate startują po instalacji kompletu warstw UI. Szybka odpowiedź API podczas pobierania późniejszych skryptów nie tworzy już kart ze starszymi przyciskami.
- Pierwsza karta pokazuje od razu Decision strength i aktualne akcje generacji. Odczyt Live nadal może wyświetlić Current/Desired bez oczekiwania na pełny status serwera.
- Zachowane interwały i pierwsza hydratacja Candidate w ukrytym iframe Ingress. Jednorazowy start blokuje także przedwczesne zdarzenia odświeżania i nie powiela timerów.
- 9 nowych regresji, 1896 testów; zmiana wyłącznie frontendowa. Aktualizacja i restart, bez Rebuild.

## 0.14.158
- Klasyfikator desired-state nie przelicza już kolumn, które dotychczasowy próg wariancji zerował. Wszystkie zmienne cechy i ich oryginalne identyfikatory pozostają; zapis ma nadal pełne wymiary modelu.
- Normalizacja, wagi ON/OFF/przykładów, funkcja celu, 160 kroków, ridge/hinge i częstotliwość fit pozostają. Różnić się może zaokrąglenie redukcji float; testy porównują pełną starą matematykę i decyzje.
- RAM timings rozdzielają dopasowanie klasyfikatora, aktualizację, serializację, całość oceny kandydata i wybór puli. Debug pokazuje liczbę wierszy i rzeczywisty rozmiar macierzy fit. Zachowano predict → score → learn oraz kontrole SHA/epoki.
- 20 nowych regresji, 1887 testów. Benchmark porównuje z pełną ścieżką 0.14.157 bez arbitralnego progu szybkości. Aktualizacja i restart, bez Rebuild. Słabo zmienne macierze korzystają najbardziej; uczenie Shadow nadal wymaga pomiaru na HA.

## 0.14.157
- Zapis partii Shadow do JSON używa kodowania niezmienionej treści candidate_policy z istniejącego cache kontroli modeli. Trafienie nadal wymaga świeżego pełnego snapshotu i dokładnego porównania bajtów; wszystkie bieżące liczniki, checksum i bookkeeping są zachowane.
- Wspólny limit 16 MiB/16 wpisów bez drugiego cache dużych modeli. Format danych JSON i canonical SHA pozostają zgodne; kolejność pól wewnątrz candidate_policy może się zmienić. Legacy payloady zachowują dotychczasową obsługę.
- Diagnostyka RAM shadow_json_encoding_cache rozdziela wykorzystanie kodowania przy zapisie od łącznych statystyk model_encoding_cache. Kolejki, ponawianie po błędzie i bariery commit/restart zachowane.
- 19 nowych regresji, 1867 testów. Syntetyczny benchmark czterech modeli mierzy wyłącznie kodowanie partii; pozostała praca Shadow/I/O nadal wymaga pomiaru na HA. Aktualizacja i restart, bez Rebuild.

## 0.14.156
- Cache kodowania canonical JSON redukuje koszt powtarzanej kontroli dużych niezmienionych modeli. Każde wywołanie nadal porównuje świeży snapshot całej treści i oblicza SHA256 canonical JSON; nie cache'ujemy wyniku weryfikacji.
- Trafienie wymaga dokładnej zgodności pełnych bajtów snapshotu, a nie revision/identity/checksum z nagłówka. Mutacja wag, schematu, próbek czy signed zero zmienia kontrolowaną treść.
- Limit 16 MiB bajtów snapshot+JSON i 16 wpisów; małe payloady/custom typy używają zwykłego kodowania. JSON/checksum/format modeli pozostają zgodne; używane są wyłącznie własne prywatne snapshoty RAM.
- Runtime Debug pokazuje hits/misses/bypasses, bytes/entries i limity cache bez SQL. Benchmark narzędziowy porównuje zimne/ciepłe kontrole i pełną zgodność SHA.
- 19 nowych regresji, 1848 testów. Aktualizacja i restart, bez Rebuild. Zimne lub często zmieniane payloady mogą mieć większy koszt; pozostała praca Shadow nadal wymaga pomiaru na urządzeniu.

## 0.14.155
- Checkpoint WAL działa w osobnym wątku PASSIVE bez Store.lock: zapisujący commit nie wykonuje automatycznego checkpointu, gdy worker jest aktywny.
- Poll co 5 s, próg 1000 stron lub 30 s dla małego WAL; bez oczekiwania na czytelników/writerów. Niedokończony checkpoint jest ponawiany; fizyczny I/O nadal może trwać długo.
- Awaria setup/thread/checkpoint lub zatrzymanie przywraca auto-checkpoint 1000 stron na nowych i ponownie używanych połączeniach. Końcowy checkpoint poprzedza zamknięcie keepera, po final flush.
- Diagnostyka RAM pokazuje stan workera, próby/błędy, rozmiar WAL, skopiowane/pozostałe ramki i czas. Ślad rozdziela checkpoint od transakcji i podaje politykę auto-checkpoint.
- synchronous=NORMAL zachowane; nagła utrata zasilania może cofnąć transakcje od ostatniego checkpointu, a okno zależy teraz od jego harmonogramu/opóźnień I/O.
- 23 nowe regresje, 1829 testów; aktualizacja i restart, bez Rebuild.

## 0.14.154
- Runtime utrzymuje jedno prywatne bezczynne połączenie WAL, aby zwykłe krótkie transakcje nie powodowały ciągłego zamykania ostatniego połączenia i sprzątania WAL.
- Keeper działa query-only/autocommit, nie trzyma snapshotu odczytu i nie jest współdzielonym połączeniem dla zapytań aplikacji. Automatyczny checkpoint pozostaje włączony; końcowe flush poprzedzają jego zamknięcie.
- Runtime Debug pokazuje stan keepera oraz zaległości/błędy istniejących kolejek provenance, journal cech i fast-light bez SQL podczas eksportu.
- Nowy ślad otwierania sesji zachowuje również błędy przygotowania połączenia, wcześniej widoczne tylko jako pominięta ocena Shadow. Transakcje rozdzielają przygotowanie, SQL, commit i close.
- 16 nowych regresji, 1806 testów; aktualizacja i restart, bez Rebuild.

## 0.14.153
- Okresowe zapisy kontekstu, historii, provenance, cech i fast-light oraz sprzątanie kopii kandydatów używają 250 ms busy timeout SQLite. Retry zachowuje oczekujące partie; końcowe i jawne bariery trwałości zachowują dotychczasowe oczekiwanie.
- Opcjonalna ocena Shadow używa tej samej krótkiej polityki; błąd pomija ocenę, jest oznaczony w śladzie i nie zmienia wykonanej decyzji championa.
- Automatyczny flush diagnostyki także ma krótki timeout: raportowanie błędu SQLite nie czeka kolejnych 30 s, zachowuje komunikat w RAM i partię do retry.
- Odczyt metadanych z RAM nie czeka na blokadę trwałego Store. Nowa wartość trafia do cache dopiero po udanym commit.
- Runtime Debug zachowuje osobno ostatnie 64 błędne lub długie operacje, także aktywne przy zatrzymaniu logowania. Transakcje pokazują miejsce wywołania, wersję SQLite, timeout i kod błędu bez treści SQL/danych.
- Połączenie jest zamykane także po błędzie przygotowania PRAGMA. Reużycie połączeń zachowuje niezależne transakcje; nie mierzy czasu bezczynnej sesji jako zapisu.
- 17 nowych regresji; aktualizacja i restart wystarczą, bez Rebuild.

## 0.14.152
- Checkpoint modelu domu nie trzyma blokady sensorów podczas zapisu SQLite; nowe obserwacje pozostają w bieżącym modelu.
- Pula sensorów i statystyki jakości zapisują pełne, skumulowane snapshoty w tle. Liczniki nie usuwają historycznych próbek, także krótkich wizyt.
- Wynik nauki kandydatów budzi writer zamiast wymuszać zapis w wątku kolejnej decyzji. Format modeli i bramki kwalifikacji pozostają zgodne.
- Historia Current/Desired przyjmuje nowe rekordy podczas wolnego zapisu, zachowuje kolejność przy retry i jawnie liczy przepełnienie.
- Shutdown zapisuje oczekujące snapshoty. Runtime Debug pokazuje stan buforów i czas zapisu wraz z oczekiwaniem na Store.
- Nominalne okresowe flush co 5 s; przy nagłej utracie zasilania ostatnie niezapisane obserwacje Shadow mogą nie przetrwać. Aktualizacja nie wymaga Rebuild.

## 0.14.151
- Walidacja kandydatów używa tej samej stałej tożsamości championa co metryki Context Tournament; zwykłe starzenie wag i aktualizacja online nie wymuszają odbudowy kandydata.
- Cache jest związany z rewizją i checksumą sprawdzonego źródła. Starzenie runtime zachowuje instancję; inny poprawny payload wymusza odtworzenie, także przy tej samej rewizji.
- Przywrócona nauka z kolejnego niezależnego wyniku po starzeniu championa lub kandydata. Dane z innego championa nadal są odrzucane.
- Nowy pomiar context_candidate_load i ślady context_candidate_cache pokazują hit, restore i rebuild.
- Zachowane checksumy, reset po zmianie schematu/epoki, bramki promocji i format modeli. Bez Rebuild.

## 0.14.150
- Obserwacja challengera tworzy szybki, odłączony snapshot w RAM; kanoniczny JSON powstaje dopiero podczas zapisu w istniejącym writerze.
- Kolejne aktualizacje tego samego challengera łączą się w ostatni pełny snapshot z kompletem głosów i przykładów.
- Blokada kolejności flush chroni nowszy trwały zapis przed starszą partią z wątku tła. Błąd kodowania lub SQLite zachowuje partię do retry.
- Nowe metryki: context_shadow_snapshot, context_shadow_json i context_candidate_validation. Checksumy kandydatów pozostają obowiązkowe.
- Zachowane wymuszone zapisy po niezależnym wyniku, format modeli JSON i rewizja treningu. Bez Rebuild.

## 0.14.149
- Zwykła obserwacja kontekstu bez aktywnego probation nie eksportuje całego modelu na potrzeby ewentualnego rollbacku.
- Snapshot poprzedniego modelu powstaje po kwalifikacji promocji, bezpośrednio przed migracją; błąd snapshotu zatrzymuje zmianę.
- Kandydat ma jedno pełne sprawdzenie checksumy na ocenę. Cache nie pomija weryfikacji integralności.
- Runtime Debug mierzy koszt wymaganych snapshotów przez context_probation_snapshot.
- Zachowane reguły promocji, prequential scoring i rollback. Aktualizacja nie wymaga Rebuild.

## 0.14.148
- Obserwacja kontekstu używa jednego połączenia SQLite na przebieg, zachowując osobne zatwierdzanie i wycofywanie operacji.
- Jakość wszystkich sensorów zapisywana jest zbiorczo przed oceną promocji schematu.
- Liczniki dostępności nie serializują ponownie niezmienionej historii; nowe sygnały i przykłady nadal zapisują pełny stan.
- Szybki odczyt liczby sensorów nie przebudowuje ich pełnych podsumowań jakości.
- Zachowane próbki, głosy i zapisy wymagane przed przekazaniem sterowania. Rebuild nie jest wymagany.

## 0.14.147
- Sensor Tournament zapisuje pełną pulę obserwacji jedną atomową transakcją zamiast osobnego zapisu dla każdej encji.
- Ocena powtarzalności przeliczana jest po nowym niezależnym przykładzie, a nie po każdym zdarzeniu radaru.
- Diagnostyka mierzy pełną obsługę agenta, obserwację Shadow kontekstu i zapis puli, również po przygotowaniu ActionIntent.
- Liczba głosów, przyczynowość uczenia i reguły sterowania są zachowane. Aktualizacja nie wymaga Rebuild.

## 0.14.146

- Route learned predecessor/competing-branch presence events to the target agent, invalidate routing on new paths, and refresh active 1/3/5 s forecasts after one second.
- Resolve unassigned paired-automation radar areas with audited, conflict-aware device/channel-family fallback; numeric energy remains activity, never presence truth.
- Build bounded causal room statistics during training without a manual home backfill; preserve receive-time causality and rewind isolation.
- Expose trajectory event sources and inferred mapping origin in diagnostics. Full Rebuild required (`shared-home-intents-v26`).

## 0.14.145

- Trening kotwiczy zmiany radaru dopiero w chwili odebrania próbki, bez używania przyszłych danych.
- Poprawne krótkie wizyty, w tym mycie rąk, pozostają przykładami ON; nie dodajemy odrzucania ich z powodu samego czasu trwania.
- Utrzymanie ON uczy się również na krótkim spadku energii wewnątrz zaakceptowanego pobytu, z ograniczonym łącznym budżetem próbek.
- Wykres Current uwzględnia obserwacje oczekujące na zapis, bez wymuszania zapisu do SQLite.
- Bieżące Current/Desired nie korzystają z dodatkowego cache; karty odświeżają się co około 0,5 s, a Correct ma zatrzymywalny tryb Na żywo.
- Eksport zawiera ostatnie sygnały i rzeczywiste decyzje nawet bez punktów Correct.
- Regresja sprawdza także wejście i utrzymanie światła podczas rzadkich wizyt trwających 12 sekund przy innej odległości radaru.

## 0.14.144

- Rebuild rezerwuje kanały radaru automatyzacji przed starymi skorelowanymi sensorami.
- Trening w osobnym procesie otrzymuje aktualne informacje o automatyzacjach i instaluje selektor używany przez Live.
- Brak wpisu urządzenia/obszaru nie blokuje rozpoznania dokładnie pasujących kanałów jednego radaru.
- Migracja schematu zachowuje kontrakt cech oraz dopasowuje współczynniki, próbki i kary klasyfikatora ON/OFF.
- Eksport diagnostyczny pokazuje wersję aplikacji, kontrakt cech i gotowość klasyfikatora.

## 0.14.143

- Learn binary desired state from accepted weighted labels rather than ranking only positive per-action utility on numeric radar contexts. Bound fitting and training memory; preserve support/calibration and rejected-action penalties.
- Apply radar units, centered source metadata, occupancy quality and ambient photometry to the actual shipped relay training/live observation contract. Preserve old feature contracts on load; upgrade only empty rebuild seeds.
- Extend automatic automation context with bounded same-device radar channels; respect explicit inputs and schema limits.
- Require frozen interior-dwell ON/OFF validation with one vote per completed dwell. Compare Ridge and TinyMLP on identical full episodes and gate maintenance separately.
- Display maintenance diagnostics and publish a real isolated worker regression benchmark. Training revision v23; explicit Rebuild required.

## 0.14.142

- Recognize LD2410 Still/Static Target presence even without occupancy device class.
- Reserve core local radar channels before per-gate energy and generic context.
- Preserve observed light ON training intervals across motion dropouts unless persistent absence is confirmed.
- Normalize distance consistently across cm/m/mm without saturating room-scale features.
- Require same-device moving OFF before Still Target OFF can certify absence.
- New training revision requires Train/Rebuild. Added seven radar regression tests.

# 0.14.141 — 2026-10-05

- Add bounded, checkpointed conditional pattern evidence based on causal selected-sensor context, with one vote per action/day/context and a three-independent-day warm-up. Downweight inconsistent automatic demonstrations while preserving explicit user exceptions and a minority floor.
- Score fast-light outcomes against local persistent occupancy: occupied OFF is negative, verified vacancy across an ON dwell is negative, conflicting sensors are unknown, motion OFF alone never proves vacancy, and sensing gaps disable negative vacancy attribution.
- Persist quality counters and bounded pattern memory with normal per-chunk model checkpoints; outcome availability strictly gates pattern queries to prevent future evidence leaking into earlier decisions.
- Add independent synthetic baseline/learned-policy rollouts for stationary occupancy, false motion, departure, sensor failure and rare explicit needs, with per-scenario regression gates. These test shipped learning components, not household performance or physical dispatch.
- Publish versioned repository/add-on ZIPs and checksums only after all main CI gates succeed.

- Treat recognized automation and unknown history as weaker demonstrations than explicit user evidence; keep upstream cues weaker and own-command echoes excluded.
- Treat later human light changes inside a configurable 90-second window as ambiguous rather than rewarding the previous automatic state. Persist the event but skip neutral training/benchmark updates, including sparse long memory.
- Use actual target dwell for correction attribution; a sensor-truncated persistence interval cannot manufacture an earlier human override.
- Exclude rejected/neutral historical actions from Candidate Correct's regression reference labels.
- Bump the semantic training revision to v21. Existing models require explicit Train/Rebuild to acquire the new learning behavior; no feature schema change.
- Add a Polish development plan and 12 quality regressions, including a real isolated Ridge/TinyMLP replay. Initial reliability weights are provisional, not calibrated household preferences.

# 0.14.140 — 2026-10-05

- Inventory the remaining shipped feature-owned `Handler.do_GET/do_POST/do_DELETE/static` overlays outside the already migrated Workflow/Correct/Explore/Confidence and queue transport.
- Move manual-feedback, Candidate UI/list, Candidate Teach-RL status/train, generation history/comparison, Candidate live snapshots, fast `/api/live` and Candidate discard to named `ExplicitRouteRegistry` routes.
- Restore Candidate Teach-RL ownership above the lower-priority queue compatibility routes, preserving Candidate-aware status and Candidate build admission.
- Add runtime HTTP contract v4 `CONTINUE`: a higher-priority explicit compatibility guard can continue to the next matching explicit route, while `FALLTHROUGH` still delegates immediately to the captured compatibility Handler.
- Preserve the Candidate-before-rebuild safety rule on `DELETE /api/agents/{id}/learning`; an active Candidate returns 409, otherwise the request continues to the existing queue full-rebuild route.
- Disable Candidate/Live Handler mutations only in shipped final composition through `_final_explicit_http_only`; standalone/test installers retain legacy wrappers by default.
- Remove the import-time manual-feedback static wrapper before the final HTTP server binds; keep `manual_feedback.js` available through the base native static bootstrap and make the explicit route authoritative once runtime composition is ready.
- Keep only lifecycle/diagnostic `Handler.status_payload` decorators as remaining Handler-class debt; they are not route fallbacks and are deferred to a separate stage.
- No reward, policy, Candidate learning/qualification, ActionIntent, Executor or physical Control authority changes.

# 0.14.139 — 2026-10-05

- Move shipped Agent Workflow POST mutations from Handler wrappers to named `ExplicitRouteRegistry` routes.
- Route Autonomous, Correct label add/undo and Change decision through the final explicit router while preserving their existing 200/202/409/500 semantics.
- Keep final Correct commit admission owned by `WorkflowRequestQueue`: `POST /api/agent-workflow/{ref}/correct` still returns durable/idempotent 202 acceptance and Candidate orchestration remains asynchronous.
- Move `GET /api/agent-workflow-requests/{request_id}` status polling to the explicit router as part of the same durable request transport.
- Move `POST /api/agent-workflow/{ref}/explore` to an explicit route with unchanged generation-aware Explore orchestration.
- Disable legacy Workflow/Explore POST and WorkflowRequestQueue GET/POST wrappers only in final composition; standalone/test installs keep legacy HTTP behavior by default.
- Remove the Workflow/Explore POST compatibility item from the final runtime legacy-overlay descriptor.
- Add regressions proving durable Correct ownership, URL decoding, mutation status codes, request-status 404 behavior and final-composition POST-wrapper opt-out.
- No reward, policy, Candidate, Correct learning semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.138 — 2026-10-05

- Move shipped Agent Workflow GET/static ownership from Handler wrappers to named `ExplicitRouteRegistry` routes.
- Serve `/agent_workflow_ui.js`, workflow status, generation-aware Correct history/point and Explore status through the final explicit router.
- Keep optimized Correct history authoritative by routing through the current `manager.workflow_correct_history` / `workflow_correct_point` methods after the generation-history installer has replaced them.
- Preserve `compact=1` Correct transport on the migrated explicit route.
- Disable legacy GET wrapping for Workflow, generation Correct and Explore only in final composition; standalone/test installations retain their previous compatibility wrappers by default.
- Remove the final Confidence UI Handler/static injector from shipped composition. The current native `index.html` already loads `confidence_contract_ui.js`; the asset itself is now an explicit static route.
- Keep Workflow and Explore POST compatibility handlers unchanged for a later mutation-route migration.
- Add explicit-dispatch regressions for Workflow UI/status, optimized compact Correct history, Correct point, Explore status and Confidence UI plus final-composition source guards.
- No reward, policy, Candidate, Correct learning semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.137 — 2026-10-05

- Remove queue-owned `Handler.do_POST`, `Handler.do_PATCH` and `Handler.do_DELETE` compatibility wrappers from `queue_main.py`.
- Register Teach-RL mutations/training, normal train/resume, queued-edit PATCH protection, learning rebuild and queued-delete protection as named `ExplicitRouteRegistry` routes.
- Extend the explicit HTTP contract with `FALLTHROUGH`: migrated compatibility guards can conditionally delegate to the captured base Handler without reintroducing monkeypatch ownership.
- Preserve existing explicit-route precedence by registering queue compatibility routes at a deliberately low priority.
- Register queue mutation routes before base runtime initialization so Teach-RL keeps its historical early-runtime protection; train/resume and guards explicitly fall through while TrainingQueue is absent.
- Preserve DELETE semantics: active training blocks deletion, queued work is cancelled before delegation, and `/learning` continues to enqueue a full rebuild.
- Remove queue HTTP method overlays from the final runtime composition legacy list; queue_main now retains only lifecycle and status-payload enrichment.
- Add regressions for FALLTHROUGH delegation, source ownership, early queue absence, Teach-RL mutation behavior, train admission, PATCH blocking, DELETE blocking/cancellation and learning rebuild.
- No reward, policy, Candidate, Correct, training semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.136 — 2026-10-05

- Remove the queue-owned `Handler.do_GET` compatibility wrapper from `queue_main.py`.
- Register `/queue.js`, Teach-RL history/point/status and queue-aware `/api/agents` as named `ExplicitRouteRegistry` GET routes.
- Register those routes only after `TrainingQueue.start()`, preserving the historical early-start HTTP fallback before the queue becomes authoritative; standalone `queue_main` installs the same explicit dispatcher if final composition is absent.
- Keep trusted-client/runtime requirements and Teach-RL error semantics unchanged.
- Refresh the runtime transport descriptor after late queue-route registration so diagnostics expose the actual final route set.
- Narrow the remaining queue HTTP legacy surface to mutating POST/PATCH/DELETE routes; those are intentionally deferred to a later stage.
- Add isolated route-dispatch regressions plus a source guard preventing reintroduction of `queue_main` `do_GET` ownership.
- No reward, policy, Candidate, Correct, ActionIntent, Executor or physical Control authority changes.

# 0.14.135 — 2026-10-04

- Remove direct feature ownership of the `Engine.process_agent` monkey-patch across Manual Feedback, Context Tournament, Teach-RL rebenchmark, Candidate observation, Provenance, Observation and Tiny MLP Shadow.
- Add a named `process_agent_pipeline` registry as the single owner of the complete shipped process-agent wrapper stack and its integrity checks.
- Preserve the established inner→outer installation order: Manual Feedback → Context Tournament → Teach-RL rebenchmark → Candidate → Provenance → Observation → Tiny MLP Shadow, and therefore the exact reverse call-entry order.
- Preserve Candidate observation semantics: Candidate before-hook → lower process stack → Candidate after-hook whenever the root has an active Candidate lineage.
- Add an inactive-Candidate fast bypass: when the generation-aware active-root index is available and a Live agent has no retained Candidate lineage, Candidate observation hooks are skipped entirely.
- Keep standalone/legacy compositions compatible: if no active-root index is installed, the historical always-observe behavior remains unchanged.
- Fail fast when `engine.process_agent` is replaced outside the named pipeline or when final composition order drifts.
- Expose the process-agent pipeline snapshot in the final runtime composition contract and remove the Candidate process wrapper from the remaining-legacy-overlay list.
- Add regressions for complete wrapper ordering, idempotence, direct-overwrite detection, inactive fast bypass, active before/base/after ordering, safe index-failure fallback, named registration of all shipped layers and an AST guard forbidding direct process-agent assignment outside the pipeline; the byte-for-byte retained `manual_feedback_legacy.py` compatibility module is the sole explicit source-only exception.
- No reward, policy, Correct, Candidate qualification, ActionIntent, Executor or physical Control authority changes.

# 0.14.134 — 2026-10-04

- Add a named, verifiable composition contract for `Engine.on_state_changed`.
- Register the four shipped event layers explicitly in their existing inner→outer order: Manual Feedback Lifecycle → Candidate Shadow → Provenance → Observation Contract.
- Preserve every existing wrapper body and event-processing semantic; this release changes composition ownership, not learning or Control behavior.
- Make duplicate named wrapper registration idempotent and reject direct/unregistered `engine.on_state_changed` replacement once the named pipeline is active.
- Assert the exact event-layer order immediately after the characterized base stack and again after final runtime composition, before workers become authoritative.
- Expose a runtime composition snapshot with install order, call-entry order, layer count and top-handler integrity.
- Add regressions for entry/exit ordering, duplicate install, direct overwrite detection, wrong-order rejection and shipped source registration.
- No reward, policy, Candidate qualification, Correct semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.133 — 2026-10-04

- Add optional `compact=1` transport to generation Correct history; legacy callers retain the existing JSON response unchanged.
- Encode compact chart series as `pairs_v1` `[timestamp,value]` rows and omit duplicate top-level observed point arrays from compact responses.
- Make the Correct UI request compact transport and normalize it back to the existing browser series shape before rendering, preserving chart, zoom, inspection and saved Correct semantics.
- Gate compact transport size in the deterministic Correct benchmark at less than 45% of the legacy wire payload for every tested history size.
- Align the Raspberry Pi 4 Stage-9 release gate with the shipped adaptive training runtime: up to two isolated training workers are valid while CPU, RSS and MemAvailable safety gates remain unchanged.
- Update Stage-9 documentation for the adaptive 1–2 worker contract.
- No reward, policy, Candidate, Correct labeling/training semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.132 — 2026-10-04

- Harden deferred provenance persistence: a failed Shadow decision batch is restored to RAM and retried instead of being lost after the queue was cleared.
- Replace the 8192-event provenance drop policy with a soft overload threshold. Saturation now attempts a bounded synchronous flush and preserves new events in RAM when SQLite is temporarily unavailable, protecting the own-command replay exclusion boundary.
- Bound normal Shadow decision buffering at 8192 rows with overload-only synchronous backpressure; failed overload writes remain queued rather than disappearing.
- Make the provenance writer fair under large event backlogs by limiting each background event turn before flushing deferred decisions and acknowledgements.
- Harden FeatureJournal overload behavior so failed synchronous observation/window persistence is requeued instead of surfacing into HA event ingestion.
- Expose explicit full-drain hooks and writer thread handles for provenance and FeatureJournal.
- Reorder shutdown into a durability barrier: stop event/history producers, drain in-flight executor work, wake and join deferred writers, then force final archive/provenance/feature/event persistence.
- No reward, policy, Correct, Candidate, training semantics, ActionIntent, Executor or physical Control authority changes.

# 0.14.131 — 2026-10-04

- Speed up warm restart/full UI readiness without changing policy, reward, Candidate or Control semantics.
- Replace the old startup inference rule that waited for a completely quiet HA event loop. Realtime events keep priority, while cold target warm-up fills only free bounded inference-worker slots until every active target has been scheduled once.
- Make `/api/status` use lightweight agent configuration rows instead of cold `COUNT/AVG` aggregation over feedback and historical-experience tables.
- Keep detailed counters in `/api/agents`, but aggregate each feedback/history table once per read rather than running correlated aggregate subqueries once per agent.
- The frontend temporarily shows predictive-experience totals as pending, then hydrates them from the detailed agent response without another database query.
- Expose per-phase startup timings and startup warm-up target counts so Pi startup can be profiled directly from diagnostics.
- Add `startup_warmup_targets_per_tick=2`; the effective admission remains capped by currently free inference-worker slots.

# 0.14.130 — 2026-10-04

- Speed up full selected-agent training without shortening the 7-day replay window or changing Ridge reward/feature semantics.
- Keep durable Ridge/model/benchmark checkpoints every 6 hours for rollback and exact continuation, but defer optional TinyMLP supervised training/tournament to the final checkpoint of one persistent worker sequence.
- Retain a bounded TinyMLP training-row buffer across logical chunks; reset it automatically if the observation schema/mask/action contract changes. The final tournament still uses the exact final-chunk paired holdout for Ridge vs MLP.
- Persist successful Home Assistant Recorder coverage as a bounded performance watermark. After an add-on restart, explicit Train/Rebuild reuses the local archive and requests only the configured overlap plus the missing tail instead of downloading the same seven-day ranges again.
- Recorder coverage is non-semantic cache state: corrupt/missing metadata falls back to the existing authoritative Recorder refresh path, and failed/skipped slices are never marked covered.
- Bump the isolated training contract to `shared-home-intents-v20`; physical-control safety gates remain unchanged.

# 0.14.129 — 2026-10-04

- Restore the intended Candidate isolation contract: **Create Candidate never rebuilds the Live parent because its feature schema is old**.
- Candidate still starts from the exact direct-parent snapshot. If that copied model uses an obsolete feature contract, only the hidden Candidate is routed through `schema_upgrade_rebuild` and rebuilt from history under the current schema.
- Saved Correct points remain durable on the parent and are synchronized into the Candidate rebuild; they do not need to be marked again.
- A Candidate left `Failed` by 0.14.127/0.14.128 with `Live policy feature schema is incompatible with this release` is automatically requeued in place as `schema_upgrade_rebuild` on startup.
- Remove the 0.14.128 automatic Live rebuild/waiting request path and the `Repair & Create Candidate` UI.
- Live keeps serving its existing model until an explicitly validated Candidate is promoted. Promotion remains the only workflow that replaces the Live generation.
- Candidate historical qualification and the offline gate still run before future A/B evidence can make the Candidate promotable.

# 0.14.128 — 2026-10-03

- Fix the `Live policy feature schema is incompatible with this release` dead-end when creating a Candidate from saved Correct points.
- `Create Candidate` now performs one-click recovery when the Live model is on an obsolete feature schema: it retires only the Candidate that failed on this exact schema guard, queues an explicit Live rebuild, waits durably, then automatically resumes Candidate creation.
- Correct points are not lost. If the failed Candidate had already marked its Correct operation as committed, that operation is reopened so the same labels become pending again instead of asking the user to mark them a second time.
- The durable Correct request gains a `waiting` state and keeps the same request ID across the potentially long Live rebuild.
- A schema-failed Candidate card shows **Repair & Create Candidate** and routes the recovery through the Live root.
- Correct fingerprints deliberately exclude the mutable input schema, so changing selected features during the Live rebuild does not invalidate saved target corrections.
- Other active Candidates are never auto-discarded, and no new physical-control authority is introduced.

# 0.14.127 — 2026-10-03

- Integrate all remaining open RC work from PRs **#235, #236 and #239** on top of the deployed 0.14.126 line.
- Add causal replay for paired Home Assistant `numeric_state` automations: fast binary agents can anchor historical ON/OFF behaviour to the real numeric threshold crossing, including `for:` hold time, instead of treating arbitrary non-zero radar values as occupancy.
- Stop numeric radar distance/energy channels from acting as boolean occupancy transition clocks; they remain available as continuous context features.
- Add a safety guard for Correct: if the Live policy still uses an incompatible feature schema, child Candidate training is rejected until explicit Live Train/Rebuild; existing Correct points remain stored.
- Make decoded persisted policy snapshots immutable inputs by copying mutable numeric arrays on cold policy construction.
- Add read-only automation-source diagnostics to Correct debug export so wrong/missing HA area mapping can be inspected without granting occupancy authority.
- Require the frozen holdout gate for automation-backed fast targets during qualification.
- Package publishing now waits for the full test matrix, and package verification explicitly requires `fast_automation_replay.py`.
- No new physical-control authority is introduced by these changes.

# 0.14.126 — 2026-10-03

- Decouple **collecting Correct points** from Candidate training: saving a point is persistence-only and can be repeated across sessions without starting a long build.
- Add a separate **Create Candidate** action on Live and Candidate cards. It shows active/new Correct counts and asks for confirmation before the expensive training request is queued.
- Keep Candidate creation idempotent through the existing durable workflow request ID, so a lost/ambiguous HTTP response does not silently enqueue a second build.
- Count only points added after the previous committed build as pending. For Candidate generations, inherited parent labels remain cumulative training evidence but are not misreported as new points.
- Preserve parent-generation safety: the parent model is not changed by saving Correct points or by building the child Candidate.
- Existing Correct labels remain retained. This release does not silently rewrite an incompatible Live feature schema.

# 0.14.125 — 2026-10-03

- Restore semantic **OFF / ON** labels for light agents whose controlled property is `brightness_pct` but whose live Current/Desired values are endpoint-only (0% / 100%).
- Keep real dimming visible: as soon as Current or Desired contains an intermediate brightness value, the UI stays numeric instead of collapsing it to ON/OFF.
- Apply the same rule to Candidate Current/Desired cards so parent/child comparisons do not regress to raw `0.0 / 100.0` for binary light behaviour.
- Add an IKEA/TRÅDFRI-style frontend regression covering both endpoint-only binary behaviour and an intermediate 35% brightness case.
- UI-only change: no RL, reward, training, action selection, Home Assistant service call or physical-control semantics changed.

# 0.14.124 — 2026-10-03

- Add an observer-only false-activation episode contract for fast binary ON decisions: `confirmed_use`, `suspected_false_activation`, `verified_false_activation`, or `unknown`.
- Keep weak evidence safe: cross-area activity without independent local confirmation is diagnostic only, stays below the Automatic Correct trusted threshold and never creates reward or directly updates a policy.
- Preserve Manual Correct / explicit target reversal as authoritative evidence. A verified reversal of an ON action can mark the episode as `verified_false_activation` while retaining the existing exact-target reward provenance.
- Use a short causal observer window (up to 4 s before the action and 12 s after it), separate from the existing 90 s reward window, so unrelated later household motion is not attributed to the light activation.
- Reject circular confirmation: a binary presence channel from the same physical radar/device as a local raw activity trigger cannot confirm that trigger as real room use.
- Persist false-activation evidence and counts in Automatic Correct diagnostics and expose them in the agent UI as observer-only / no-reward data.
- Derive bounded suppressor feature evidence from at most the latest 512 classified episodes. Repeated suspected evidence or one user-verified episode can make a cross-area sensor structurally relevant for the next Train/Rebuild.
- When a strong suppressor (score ≥ the existing fast causal threshold) is missing from an existing wildcard fast-agent schema, Rebuild drops only the preserved schema seed and runs the established broad context screen so the sensor can enter the model naturally. Other agents keep the existing cheap schema-preserving rebuild path.
- No new physical-control authority, no direct OFF learning from suspicion, and no realtime history/SQLite scan were added.
- Validation gate: expanded suite has 1546 tests; release is merged only after Python 3.11/3.13, image smoke and the existing full benchmark pipeline are green.

# 0.14.123 — 2026-10-01

- Bind the 0.14.122 persistent continuation seed cache to the exact version of the target rows that produced it. Each `entity_history` mutation now receives a durable cross-process `mutation_revision`.
- Before reusing a continuation seed, compare the exact target overlap fingerprint `COUNT + MAX(mutation_revision)`; any late INSERT or UPDATE inside the overlap forces the established SQLite fallback.
- Capture the fingerprint from the same streamed rows used to build the seed, closing the race where a Recorder/backfill row arrives after the replay cursor passed but before cache publication.
- Keep newer target events outside the overlap cacheable, so the safety guard does not turn normal household activity into global cache invalidation.
- Cover legacy/raw SQL INSERT/UPDATE paths with defensive revision triggers.
- Add regressions for late INSERT, `ON CONFLICT UPDATE`, unaffected rows outside the overlap, raw SQL INSERT/UPDATE and the source contract.
- Validation before release bump: Python 3.11 and 3.13 full suites green, image build/smoke green, and the full benchmark pipeline including HA ingress, Correct, stateful replay and persistent worker green.

# 0.14.122 — 2026-10-01

- While the persistent worker is already replaying a chunk, pre-reduce target rows from the *next* overlap window into the exact legacy open-dwell seed. The following 6-hour checkpoint can reuse that tiny seed directly instead of re-reading and re-reducing the same SQLite rows.
- Keep the continuation cache process-local and constant-size: only the pre-reduced seed row/value per agent plus its exact overlap window and source-row count are retained. Cache reuse requires the exact agent/target/property/deadband scope and exact requested window; restart, scope changes or non-monotonic ranges fall back to the established SQLite scan.
- Preserve the existing continuation semantics by running the same reducer over cached rows: rows at the boundary remain invisible, duplicate target values obey the same deadband rule, and the seed is rebuilt under the current chunk's policy/schema before learning resumes.
- Continue refreshing provenance for the exact selected seed history id, preserving the 0.14.121 own-command exclusion contract.
- Add Diagnostics counters for continuation cache hits, SQLite fallback loads, rows reduced and target rows whose SQLite re-read was avoided.
- Add regressions for reducer parity, boundary exclusion, empty-overlap cache hits, coverage/scope fallback, cleanup and session-profile aggregation.
- Validation: **1531 tests green** on Python 3.11 and 3.13; image build/smoke, stateful continuation parity benchmark, persistent-worker gates and Stage 18 product runtime are green.

# 0.14.121 — 2026-10-01

- Accelerate the complete selected-agent persistent training sequence without changing reward semantics, feature construction, validation boundaries, policy update order, Correct, Candidate, Executor or physical-control authority.
- Keep the durable historical-experience id set in the persistent worker and reuse it across logical 6-hour checkpoints. Newly accepted ids enter the session cache only after the batched SQLite write succeeds; excluded `own_command` rows remain chunk-local exactly as before.
- Keep target provenance in one monotonic in-memory window. Overlapping chunks reuse the already-covered range and query only the uncovered tail; target-scope changes or backwards ranges force an exact full reload. Continuation seed transitions are refreshed explicitly by history id so late durable provenance cannot weaken the existing `own_command` exclusion boundary.
- Add granular training timers for tracker construction, dedup/provenance loading, TinyMLP finalization, held-out folding, policy serialization/persistence, benchmark persistence and qualification.
- Extend persistent training session profiling with dedup/provenance transport counters so Diagnostics can separate replay math from repeated persistence overhead.
- Add regressions for one-time experience-id loading, incremental provenance extension, backwards/scope-change fallback, cleanup, and session-profile aggregation.
- The 6-hour checkpoint/rollback contract remains intact in this release; the next optimization can therefore target persistent tracker state or TinyMLP finalization using measured on-device timings.

# 0.14.120 — 2026-10-01

- Speed up selected-agent Train/Rebuild without changing reward, feature semantics, validation boundaries or policy update order.
- Keep the bounded **exact historical feature snapshot cache** alive for the complete persistent worker sequence instead of discarding it at every 6-hour logical checkpoint. Cross-chunk hits are allowed only when the existing strict key matches policy/schema/mask, exact causal entity revisions and Home Context revision.
- Preserve the old per-chunk feature-cache diagnostics by reporting counter deltas while also exposing session totals, reuse state and final cache hit/build/eviction statistics.
- Skip the redundant full-archive range `COUNT` on chunks whose feature schema is already authoritative; chronological replay continues to count and stream only the selected agent's target rows.
- Raise shipped non-semantic batching defaults from **16 → 64 archive rows** per forced scheduler checkpoint and **128 → 256 historical experiences** per persistence transaction. The 85% cooperative duty target, 35 ms continuous-work slice, realtime preemption, WAL durability and rollback contract remain unchanged.
- Add a bounded **persistent training session profile** aggregating all logical chunk timings/counters and the five slowest chunks. Completed per-agent profiles remain available in Diagnostics after the lightweight training session object is released.
- Add 0.14.120 regressions for session profiling, persistent cache cleanup, non-semantic batch tuning and shipped configuration alignment.
- Expected full suite after adding these regressions: **1517 tests** on Python 3.11 and 3.13; final release status is confirmed by CI before merge.

# 0.14.119 — 2026-10-01

- Fixed a restart regression in process-isolated agent training: the child trainer now installs the same Observation Contract v12 / Policy v11 used by the realtime parent before it constructs HistoryManager or any policy.
- Previously, a clean isolated worker could persist the repository defaults (Policy v10 / Schema v11). The just-trained agent could appear usable in the running process, but the next app restart correctly classified that durable model as incompatible and changed the agent to `needs_retrain` / Paused.
- Added an actual subprocess regression assertion that a worker-published model is Policy v11 / Schema v12 and remains Qualified + Shadow after a fresh Store plus observation-contract migration.
- Existing genuinely incompatible v10/schema11 models are not silently reinterpreted as v12. An agent already affected by the old worker must be trained once on 0.14.119; subsequent restarts preserve its Shadow lifecycle.

# 0.14.118 — 2026-10-01

- Use the first healthy realtime trace from **0.14.117** to repair the measured event→decision hot path instead of optimizing policy math blindly.
- The trace shows Home Assistant realtime is now healthy, while model inference itself is normally tens to hundreds of milliseconds. The multi-second wall time occurs **after decision-ready**, inside Shadow Executor validation.
- Preserve the concrete HA dependency entities that changed while a target worker is already busy. The previous retry collapsed them to the target entity, allowing a minutes-old target timestamp to poison event-latency samples.
- Mark periodic/timer target ids as scheduling hints rather than HA events, so they never contribute synthetic or stale receive timestamps.
- Define **event_to_decision** as Home Assistant WebSocket receipt → ActionIntent decision-ready. Keep event_to_intent as a compatibility alias for one release and add **decision_to_executor** for the separate validation/dispatch boundary.
- Pass the exact in-memory routing snapshot that produced a Shadow intent directly into Executor. Observation-only Shadow validation uses optimistic revision checks rather than waiting on the engine-wide writer lock. Control keeps durable config reads, resource locking, qualification, review and physical dispatch guards unchanged.
- Align paused-but-trained Shadow validation with the existing runtime lifecycle contract: a persisted/current paused policy may observe in Shadow but can never use the Control path.
- UI reaction latency is now **recent-only**: p95 plus last-60-second sample count. When there are no recent relevant HA events it shows `waiting · 0 samples` instead of a retained stale p95.
- Runtime-debug contract advances to **v4** and exposes the decision/executor boundary plus trigger-preserving retry semantics.
- Add 7 regressions for in-flight trigger preservation, timer/non-event semantics, paused Shadow observation, nonblocking Shadow validation, metric boundaries, UI recent-only latency and debug-contract metadata. Expected full suite: **1510 tests** on Python 3.11 and 3.13 plus image smoke and benchmark gates.

# 0.14.117 — 2026-09-30

- Fix the **Home Assistant WebSocket command-id ordering regression** exposed by the 0.14.116 runtime debug log.
- 0.14.116 correctly began requiring confirmation of the `state_changed` subscription, but the connection sent initial registry list commands with ids **10/11/12** before subscriptions with ids **2/5/6/7**. Home Assistant requires identifiers on one WebSocket connection to increase, so it rejected the state subscription with `id_reuse: Identifier values have to increase`.
- Establish `state_changed` and registry-update subscriptions first (**2 → 5 → 6 → 7**), then issue registry list reads from **10** upward. All later registry refreshes continue from the same increasing id sequence.
- This restores the intended 0.14.116 contract: realtime is considered healthy only after a genuine `state_changed` subscription confirmation, while failures still fall back to urgent REST resync.
- Add regressions that execute the HA event stream and assert the exact initial command-id sequence is strictly increasing and unique, and that registry reads are issued only after subscriptions.
- Expected full suite: **1503 tests** on Python 3.11 and 3.13 plus image smoke and existing benchmark gates.
- No learning, reward, Candidate lifecycle, Correct semantics, queue admission, ActionIntent, Executor or physical-control semantics change.

# 0.14.116 — 2026-09-30

- Fix a realtime health false-positive found by the 0.14.115 diagnostic run: the runtime could report **WebSocket connected** immediately after authentication even though the required Home Assistant `state_changed` subscription had never been confirmed.
- Realtime is now marked healthy only after subscription **id=2** succeeds (or a real state event is received). A failed or unconfirmed subscription triggers reconnect and the existing urgent REST state-resync path instead of allowing the 15-minute healthy-WebSocket resync interval to preserve stale Current values.
- Track WebSocket subscription confirmation, total messages, state events and last-message time in status/debug export. Runtime-debug contract advances to **v3**.
- Bind the already-tested **generation-aware Correct history** implementation into the final shipped runtime. The optimized observed-history/no-policy-replay reader had existed as library code but was not installed by `runtime_composition.py`, so production still used the older workflow reader and 0.14.115 could not trace Correct requests.
- Install generation-aware Correct after the established durable workflow-request queue and before later workflow/HTTP adapters, preserving request-queue ordering, the existing Correct UI and child-Candidate semantics.
- Keep the 0.14.115 per-event receive timestamp contract for event→intent latency; when no real HA event arrives the UI remains in waiting state rather than fabricating a measurement.
- Add 6 regressions covering confirmed/failed state subscriptions, urgent resync on subscription failure, final Correct installer order, debug-export health fields and realtime status counters. Expected full suite: **1501 tests** on Python 3.11 and 3.13 plus image smoke.

# 0.14.115 — 2026-09-30

- Add **diagnostic-only full-path instrumentation** for the current Raspberry Pi regressions before changing runtime behaviour.
- Carry a per-entity HA receive timestamp into each coalesced inference pass so debug traces no longer depend on the global `last_event_received` value being untouched by unrelated events.
- Split each Live agent execution into bounded trace stages: **pre-inference**, policy/context resolution, feature construction, policy prediction, post-predict composition and Executor submission. Existing inference/model/control semantics are unchanged.
- Trace **Correct history** end-to-end and time generation resolution, labels, Live/child/parent observed history and physical Current reads separately. The existing observed-history/no-policy-replay contract is unchanged.
- Add lightweight `/api/live` diagnostics: state snapshot revision, age since the latest HA state event, agent-config lookup time and total snapshot build time. Returned Current/Desired values are unchanged.
- Keep the latest **50 TrainingQueue lifecycle transitions** in RAM and include them in runtime-debug export so a queued job can be followed through queued → started → worker released / dropped / cancelled without adding SQLite writes.
- Runtime-debug export contract advances to v2 and exposes the new queue/event timestamp diagnostics.
- Regression contract adds 6 tests for the 0.14.115 instrumentation surfaces; expected full suite: **1495 tests** on Python 3.11 and 3.13 plus image smoke.
- No HA action selection, reward, learning, Candidate lineage, Correct semantics, queue admission priority, ActionIntent or Executor safety behaviour is intentionally changed.

# 0.14.114 — 2026-09-30

- Fix delayed **Current / Desired** tiles under Raspberry Pi, Home Assistant Ingress or training pressure. The shared UI polling broker intentionally removed caller-specific `AbortSignal` objects so one consumer could not cancel a request used by another, but this also discarded the Live card's 2.5 s deadline and let `/api/live` fall back to the generic **12 s** GET timeout.
- Keep GET coalescing, but give the shared upstream requests for `/api/live` and `/api/candidate-live` their own **2.5 s** route-level deadline. If a caller asks for an even shorter timeout, the broker preserves the shorter value.
- Normal Live-card polling remains at **1 s**; this release does not restore the old 250 ms polling pressure. The change bounds abnormal in-flight stalls rather than increasing steady-state request frequency.
- This prevents an old ON/OFF snapshot from sitting in a shared request for many seconds and then being painted after the physical device has already moved to a newer state.
- Add a regression contract that verifies shared realtime reads keep the short deadline while caller signals remain isolated.
- Feature-head validation before the release metadata bump: **1489 tests green on Python 3.11 and 3.13**, image smoke green.
- No HA websocket ingestion, REST state reconciliation, inference, reward, Correct, Candidate lineage, ActionIntent, Executor or physical-control semantics change.

# 0.14.113 — 2026-09-30

- Add a bounded **historical feature snapshot cache** for single-agent Train/Rebuild. Repeated requests for the same causally identical timestamp now restore one immutable Ridge feature vector, compact Home Context metadata and optional TinyMLP observation instead of rebuilding them independently in onset/persistence/neural paths.
- The cache key is deliberately stricter than a timestamp: it includes the policy/schema/feature-contract namespace, optional TinyMLP schema/mask/feature order, target identity, exact visible per-entity row fingerprints and the existing causal Home Context revision with event/receive watermarks, topology/reliability revisions and checkpoint identity.
- Preserve late-packet and rewind semantics. A row that occurred earlier but was received later changes the feature revision only once it was causally available; rewinding reconstructs the earlier revision and cannot reuse future evidence.
- Share snapshots between the onset and persistence cursors only when their exact causal source revision matches. Cache entries are chunk-local and immutable; every consumer receives private feature/meta/float32 containers so policy updates cannot mutate retained snapshots.
- Route anchor, upstream-anchor, early-horizon, persistence, validation and historical TinyMLP sample construction through the same snapshot helper. Feature schema, Home Context values, reward labels, sample mass, validation boundaries and policy update order are unchanged.
- Add adaptive cache caps tied to the existing worker memory profile: **512/65536 units large, 256/32768 medium+, 128/16384 medium, 64/8192 small**. Cache sizing is explicitly non-semantic and can be reduced or disabled without changing the training fingerprint.
- Add diagnostics for unique feature timestamps, cache hits/misses, duplicate hits, snapshot builds, TinyMLP builds, build time, retained entries/units and evictions. Worker diagnostics propagate back to the parent runtime.
- Add regressions for immutable restore, bounded LRU behavior, late `received_ts`, exact cross-tracker revision parity, rewind, adaptive resource tiers and non-semantic cache sizing.
- Full isolated-worker replay A/B on byte-identical synthetic history: **301 → 255 feature builds (−15.28%)**, exactly **46 duplicate reconstructions removed**; historical experiences, Ridge model and learned TinyMLP semantics are identical. The synthetic x86 worker wall time was **1.149 s → 1.157 s (~0.993×)**, i.e. effectively neutral/noisy at this scale, so this release claims the measured reconstruction reduction rather than a whole-training speedup.
- TinyMLP parity deliberately ignores only its intentionally random post-fit `model_revision`/derived checksum, wall-clock `elapsed_seconds`, and the `serialized_bytes` metadata derived from those nondeterministic fields; learned weights, biases, normalization, masks, sample counts, tournament metrics and backend selection remain part of the equality gate.
- Final feature-head validation: **1488 tests green on Python 3.11 and 3.13**, image smoke green, full benchmark suite green.
- No reward, sample count, validation split, Correct, Candidate lineage, policy update order, 6-hour chunk/checkpoint behavior, ActionIntent, Executor or physical-control semantics change.

# 0.14.112 — 2026-09-30

- Add a bounded **causal transition-edge index** for the fast-agent anchor/dwell path. Repeated `directional_transition_before()` and `first_directional_transition_after()` calls now advance a compact per-entity cursor and binary-search precomputed ON/OFF edges instead of rebuilding/scanning the same top-512 history for every replay sample.
- Index only the small fast-edge source subset already selected by the policy: primary occupancy/local sensor plus declared upstream sensors. The complete policy schema and Home Context replay remain owned by the existing 0.14.111 RAM Replay Index.
- Preserve the established Observation v12 causal contract: an observation becomes visible only when both event time and receive time allow it; late feature-journal packets cannot affect earlier replay timestamps; rewind resets the edge cursor and deterministically rebuilds its causal view.
- Preserve the exact top-512 merged archive + `feature_observation_events` semantics, including same-event/state preference, category handling, invalid/unknown boundary behavior and directional interval boundaries.
- Reuse the immutable edge source index across onset/persistence trackers and persistent 6-hour logical chunks when coverage is sufficient. Long-memory uses the index only inside declared coverage and otherwise falls back to the historical SQLite path.
- Bound the secondary index with `training_transition_edge_max_rows_per_entity=65536` (configurable 512–262144). Oversized/chatty sources are not partially indexed: they use exact legacy SQLite lookup instead.
- Add diagnostics for edge-index construction time, indexed/fallback entities, source rows, retained-memory estimate, lookup/hit/fallback counts, cursor rewinds, rows applied and estimated scan rows avoided. Worker diagnostics propagate back to the parent runtime.
- Add parity regressions for late receive-time visibility, forward queries, explicit rewind, invalid boundary rows, source-cap fallback and archive+feature-journal merge semantics. Release-candidate Python 3.11/3.13 suite: **1480 tests green**.
- GitHub-host synthetic transition-edge benchmark (4 entities × 1600 source rows, 800 query pairs): legacy repeated lookup **11.360 s**, indexed warm lookup **0.224 s (~50.7×)**, edge build + all lookups **0.369 s (~30.8×)**. SQLite work drops from **1600 lookup queries to 12 total build+lookup queries (−99.25%)**, with exact parity and zero fallback. This is a component benchmark, **not** Raspberry Pi end-to-end Train/Rebuild timing.
- No reward, sample count, validation split, Correct, Candidate lineage, policy update order, TinyMLP authority, ActionIntent, Executor or physical-control semantics change.

# 0.14.111 — 2026-09-30

- Add a bounded **RAM Replay Index** for single-agent historical Train/Rebuild. The index materializes only the selected agent's target, policy-schema context entities and required Home Context sources instead of the full Home Assistant archive.
- Store history in compact columnar arrays with per-entity string dictionary encoding. Full row dictionaries are reconstructed only at the existing tracker API boundary; the index remains a transport optimization rather than a new learning representation.
- Preserve causal replay exactly: both event time and received time gate visibility, late observations cannot leak into earlier timestamps, chronological row ordering is unchanged, and rewind/as-of queries retain the established semantics.
- Share one index between onset and persistence trackers and reuse it across the persistent selected-agent worker when coverage is sufficient. Individual 6-hour logical chunks remain sequential and keep their existing checkpoints, rollback, validation and update order.
- Add adaptive RAM budgets tied to the existing worker resource profile: **192 MB large / 128 MB medium+ / 64 MB medium / 24 MB small** by default. The configured 192 MB cap can be lowered or disabled; worker RSS supervision remains the hard outer guard.
- If an entity or requested range does not fit/lie inside RAM coverage, replay falls back to the original SQLite path for that entity/range. Mixed RAM+SQLite queries are regression-tested for identical ordering and results.
- Add diagnostics for index build time, indexed/fallback entity counts, rows, conservative retained-memory estimate, columnar payload bytes, RAM lookup time/count and SQLite fallback time/count. These propagate from the isolated worker to runtime status.
- Add replay parity regressions covering late received data, partial fallback, out-of-coverage fallback, forward advance, explicit rewind and Home Context forecast parity. Full Python 3.11/3.13 suite: **1476 tests green** on the release-candidate feature head.
- GitHub-host synthetic component benchmark (12 entities × 1800 rows, 500 replay timestamps): pure SQLite **1.409 s**, RAM warm replay **0.294 s (~4.79×)**, RAM index build + replay **0.336 s (~4.19×)**. SQLite transport work drops from **1000 tracker queries to 36 total build+replay queries (−96.4%)**, with exact benchmark parity and no fallback. This is a component benchmark, **not** Raspberry Pi end-to-end Train/Rebuild timing.
- No reward, sample count, validation fraction, Correct, Candidate lineage, policy update order, TinyMLP authority, ActionIntent, Executor or physical-control semantics change.

# 0.14.110 — 2026-09-30

- Remove a major source of wasted work from **single-agent Train/Rebuild**: the outer chronological replay driver now streams only target rows instead of target + every selected context sensor row.
- Historical context semantics are unchanged. `SQLiteTemporalTracker` still reconstructs the complete selected feature schema causally at every onset/persistence timestamp; only the duplicate outer-loop deserialization of context rows is removed.
- Preserve target transition identity exactly. Dedicated regression compares the target rows from the old broad stream after filtering with the new target-only stream and requires identical row IDs, timestamps and states.
- Add per-chunk diagnostics: `screening_seconds`, `replay_seconds`, `finalization_seconds`, `total_seconds`, target rows planned/processed, target entity count and context entity count.
- Add end-to-end job diagnostics separating `recorder_refresh_seconds` from worker replay plus Recorder coverage hit/miss counters. This makes multi-hour Pi runs attributable instead of opaque.
- Update replay progress wording to report **target history rows** instead of all archived state changes.
- GitHub-host synthetic Store.archive_iter benchmark with 12 chatty context sensors: **48,080 → 80 rows deserialized (99.83% reduction)** with exact target-row parity; outer-stream wall time **0.741 s → 0.00093 s (~796×)**. This benchmark isolates the removed outer-stream overhead and is not a whole-training or Raspberry Pi speedup claim.
- Python 3.11/3.13 test suite: **1467 tests green**; Docker image and deterministic product runtime validation pass.
- No reward, feature timestamp, validation, Correct, Candidate lineage, TinyMLP, promotion, ActionIntent, Executor or physical-control authority semantics change.

# 0.14.109 — 2026-09-29

- Add an **adaptive dual-agent training scheduler** so independent historical Train/Rebuild jobs can use a second CPU core instead of leaving a 4-core Raspberry Pi near one-core utilization.
- Keep every individual agent strictly sequential: its existing 6-hour logical chunks, persistent-worker state, validation boundaries, rewards and rollback order are unchanged. Parallelism is only between different agents.
- Enable up to **2 agent workers** only when the host exposes at least 4 logical CPUs and at least **2048 MB MemAvailable**; otherwise automatically fall back to one worker.
- Use a new upgrade-safe `training_parallel_agent_workers=2` option instead of repurposing the legacy `max_concurrent_training_jobs=1` value, so existing installations carrying the old persisted default still receive the new scheduler.
- Cap each worker at **768 MB** while two slots are available. The normal one-worker adaptive ceiling remains up to 1024 MB. The 2 GB admission threshold leaves roughly 512 MB of explicit headroom even if both workers reach their caps.
- Keep Recorder/history backfill serialized through one shared lock. Two workers may replay local SQLite history concurrently, but they do not make simultaneous Home Assistant Recorder requests.
- Serialize agents sharing the same `target_entity` so Live/Candidate or otherwise lineage-adjacent policies for one physical target cannot train concurrently. Teach RL remains exclusive.
- Give every active agent its own lightweight training session, cancel event, subprocess PID/status, progress/ETA and schema cache. Cancelling one agent cannot cancel or overwrite telemetry for its sibling worker.
- Extend runtime diagnostics with `parallel_training.active_count`, `effective_slots`, per-agent process state, aggregate one-core CPU, estimated whole-host worker CPU and aggregate worker RSS.
- Same-host 4-core synthetic capacity probe at the existing 0.85 duty target: two CPU-heavy workers complete in **0.446 s vs 0.892 s sequentially (1.998× throughput)**. Aggregate worker CPU was **156.8% of one core**, equivalent to **39.2% of the 4-core host** in that short probe. This is a scheduler-capacity measurement, not Raspberry Pi Train/Rebuild timing.
- A single Train/Rebuild still remains primarily one-core because its causal replay and policy updates are chronological. This release targets queues/batches of independent agents; single-agent parallel preprocessing remains a separate optimization candidate if on-device profiling justifies it.
- No reward, Correct-label, Candidate promotion, policy semantics, ActionIntent, Executor or physical-control authority change.

# 0.14.108 — 2026-09-29

- Keep one isolated **persistent training worker per selected agent** instead of restarting Python for every 6-hour logical chunk. With the default 7-day recent window, the transport changes from up to 28 worker starts to 1 while retaining the existing logical chunk boundaries.
- Preserve training semantics exactly: 6-hour start/end boundaries, overlap/stateful continuation, validation split, final qualification, long-memory-only-first-chunk behavior, configured inter-chunk pause and single-heavy-job admission remain unchanged.
- Preserve resumability with a **per-chunk rollback point**. After each successful chunk the worker persists the current agent/Ridge/TinyMLP checkpoint; Cancel, OOM or a later-chunk failure restores only the unfinished chunk. Semantic topology/options staleness still rejects the complete sequence.
- Keep bounded `ReplayQueryCache` and `HistoricalContextCache` alive across logical chunks. Onset and persistence trackers additionally share one read-only SQLite connection so its page cache stays warm for the complete agent pass.
- Use a private **zero-copy replay-cache mode** inside the persistent worker: cache hits reuse read-only row dicts instead of allocating a new dict per cached row. The historical defensive-copy cache contract remains the default everywhere else.
- Raise only the **large** adaptive worker SQLite page cache from 32 MB to 64 MB. The worker RSS ceiling remains 1024 MB and is still capped by MemTotal, MemAvailable and the explicit Home Assistant/parent reserve; lower-memory tiers keep their smaller cache budgets.
- Same-host synthetic persistent-worker benchmark for 6 logical chunks: separate process cold starts **0.706 s → 0.116 s** with one persistent process (**~6.06× less startup wall time**, 6 process starts → 1). This isolates startup/import overhead and is not a whole-training speedup claim.
- In the cross-tracker replay probe the first tracker performed 3 SQLite queries and the second tracker performed **0 SQLite queries**, receiving all 3 reads from RAM with identical reconstructed state.
- Dedicated regressions cover sequence boundaries, continuation cursors, non-semantic option fingerprinting, shared SQLite connection ownership, zero-copy/default cache behavior, Cancel/pause semantics and rollback after a synthetic failure in a later chunk.
- No reward, Correct-label, Candidate lineage, policy-selection, promotion, ActionIntent, Executor or physical-control authority semantics change.

# 0.14.107 — 2026-09-29

- Optimize the neural training paths that became the dominant cost after adding Tiny MLP. Offline supervised Tiny MLP now materializes its bounded training matrix once in RAM and runs forward/backprop with NumPy instead of Python multiply/accumulate loops; the existing scalar implementation remains the fallback.
- Compute first-model input normalization directly from the prepared RAM matrix instead of materializing the same observations a second time in Python. A fresh isolated worker also avoids importing NumPy solely to score a tiny holdout; if SGD already loaded NumPy, the same worker reuses it.
- Package NumPy 2.3.3 and cap BLAS/OMP/MKL/NumExpr to one thread. This uses RAM and vectorized native math for the bounded offline workload without creating a CPU thread pool that could starve realtime Home Assistant work.
- Reuse the exact Home Context forecast already computed by Ridge when constructing the matching historical neural observation. Historical supervised replay now uses a compact path that stores only the float32 dense values required by Tiny MLP, skipping sparse/debug/missing-list allocation and the previous second float32 copy. Manual Correct, Automatic Correct and live Shadow keep the complete observation/audit contract.
- Batch Tiny MLP holdout evaluation and Manual Correct parent/child/nearby-context checks. The Correct chart/selected timestamps, replay mixture, parent immutability and all regression/distance gates are unchanged.
- Vectorize conservative Offline-RL end-to-end: reward-weighted policy-gradient + parent-KL backprop, hard parent-relative-L2 projection, logged-action reward proxy, parent/candidate drift metrics and bounded nearest-context checks. Manual Correct anchors, action-support requirements and Shadow-only authority remain unchanged.
- Same-host production-image supervised benchmark (96→32→16→2, 384 train, 160 holdout, 8 epochs): **4.585 s scalar → 0.141 s vectorized (~32.5×)** with 94.27% holdout score on both paths and identical holdout decisions.
- Same-host Stage-7 benchmark (192 train, 64 holdout, 2 Manual Correct anchors, 4 epochs): **2.769 s scalar → 0.105 s vectorized end-to-end (~26.4×)**; trainer-only speedup is ~90×. Both safety gates pass with the same parent-relative L2, reward-gain proxy and holdout decisions. These are synthetic GitHub-host timings, not Raspberry Pi 4 or real-world reward-performance claims.
- Stage-5 synthetic Manual Correct now completes the 4-correction/192-replay/64-holdout case in ~0.043 s, with 4/4 corrected points fitted, 98.44% parent/child holdout agreement and an unchanged parent.
- Keep the existing adaptive RAM-first worker profile and **do not** raise the 1024 MB ceiling blindly: effective memory remains bounded by host total/available RAM and the Home Assistant reserve. The 6-hour logical chunks, stateful continuation and validation boundaries are also unchanged so this release does not trade training semantics or crash/restart granularity for benchmark speed.
- No model-format migration, reward semantics, Correct-label semantics, Candidate lineage, promotion authority, ActionIntent or Executor/physical-control behavior changes.

# 0.14.106 — 2026-09-29

- Allow **Discard** to stop an actively training Candidate instead of waiting for the full training job to finish.
- TrainingQueue now exposes an explicit active-cancel path backed by the existing per-job `HistoryManager.job_cancel_event`. With process-isolated training, the worker is terminated through the existing bounded supervisor/grace-period path; the Candidate is deleted only after the worker has actually exited.
- A cancelled Teach-RL Candidate never runs the normal finalize step after cancellation. The temporary Teach preparation is closed as `cancelled`, the heavy slot is released, and the next queued job can start normally.
- Cancellation state is per-job and cleared before the next training request, so a discarded Candidate cannot accidentally cancel later training.
- Candidate UI shows `Cancelling…` while the isolated worker is shutting down, then removes the Candidate card when cleanup completes.
- No Live policy, reward, promotion, Correct semantics or physical-control authority are changed.

# 0.14.105 — 2026-09-29

- Fix agent **Current** state becoming stuck after a Home Assistant websocket gap. A disconnect now arms an explicit full-state truth reconciliation that survives a fast websocket reconnect and bypasses the ordinary quiet-window/heavy-job deferral.
- Bound starvation of the normal `/states` safety reconciliation: once a due snapshot has waited 30 seconds, it runs even in a continuously busy home instead of being deferred forever by unrelated realtime events.
- Treat `last_full_poll` as the last **successful** reconciliation rather than the last scheduled attempt. A failed REST snapshot therefore remains due and retries after a short backoff instead of hiding stale state for the 15-minute healthy-websocket interval.
- Preserve Raspberry Pi QoS: the normal healthy-websocket reconciliation cadence remains 15 minutes and still prefers quiet windows; only missed-event recovery and overdue safety work bypass the deferral gates.
- No policy, reward, Candidate lineage, Correct-label, promotion or physical-control semantics are changed.

# 0.14.104 — 2026-09-28

- Restore meaningful latency indicators while Candidate Shadow is the active observer. Passive Candidate inference now publishes bounded in-memory `candidate_inference` telemetry instead of leaving the Home Intelligence inference card empty.
- Measure real HA-event-to-Candidate-decision latency for relevant dependency changes while the parent is paused. This is reported separately from Live `event → intent` latency so the UI does not mislabel a Shadow decision as an ActionIntent.
- The latency cards prefer fresh Live measurements, then fresh Candidate measurements, then retained measurements from the current runtime session. They no longer show an unexplained dash when Candidate Shadow is running.
- If no relevant HA event has occurred yet, the event-latency card says it is waiting for an event instead of fabricating a number. The Candidate inference card is refreshed by the existing passive heartbeat.
- Candidate remains observation-only: no Executor, Home Assistant service, reward, promotion, Correct-label or model-selection semantics are changed.

# 0.14.103 — 2026-09-28

- Fix the remaining Candidate Shadow freshness gap visible in Correct: passive Parent/Candidate observations no longer sit behind the Raspberry Pi 60 s housekeeping gate.
- Bound Candidate heartbeat starvation under busy Home Assistant traffic. Fresh realtime events may defer low-priority Candidate work briefly, but cannot suppress it past 60 s; this stays below the 95 s observed-decision freshness window.
- Preserve the 30 s Candidate heartbeat target, bounded root batches and non-controlling Shadow semantics. No Candidate path gains Executor or HA-service authority.
- Add regression coverage for the exact failure mode: passive Candidate refresh continues while periodic housekeeping is blocked, and continuous unrelated HA traffic cannot create a stale Candidate gap.
- Improve latency diagnostics: when no new inference/event-to-intent sample exists in the last 60 s, the UI shows the retained p95 explicitly instead of an ambiguous dash. Recent and retained measurements remain clearly distinguished.

# 0.14.102 — 2026-09-28

- Fix the 0.14.100 Candidate Shadow scheduling regression: deferred Candidate inference is drained on the Candidate worker wake path instead of being blocked behind the Raspberry Pi 60 s periodic-maintenance gate.
- Keep the optimization that moved Candidate inference off the synchronous Live event-to-intent path; only scheduling ownership changes, so Live inference remains non-blocking.
- Preserve the bounded latest-per-root queue and four-root worker batch. Bursts still coalesce safely, while queued Candidate work no longer waits for periodic housekeeping.
- Keep expensive housekeeping throttled and defer passive Candidate heartbeat work during fresh realtime activity; the hotfix only exempts already-queued deferred Candidate inference.
- Add a regression test that combines the low-power wrapper with deferred Candidate Shadow and proves fresh HA activity or the 60 s maintenance interval cannot suppress queued Candidate work.
- Release validation: 1433 Python tests pass on both Python 3.11 and 3.13; compileall, JS syntax, Docker image smoke and the full 3.11 benchmark/simulator gate are green.

# 0.14.101 — 2026-09-28

- Fix a Candidate Correct schema-evolution integrity bug: semantic changes to schema, policy heads, revisions and selection metadata are now followed by rebuilding the common backend envelope so both feature-mask identity and `model_checksum` match the persisted model.
- Treat checksum-invalid persisted models as incompatible before Candidate fine-tuning instead of accepting version/schema alone and failing later with `NEEDS_RETRAIN: policy model checksum mismatch`.
- Extend Correct debug export with persisted checksum, recomputed checksum and `model_checksum_valid` for direct diagnosis without exporting policy weights.
- Clarify `NEEDS_RETRAIN` in the agent card: an incompatible old policy remains intentionally blocked from inference; Train/Rebuild is required and the existing completed-training lifecycle returns the agent to Shadow automatically.
- Preserve the safety boundary: this release does not run old-schema or checksum-invalid models in Shadow and does not change Correct labels, Candidate lineage authority, ActionIntent or Executor behaviour.

# 0.14.100 — 2026-09-28

- Optimize the **Hybrid Ridge + Tiny MLP realtime hot path** without changing model selection, Correct semantics, Candidate promotion authority, ActionIntent freshness or Executor safety.
- Add bounded RAM-only p50/p95/p99/max/EWMA instrumentation for Live Ridge feature construction/prediction, Tiny MLP observation/forward, Hybrid Ridge guard, composer and Candidate scheduling/worker execution. No per-event SQLite telemetry is introduced.
- Move **Candidate Shadow inference off the synchronous Live path** onto the existing Candidate worker. The bounded latest-per-root queue coalesces bursts, deduplicates exact repeats, self-wakes while backlog remains and never executes the Candidate backend before Live returns.
- Preserve exact Candidate causality across deferred execution: captured state snapshot, state/context revisions, Parent decision, generation revision, Home Context forecast and Root inference timestamp are retained; stale lineage is recorded as a gap rather than compared across generations.
- Share one **per-decision inference context** between Ridge and Tiny MLP. Live Hybrid performs one Home Context forecast instead of two and reuses Ridge-owned temporal/as-of reads for overlapping MLP observation work. Candidate Ridge+MLP uses the same contract inside its deferred job.
- Add semantic-parity tests proving Ridge vectors and Tiny MLP observations remain identical before/after shared-context optimization, including timestamp and future-knowledge guards.
- Profile and optimize only measured ETAP-4 hotspots: Tiny MLP forward p95 is ~0.80× the exact reference loop and Ridge edge-scan p95 is ~0.37× the reference implementation on the GitHub synthetic profiler, with exact output parity. These are host timings, not Raspberry Pi 4 claims.
- Keep the optional latency circuit breaker **disabled/not added**: after Candidate deferral and shared-context work, measured Hybrid component latency does not justify adding a new fallback/hysteresis state machine. Ridge fallback inside the existing Hybrid guard remains unchanged.
- Integrate the current 0.14.99 mainline QoS/HTTP/Candidate-data fixes (#188–#190): registry refresh coalescing, deferred housekeeping/resync, server-owned HTTP route isolation and Candidate paired-data version contract v2.
- Release validation covers **1381 tests** on Python 3.11/3.13, compileall, JS syntax, Docker image smoke, Correct/training QoS/HA ingress/shared context, Tiny MLP/Hybrid/Candidate, Automatic Correct, Offline-RL, stateful replay, sparse long-memory, Pi gate, product-runtime benchmark and simulators. Real Pi 4 latency evidence remains a post-install measurement.

# 0.14.99 — 2026-09-27

- Add a bounded **Training Balance Audit** that exposes dwell/action/source counts, effective update/reward/evidence mass, Ridge support statistics, qualification metrics and Tiny MLP class/tournament diagnostics without adding history scans to realtime inference.
- Normalize persistence with a **per-dwell training budget**: onset remains full evidence while all retained persistence contexts share one bounded mass budget, consistently across Ridge and supervised Tiny MLP learning.
- Separate **reward utility** from **evidence weight**. Provenance reliability now changes support/update mass explicitly; upstream cues keep their utility label while carrying weaker evidence, and own-command evidence remains excluded.
- Keep the existing prequential validation and add an immutable **frozen holdout** so post-train generalization can be measured without validation leakage. Insufficient class coverage is reported explicitly rather than hidden by majority accuracy.
- Keep the full-resolution recent window at 7 days and add bounded deterministic **sparse long-term replay memory** through 35 days. Older samples are train-only, time-decayed, stratified without ML clustering and cannot dominate recent evidence.
- Harden the **Tiny MLP tournament**: default minimum gain is 3 percentage points, the challenger must win an exact one-sided paired McNemar/binomial comparison at alpha 0.05, and at least 8 discordant holdout pairs are required. Inconclusive challengers remain Ridge.
- Preserve Correct selection/history workflow, Candidate isolation, Ridge safety/confidence/support/novelty fallback, Offline-RL Shadow-only authority, Executor-only physical dispatch and the single-heavy-training-job contract.
- Full pre-release regression on the final functional Stage-6 head: **1358 tests** on Python 3.11 and 3.13 plus Docker image smoke, Correct/QoS/HA ingress/shared-context, Tiny MLP, Automatic Correct, Offline-RL, stateful replay, sparse long-memory, Pi4 gate, product-runtime benchmark and simulators.

# 0.14.97 — 2026-09-26

- Fix long historical training stopping at a chunk boundary with `StaleTrainingJob: runtime topology/options changed while isolated training was running` after ordinary Home Assistant Entity Registry refreshes.
- Root cause: the parent compared a **whole-home** structural fingerprint after every isolated chunk. On a home with ~1,300 registry entries, a change to any unrelated entity could reject an otherwise valid model even when the trained agent's selected inputs were unchanged.
- Publication now validates only the target, explicit inputs, entities actually selected by the trained model / neural mask, and their device siblings (needed for device-level controllable-context exclusion).
- A structural change to one of those training-relevant entities still rejects the result. Agent configuration changes and learning-semantic option changes still reject the result as before.
- RAM/CPU/cache scheduling controls introduced in 0.14.96 are treated as non-semantic for an already-running job, so tuning worker memory or duty cycle cannot discard learned results by itself.
- Add diagnostics listing the scoped validation size and any changed relevant entity IDs.
- Add regressions for unrelated registry changes, selected-entity changes, device-sibling topology, non-semantic resource knobs and semantic learning options.
- No Correct semantics, Candidate lineage, reward math, Offline-RL policy math or physical-control authority changed.

# 0.14.96 — 2026-09-26

- Switch explicit historical Train/Rebuild to a **RAM-first** resource profile while keeping one isolated heavy worker, `nice=10`, the 35 ms continuous-work slice and bounded realtime preemption.
- Raise the shipped cooperative training target from 65% to **85%** (configurable up to 90%). This changes scheduling only; learning/reward/Candidate semantics are unchanged.
- Raise the configured worker RSS ceiling from 520 MB to **1024 MB**, but derive the effective per-job limit from Linux `MemTotal` / `MemAvailable`: 30% of total RAM, 50% of currently available RAM and a 512 MB parent/HA reserve all cap the worker. Low-memory hosts automatically select smaller profiles.
- Scale replay RAM caches by that effective budget: up to **65,536 cached replay rows**, 2,048 rows per entry, **64 exact home-context snapshots / 32,768 units**, and **32 MB SQLite page cache per temporal tracker**. User-configured lower caps remain authoritative.
- Remove the fixed isolated-worker cache clamp introduced in 0.14.92. The parent now passes explicit effective cache limits into the child descriptor; direct worker/test invocation without that descriptor still falls back to the previous conservative caps.
- Add worker diagnostics for the chosen memory tier, host total/available RAM, effective RSS limit, effective cache bounds, SQLite cache size and replay-cache hit rate.
- Keep the single-heavy-job gate and existing RSS supervisor. Exceeding the effective budget still terminates the child and rolls back the uncommitted training chunk.
- Add deterministic 0.14.96 regressions for large/medium/small RAM profiles, user caps, 85% duty-cycle acceptance, cache hit-rate telemetry and packaged resource-profile wiring.
- Real Raspberry Pi timing remains a post-install measurement: the change is designed to turn free RAM into fewer SQLite reads/reconstructions rather than merely consume more memory.

# 0.14.95 — 2026-09-26

- Fix Apply Correct reporting `Correct modified the parent model in place` after the core Correct operation had already created/coalesced the child Candidate successfully.
- Root cause: the stage-06 manual-feedback adapter added a second raw-JSON equality check around `agent_workflow_actions`. Store-owned bookkeeping such as `_history_watermark` / `_benchmark_counts` is deliberately outside policy identity and may change without changing the parent policy; the adapter then attempted a destructive rollback and raised a false failure.
- Remove that redundant raw-JSON rollback guard for Correct and Change decision. The authoritative semantic parent-model immutability checks remain inside `agent_workflow_actions`, which owns generation creation and policy identity.
- Fix recurring Sensor Tournament `NEEDS_RETRAIN: policy model checksum mismatch` warnings. Nested Tournament Candidate policies were being deserialized by reference, so lazy decay/training could mutate the persisted shadow payload behind its checksum.
- Deep-copy Tournament Candidate policy payloads before constructing `MultiHorizonPolicy`; already-corrupt shadow-only Candidate payloads are discarded and rebuilt from the current champion instead of surfacing NEEDS_RETRAIN to runtime.
- Add regressions for bookkeeping-only parent changes during Correct and for self-healing an already-corrupt Tournament Candidate checksum.
- No Correct-label semantics, Candidate lineage, parent Live policy learning, Offline-RL math or physical-control authority are changed.

# 0.14.94 — 2026-09-26

- Fix Apply Correct failing after durable admission with `TypeError: install.<locals>.correct_commit() got an unexpected keyword argument 'request_id'`.
- Root cause: `manual_feedback_workflow` wrapped the newer `workflow_correct_commit(ref, request_id=None)` API with an older/narrower `correct_commit(ref)` signature, so the async durable Correct queue could not pass its idempotency key through the adapter.
- The wrapper now accepts `request_id` and forwards it unchanged to `agent_workflow_actions.workflow_correct_commit`.
- Preserve the existing durable request/idempotency contract: one accepted Apply Correct request remains one correction operation and cannot create duplicate child Candidates on replay.
- Add a regression test that installs the manual-feedback wrapper and verifies the durable request ID reaches the wrapped commit method.
- No Correct-label semantics, Candidate lineage, parent-model immutability, training math or physical-control authority are changed.

# 0.14.93 — 2026-09-25

- Fix a fresh **Full Rebuild** on 0.14.92 reaching the isolated-worker 520 MB RSS guard at 0% before the first normal training heartbeat (`phase=unknown`).
- Root cause: `HistoryManager(worker_mode=True)` still ran a global `archive_stats()` scan while constructing every child. That full-table COUNT/MIN/MAX/COUNT(DISTINCT)/GROUP BY pass is useful to the realtime UI cache but unnecessary inside an isolated training process, and on a large archive can fault a large SQLite working set before training even starts.
- Isolated workers now skip that global archive-statistics scan entirely. The realtime parent keeps the existing archive-cache behavior unchanged.
- Add tiny bootstrap heartbeats before heavy imports, after training-module import, after compact ContextEngine initialization, after HistoryManager initialization and immediately before `train_from_archive()`. A future bootstrap failure can therefore identify its exact stage instead of reporting `unknown`.
- Extend worker process telemetry with total RSS, anonymous RSS, file-backed RSS, shared-memory RSS and virtual size so a future 520 MB event shows whether Python heap or file-backed SQLite pages are responsible.
- Keep the 520 MB hard RSS ceiling unchanged.
- Add regressions proving worker-mode HistoryManager never calls global `archive_stats()` and that the early heartbeat exists independently of HistoryManager/runtime status.
- No reward semantics, feature selection, Candidate/Correct lineage, Offline-RL policy math or physical-control authority are changed.

# 0.14.92 — 2026-09-25

- Fix the remaining isolated-training RSS failure seen on 0.14.91: the first chunk completed and checkpointed (~4%), then the next continuation worker could exceed the unchanged 520 MB RSS safety ceiling.
- Root cause is in temporal RoomBelief replay, not the initial HA job descriptor: a forward cursor jump could fetch **every** home-context row across a multi-minute/hour gap even though the exact final feature state only needs the latest pre-window seed per source plus the final 30-second causal window.
- Forward RoomBelief gaps above 60 s now rebuild that exact bounded as-of view directly. Short forward gaps keep the existing incremental path.
- Preserve causal semantics: the large-gap result is checked against a fresh exact as-of rebuild and remains identical for occupancy/arrival/departure/trajectory features.
- Use conservative cache capacities only inside the isolated worker: replay query cache <=4096 rows / <=512 rows per entry; shared historical home-context cache <=8 entries / <=2048 units. Realtime-parent settings are unchanged.
- Keep the worker RSS ceiling at 520 MB; this release reduces peak allocations rather than hiding the problem with a larger limit.
- Improve failure diagnostics: an RSS kill records the last worker phase/progress/message, and the worker-side 500 MB replay guard is now classified as a MemoryError rather than a generic interruption.
- No reward semantics, feature-selection semantics, Correct/Candidate lineage, Offline-RL policy math or physical-control authority are changed.

# 0.14.91 — 2026-09-25

- Fix isolated historical training being killed at the 520 MB RSS safety ceiling immediately after a full rebuild starts on large Home Assistant installations.
- Isolated workers no longer receive the full realtime Home Assistant state/attribute payload. The job descriptor now carries only scalar state, timestamps and metadata actually consumed by offline feature selection/replay.
- Worker Entity Registry snapshots are reduced to the topology fields used by training: `device_id`, `area_id`, `platform` and `integration`.
- Runtime-context fingerprints use the same semantic registry contract, so irrelevant vendor/diagnostic metadata changes cannot invalidate a training result.
- Historical Tiny MLP supervised queues now retain only shared feature order plus float32 dense values instead of full live-debug observation dictionaries for thousands of samples.
- The 520 MB worker memory ceiling remains unchanged; this is a memory-footprint fix, not a relaxation of the Raspberry Pi safety gate.
- Add regressions proving very large irrelevant HA attributes are excluded while training-relevant state and topology metadata remain intact.
- No reward semantics, Correct/Candidate lineage, Offline-RL policy math or physical-control authority are changed.

# 0.14.90 — 2026-09-25

- Fix process-isolated historical training aborting part-way through with `database is locked` under concurrent realtime/Candidate SQLite activity.
- Isolated replay workers now attach to the parent's already-initialized WAL database and **do not rerun schema DDL, migrations or recent-event warmup for every training chunk**.
- Mark worker subprocesses explicitly with `ADAPTIVE_AI_TRAINING_WORKER=1`; direct worker CLI execution uses the same contract.
- Keep the realtime parent SQLite wait bound at 30 s while allowing the lower-priority training child up to 60 s for transient WAL-writer contention.
- Add a regression that holds a parent `BEGIN IMMEDIATE` writer while a worker Store boots; worker bootstrap must remain read-only and complete without waiting for schema-write access.
- Correct lifecycle reporting: a job that stops at partial progress now emits `training_queue_interrupted` and the history status says **Training stopped before completion**, rather than implying a successful finish when the queue slot is merely released.
- No learning targets, rewards, Candidate lineage, Correct semantics, Offline-RL policy math or physical-control authority are changed.

# 0.14.89 — 2026-09-25

- Fix fresh-agent **Train** failing with `Could not queue training safely: install.<locals>.enqueue() got an unexpected keyword argument 'rebuild_reason'`.
- Keep the final packaged `startup_train_guard` queue wrapper signature aligned with Stage-8 `TrainingQueue.enqueue(..., rebuild_reason=...)` and forward the reason unchanged.
- Preserve `initial_model_build` provenance through immediate first-Train admission.
- Extend the packaged-entrypoint regression so this wrapper mismatch cannot silently return.
- No model, Candidate, Correct, reward, Offline-RL, or physical-control semantics are changed.

# 0.14.88 — 2026-09-25

- Start **Stage 9: real Raspberry Pi 4 profiling and final runtime performance gates**.
- Upgrade the packaged Pi profiler to `pi_training_profile_v2` with host identity, Pi-4 detection, temperature, available-memory and load sampling, status-probe failure accounting, probe-loop timing and direct training-worker concurrency observation from `/proc`.
- Keep CPU semantics explicit: one-core CPU and whole-host CPU remain separate so a four-core Pi cannot hide a saturated core behind ambiguous percentages.
- Add `pi4_release_gate_v1`, which requires the same real Raspberry Pi 4 and same release across idle, training, Correct and training+Correct traces. CI/laptop profiles are intentionally rejected as Pi evidence.
- Gate local status responsiveness, Correct history responsiveness, `event_to_intent` p95, training-vs-idle realtime degradation, local status failures, HA/websocket disconnect samples, one-heavy-worker concurrency, Adaptive-AI CPU/RSS, whole-Pi `/proc/stat` CPU saturation, free memory and temperature.
- Default performance targets are Correct/status p95 <= 500 ms, status/Correct p99 <= 1000 ms, `event_to_intent` p95 <= 500 ms and no more than 2x realtime p95 degradation during training.
- Require actual training evidence in the training scenarios and actual HA event traffic for realtime latency evidence. Missing evidence is `inconclusive`, never a synthetic pass.
- Add the packaged evaluator CLI plus deterministic Stage-9 gate regressions and a reproducible Pi validation procedure in `STAGE9_PI4_VALIDATION.md`.
- **Safety remains unchanged:** a green Stage-9 runtime gate only makes the release eligible for a later explicit canary-rollout change. Stage-7 Offline-RL Candidate promotion to physical Control remains blocked in 0.14.88.
- No Raspberry Pi 4 performance numbers are claimed by CI; real Pi measurements are required after installation.

# 0.14.87 — 2026-09-25

- Complete **Stage 8: final learning lifecycle + stateful Rebuild replay continuation** from the Tiny Neural Policy / Correct / Offline-RL master plan.
- Make incremental learning the normal path: compatible Manual Correct remains a bounded supervised TinyMLP Candidate fine-tune; Stage-7 trusted Automatic Correct remains a bounded conservative Offline-RL child Candidate update.
- Add an explicit lifecycle decision contract with `learning_path` and `rebuild_reason`. Ordinary compatible incremental learning carries no rebuild reason; first model build is identified separately as `initial_model_build`.
- Restrict full Rebuild to explicit/structural causes and expose a stable taxonomy including feature schema/mask changes, backend/action-space changes, corrupted/incompatible persisted models, major drift, repeated incremental failure, feedback-history retraction and explicit manual Rebuild.
- Persist structural causes when agent configuration invalidates a model. Changing selected inputs records `feature_mask_change`; changing the action range records `action_space_change`.
- Propagate `rebuild_reason` through TrainingQueue admission, active/queued status, HTTP responses, HistoryManager diagnostics and lifecycle events while preserving compatibility with older extension/test adapters.
- Keep Candidate lineage rules unchanged. Correct/Rebuild never substitutes a different Live parent or resurrects a discarded Candidate.
- Preserve the Stage-5 Correct chart, multi-point correction batch and as-of reconstruction path; structural neural Correct continues to surface an explicit rebuild reason instead of silently rebuilding.
- Preserve Stage-7 safety: an Offline-RL result remains a Candidate routed through offline gate and Shadow. Stage-7 neural/RL promotion remains blocked until Stage 9 controlled rollout.
- Replace physical multi-hour chunk overlap with **stateful chunk continuation**. The logical overlap remains available for equivalent validation semantics, while already-committed context history is not rescanned.
- Reconstruct only the minimum open-dwell boundary state from target history, then rebuild causal temporal features as-of the actual transition using the existing indexed temporal trackers. Rows at or after the boundary are excluded from the seed to prevent future leakage.
- Preserve Recorder coverage reuse, tail refresh, replay RAM caches, onset/persistence cursor separation, provenance filtering and the one-heavy-training-job contract.
- Add replay diagnostics for logical hours, unique hours scanned, overlap hours avoided, target-only continuation seed rows and seed agents.
- Add deterministic equivalence regressions for effective target-transition selection, duplicate states and exact boundary handling, plus lifecycle tests for incremental/default paths and structural reasons.
- Add a packaged Stage-8 synthetic replay benchmark comparing legacy overlap rows with stateful forward scanning + target-only boundary seed. It is a repository/CI cost probe, not a Raspberry Pi 4 performance claim.
- Raspberry Pi 4 wall-clock, CPU/RSS, websocket responsiveness and full-system profiling remain deliberately deferred to **Stage 9**.

# 0.14.86 — 2026-09-25

- Continue the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 7: conservative Offline-RL Candidate**.
- Consume **only trusted Stage-6 Automatic Correct experiences**. Unknown/rejected outcomes, lack-of-override evidence and incompatible feature-mask rows are excluded from RL training.
- Add a small pure-Python reward-weighted policy-improvement trainer for the existing TinyMLP instead of introducing Torch/TensorFlow or a second heavyweight value network.
- Keep the exact parent TinyMLP immutable. The child update is bounded by sample/epoch/batch caps, reward and advantage clipping, gradient clipping, early stopping, KL regularization to the parent, parameter-distance regularization and a hard parent-relative-L2 projection.
- Treat Manual Correct as the stronger direct signal. Usable Stage-5 timestamp+desired-action samples for the selected parent are replayed every RL update with an explicit higher supervised weight.
- Require repeated trusted support before an action is considered RL-supported. Offline gates block material probability lift or a new argmax on unsupported actions.
- Use a chronological untouched holdout for the offline gate. Record average trusted reward, parent-relative logged-action reward proxy, estimated reward gain, effective sample-size proxy, parent action agreement, mean/max total-variation drift, unseen-context rate, per-action reward/Q proxy calibration, regression count and training time.
- Explicitly label reward evaluation as a **parent-relative logged-action proxy, not unbiased IPS/OPE** because Stage 6 did not persist the full behavior propensity of the Ridge controller.
- Route Stage-7 output through the existing lifecycle: **Offline RL → child Candidate → offline gate → ordinary TinyMLP Shadow A/B**. No RL result can go directly to Active/Live/Control.
- Add an explicit **Offline RL** generation action for both Live and Candidate parents. The action first shows readiness: trusted/compatible samples, train/holdout split, Manual Correct anchors and action support. Insufficient evidence is rejected before a child is created.
- Preserve direct-parent lineage. A parent model/checksum change or new manual feedback during RL invalidates the pending publication; the child is requeued instead of publishing a stale update.
- Keep one heavy learning slot. The gradient loop + offline evaluation run in a clean low-priority isolated Python worker with bounded RAM/wall time; the realtime parent only validates lineage/checksums and publishes the returned artifact.
- Keep promotion blocked for neural/RL Candidates in Stage 7. Diagnostics now report an explicit `offline_rl_stage7_shadow_only` veto rather than mislabelling an RL Candidate as Stage 4.
- Add Candidate diagnostics for RL run status, trusted/train/holdout samples, reward-gain proxy, parent agreement, action drift and unseen-context rate.
- Add regressions for immutable parent, hard distance limit, Manual Correct dominance over conflicting reward, unsupported-action gating, required comparison metrics, trusted-only Stage-6 input, full Candidate lineage/build/persistence, existing neural Shadow routing and no-online-exploration/no-dispatch source boundaries.
- Add a packaged synthetic Stage-7 Offline-RL benchmark; host metrics are informational and must not be presented as Raspberry Pi 4 or real-world reward-performance measurements.
- Green Stage-7 CI benchmark on the final implementation: 192 train / 64 chronological holdout samples, 2 Manual Correct anchors, 3.45 s host update wall time, parent relative-L2 0.00339, holdout reward-gain proxy +0.0420, 100% parent action agreement, mean/max action drift 0.00363/0.01489 TV, zero unsupported new argmax, zero logged-action regressions, Manual Correct fit 2/2 and trained inference p95 418 µs. These are synthetic GitHub-runner measurements; they are not Pi4 results and the reward metric is not unbiased OPE.
- Green CI benchmark on the 0.14.86 implementation: 192 train + 64 holdout trusted-reward rows, 2 Manual Correct anchors, holdout reward-gain proxy +0.0420, 100% parent action agreement, mean TV drift 0.00363, relative-L2 distance 0.00339, zero unsupported argmax/regressions, ~2.90 s trainer / 3.45 s end-to-end benchmark, ~320 KiB RSS delta and 418 µs inference p95 on the GitHub Linux runner. These are synthetic host-local metrics, not Raspberry Pi 4 measurements and not evidence of real-world energy/reward improvement.

# 0.14.85 — 2026-09-24

- Continue the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 6: trusted Automatic Correct outcome/reward pipeline only**.
- Keep Manual Correct completely separate: the existing chart, selected timestamps, explicit desired action, durable Correct operation batches and Stage-5 supervised neural fine-tune are unchanged. Teaching intents are not inserted into the Automatic Correct reward buffer.
- Add a durable `automatic_reward_experiences` journal with one-resolution-per-decision/trial semantics. Each row records the exact agent/generation, decision/trial ID, action/value/time, observation window, target/area, Stage-2 observation + feature mask, prediction inputs, background dependencies, outcome/reward sources, proposed/trusted reward, confidence, attribution reason, source event/origin/reliability and unknown/rejected reason.
- Capture the causal Stage-2 observation at accepted action time. Restart-interrupted pending windows become `unknown`; current/future state is never retroactively fabricated into a past action.
- Trust explicit user reversal only when durable provenance proves an exact-target user/user-intent event inside the observation window.
- Trust presence outcomes only when a verified binary/tracker source belongs to the target area, changed inside the exact observation window and meets the configured confidence/source-reliability thresholds. Experiment rewards are restricted further to that trial's explicit `outcome_sources`.
- Reject cross-area presence attribution. Unrelated binary helpers, missing area mapping, unverifiable user events and other weak evidence never become trusted reward.
- Treat **lack of override as unknown**, even though the legacy preference reward proposed a small positive value. Absence of an expected presence event also remains unknown until a later contract can prove continuous sensor coverage/reliability for the whole observation window.
- **Disable scalar reward learning in Stage 6.** Ordinary delayed Automatic Correct rewards no longer call the legacy live-feedback `policy.update` / model-save / feedback path. The existing explicit manual-demonstration supervised path remains separate and intact.
- Keep experiment/Teaching lifecycle compatibility where those paths already have their own explicit contracts; Stage 6 does not reinterpret their user labels as generic scalar reward.
- Add RAM-backed per-agent Automatic Correct summary diagnostics to the ordinary runtime payload, plus an explicit read-only `GET /api/agents/{agent_id}/automatic-correct` audit endpoint for recent full experiences.
- Add agent-card diagnostics for outcome, proposed/trusted reward, source, confidence/reliability, attribution, trial/decision ID, action timestamp, observation window, buffer counts and unknown/rejected reason without adding a new UI poller.
- Keep the physical authority boundary unchanged: Stage 6 creates no ActionIntent, never calls Executor for dispatch and has no direct Home Assistant service path.
- Add functional regressions for deduplication, restart recovery, weak acceptance, exact-target reversal, same-area presence, cross-room false attribution, unrelated binary sources, missing area mapping, trial outcome-source isolation, Stage-2 action snapshot capture, Manual/Automatic Correct separation and the no-reward-learning boundary.
- Add a packaged synthetic Automatic Correct journal benchmark. Host SQLite timings are informational and must not be presented as Raspberry Pi 4 measurements.
- Green CI benchmark on the 0.14.85 implementation: 512 durable rows (128 trusted / 384 unknown), insert p95 1.67 ms, resolve p95 1.97 ms, RAM summary p95 2.24 µs and ~436 KiB RSS delta on the GitHub Linux runner. These are host-local synthetic measurements, not Raspberry Pi 4 acceptance numbers.

# 0.14.84 — 2026-09-24

- Continue the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 5: existing chart-based Manual Correct + incremental supervised Tiny MLP fine-tune**.
- Preserve the existing Agent/Candidate Correct chart and generation-aware selected-point workflow. No new generic reward button or neural-only Correct UX is introduced.
- Route Correct through the new neural path only when the exact selected direct-parent Candidate genuinely runs a trained, tournament-selected Tiny MLP with a passed offline gate. Ridge/current-backend Correct remains on the established conservative snapshot path.
- Reconstruct every selected neural Correct point from the source model's exact persisted Stage-2 feature mask using causal SQLite historical replay. Missing source features make the point unusable and auditable; current/future state is never fabricated into an old timestamp.
- Persist one correction batch for all selected points with source generation/model checksum, backend, schema/mask, original observed decision, desired decision, as-of observation and unusable reason.
- Reuse the durable `request_id` from Apply Correct as the operation/batch ID. Multiple points submitted together remain one operation; later Correct operations on the same generation contain only newly added/edited labels, while older explicit Correct labels are retained as higher-priority replay protection.
- Make Correct operation recovery idempotent: a replayed durable request returns the already-created child Candidate, and a requeued neural fine-tune safely reuses the same batch ID without duplicate rows or stale sample audit.
- Fine-tune an exact cloned neural parent with a bounded configurable 20–30% correction / 70–80% historical replay mixture, small learning rate, bounded epochs, early stopping, L2 and gradient clipping.
- Protect against catastrophic forgetting with corrected-point fit, untouched historical holdout, parent/child action agreement, regression count/fraction, nearby-context agreement and parent-parameter-distance gates.
- Keep the parent neural model immutable. Failed gates block the child Candidate and preserve the parent; stale feedback requeues the child before publication.
- Structural incompatibility (mask/schema/source revision/model) explicitly switches the Correct path to Full Rebuild and records a visible rebuild reason instead of silently falling back to another backend.
- A passed neural Correct result remains a Candidate in Shadow. Stage 5 still adds no neural Live/Control authority, ActionIntent shortcut, Executor call or direct Home Assistant service path.
- Expose Candidate diagnostics for policy backend, Correct path, Rebuild reason, parent agreement and neural parent distance.
- Add Stage-5 functional regressions for bounded correction weighting, immutable parent, drift gate, disabled online reward updates, causal as-of reconstruction and missing-source audit semantics.
- Add a packaged synthetic incremental-Correct benchmark; host timing is informational and must be rerun on Raspberry Pi for target-class validation.

# 0.14.83 — 2026-09-24

- Continue the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 4: bounded offline supervised Tiny MLP training + neutral Ridge↔MLP tournament**.
- Train Tiny MLP only inside explicit historical Train/Rebuild benchmark passes. The neural backend still rejects `update(... reward ...)`; no live reward learning or online neural mutation is introduced.
- Reconstruct MLP inputs from the same causal Stage-2 observation mask on the existing historical replay cursors. No second Recorder/history scan is added.
- Use accepted historical target behaviour as supervised imitation labels. Own-command acknowledgements remain excluded by the existing provenance boundary. Onset/persistence samples stay training-only; the chronological validation slice remains untouched until scoring.
- Keep resource use bounded for Raspberry Pi: deterministic training/holdout caps, tiny mini-batches, bounded epochs, L2 regularization, global gradient clipping, early stopping and cooperative `TRAINING_BUDGET` checkpoints.
- Add train-only input normalization persisted with the model. Runtime inference uses the persisted normalization and continues to use the existing action abstraction for binary/discrete/setpoint agents.
- Compare Ridge and MLP on the **same held-out onset rows and the same recorded-behaviour metric**. MLP can win only with identical holdout cardinality, required class coverage, the existing Candidate benchmark threshold, resource gates and a strict positive score gain. A tie stays with Ridge.
- Persist the supervised neural artifact separately from `rl_models`: model+checksum, exact Stage-2 mask, source Ridge revision, trainer report, tournament result and selected backend. Ridge remains the authoritative Live policy.
- Isolated training workers return the neural artifact to the realtime parent. The parent publishes it only after the existing job-id, agent-fingerprint and runtime-topology stale-result checks have passed.
- A tournament-winning MLP may drive **Candidate observed Shadow A/B only after the existing Candidate offline gate passes**. Missing/failed selected-neural inference remains an evidence gap instead of silently falling back to Ridge.
- Neural Candidate Shadow still creates no `ActionIntent`, never invokes Executor and has no Home Assistant service-dispatch path.
- Stage-4 neural winners are explicitly **not promotable to Live/Control yet**. This prevents a misleading promotion that would otherwise copy the Candidate's Ridge baseline while its A/B evidence came from MLP. Neural Live/Control authority remains a later-stage capability.
- Discard/prune cleanup retires the Candidate's isolated neural artifact together with the Candidate lifecycle.
- Existing Ridge learning, Correct behaviour, reward semantics, Candidate offline gate, paired Shadow evidence, `ActionIntent`, Executor and physical Home Assistant control remain unchanged outside the explicit neural Candidate Shadow branch.
- Stage-4 regression suite: **1223 tests**. Synthetic GitHub-host trainer probe (`96→32→16→2`, 3666 parameters, 384 train / 160 holdout, 8 epochs) completed in ~4.24 s, added ~392 KB RSS, serialized to ~81.5 KB, reached 94.27% held-out balanced accuracy and ~0.408 ms trained-inference p95. These are host-local CI measurements, not Raspberry Pi 4 results.

# 0.14.82 — 2026-09-24

- Continue the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 3: real tiny MLP inference + persistence in Shadow only**.
- Add a first-class `tiny_mlp` policy backend with deterministic initialization, configurable `selected_features -> 32 -> 16 -> actions` layers, float32 parameter storage, forward inference, common model checksum/version envelope and strict observation schema/mask/feature-order validation.
- Keep neural training deliberately disabled in this release. `TinyMLPBackend.update()` fails closed; persisted Stage-3 models carry `trained=false` and zero training samples. Historical supervised training and Ridge/MLP tournament remain Stage 4 work.
- Reuse the Stage-2 deterministic observation mask and semantic live observation vector. The neural output selects only from the existing policy action values, so binary/discrete targets and continuous/setpoint action bins use the current action abstraction without a new actuator path.
- Add an isolated `TinyMLPShadowService` with its own additive SQLite persistence. Compatible models reload after restart with the same checksum/model revision; schema, mask, feature-order, action-space or architecture changes reinitialize only the untrained Shadow copy and never rebuild/replace the Live or Candidate policy.
- Install the observer after the established final runtime composition. The authoritative Ridge/current `process_agent` path runs first and its return value is preserved exactly. Tiny MLP runs only when the agent mode is literally `shadow`; **Control executes zero neural inference calls**.
- Neural errors are fail-open for the existing Ridge path and are surfaced only as `runtime.tiny_mlp_shadow` diagnostics. The service imports neither `ActionIntent` nor Executor/HA dispatch code and has `dispatch_capability=false`, `physical_authority=false`.
- Preserve Manual Correct, Candidate lifecycle/lineage, rewards, historical training, `ActionIntent`, Executor and physical Home Assistant control unchanged.
- Add packaged `tiny_mlp_benchmark.py` plus CI probe for one, 20 and 50 loaded models, repeated p50/p95/p99 inference, current RSS, startup/load, serialization/deserialization and restart persistence. CI measurements are synthetic host timings, not Raspberry Pi 4 results.
- Add Stage-3 regressions for deterministic initialization, binary/setpoint action mapping, persistence/restart, checksum/schema/mask/order guards, Candidate-ID persistence, Control exclusion and fail-open Shadow observation.
- Full PR CI: **1213 tests** pass on Python 3.11 and 3.13; Docker image/smoke and all configured benchmark steps pass. GitHub Linux host MLP probe: p95 ~0.332 ms for 96→32→16→2; 50 loaded models add ~1.28 MB RSS versus probe baseline. These are not Raspberry Pi 4 measurements.

# 0.14.81 — 2026-09-24

- Resume the Tiny Neural Policy / Correct / Offline-RL master plan with **Stage 2: global semantic observation space + deterministic per-agent feature selection**. The version number is shifted forward because 0.14.76–0.14.80 were used for the completed Raspberry Pi performance series.
- Add observation schema v1: every eligible Home Assistant entity contributes six semantic descriptors — current value, 1 s / 10 s / 60 s deltas, freshness and explicit availability — plus cyclic time descriptors and the existing target-area Home Intelligence forecast descriptors.
- Build an installation-wide possible feature catalog after the existing hard controllable/electrical exclusions. At the plan reference scale of 775 eligible entities this is roughly 4.6k semantic feature candidates without feeding all of them to one policy.
- Reuse the established `select_context_entities` logic rather than creating a second context-ranking system. Per-agent masks keep deterministic entity rank plus feature-level score/reason and preserve entity/area provenance.
- Bound selected feature masks to 16–128 with a 96-feature ordinary ceiling. Existing fast-reactive entity selection remains authoritative and unchanged; a small regression fixture selects 59 semantic features while the 775-entity scale fixture selects 65, both inside the Stage-2 target range.
- Add independent observation schema ID and selected mask ID. Import detects incompatible schema, mask version, feature ordering/payload or checksum and reports NEEDS_RETRAIN semantics.
- Add causal `observation_as_of(...)` reconstruction for future Correct/MLP training. Historical trackers are repositioned to the requested timestamp and their causal state/history is authoritative; future state and future-by-receipt observations remain invisible.
- Encode unavailable/unknown sources explicitly with `available=0` plus missing-feature IDs/count rather than silently interpreting unavailable data as a valid zero measurement.
- Keep the entire Stage-2 selector **off the active Ridge event→intent path**. DiagonalLinUCB continues using its existing ExplicitFeatureSchema/features unchanged; Stage-2 masks are lazily materialized by diagnostics/UI or future backends.
- Expose global/selected/missing feature counts, selected IDs/names, selection score/reason, schema ID, mask ID and feature provenance in agent diagnostics/UI.
- Add a 775-entity CI benchmark. It gates exact global cardinality, 32–128 selected features, zero Stage-2 selector calls during active Ridge features→predict and exact semantic parity before/after mask materialization; p50/p95/p99 and comparable p95 ratio are reported for the >10% investigation gate.
- Final Stage-2 functional run #3418: 4661 possible semantic features → 65 selected; selector materialization 19.80 ms p50 / 21.28 ms p95 outside the hot path; Ridge p95 170.14 µs before vs 168.11 µs after mask materialization (ratio 0.988), with zero selector calls and exact decision parity. These are GitHub-host synthetic timings, not Raspberry Pi 4 measurements.
- Add historical causality regressions for direct timestamps, rewinds, unavailable sources and received-time visibility; the existing full Correct/Candidate regression suite remains unchanged.
- No neural model is active yet. No changes to policy/reward semantics, Correct learning, Candidate lifecycle/promotion, ActionIntent, Executor or physical Home Assistant control.
- Full suite target: **1202 tests**.

# 0.14.80 — 2026-09-24

- Isolate CPU-heavy historical replay from realtime Home Assistant/HTTP/control work in **one clean Python worker process**. Recorder refresh, queue admission, lifecycle and physical control remain parent-owned.
- Preserve the one-heavy-job contract: there is never one training process per device. The existing TrainingQueue/HEAVY_JOBS serialization remains authoritative.
- Add versioned training-job descriptor v1 with app/training revision, agent-config fingerprint, structural runtime-context fingerprint, fixed history bounds, state/registry snapshot, automation hints, schema seed, options snapshot and checksum.
- Guard model publication immediately before the atomic SQLite upsert, then revalidate agent configuration and runtime topology/options in the parent before exposing the result to realtime caches.
- Make aborted/stale worker chunks rollback-safe: restore the exact pre-chunk model, lifecycle, benchmark and cursor, then discard historical experiences newer than the restored model watermark.
- Use keyset-paged `entity_history` reads in isolated workers so a long replay does not keep one SQLite read transaction/WAL snapshot open for the whole scan. Normal runtime keeps the previous high-throughput iterator.
- Supervise worker resources without assuming cgroups: best-effort niceness, configurable RSS ceiling, CPU/RSS/read/write diagnostics, bounded polling and terminate→kill fallback.
- Keep the existing cooperative replay budget inside the child process. The process boundary removes Python GIL/allocator/GC competition from the realtime parent; the budget still prevents the child from consuming unlimited host resources.
- Ship `/app/pi_training_profile.py` in the add-on. It collects repeatable **idle / training / Correct / training+Correct / steady-events / burst** traces, including HTTP p50/p95/p99, available runtime latency/backlog metrics, training progress, RSS, process CPU and I/O.
- CPU normalization is explicit: `one_core_percent = CPU_seconds / wall_seconds × 100`; `host_percent = one_core_percent / logical_cpu_count`.
- CI covers a real clean-subprocess historical replay plus worker cancellation/rollback, stale-config rejection, restart lifecycle, guarded model publication and keyset-reader parity.
- No Raspberry Pi 4 performance numbers are claimed from GitHub runners. The packaged profiler is the acceptance tool for before/after measurements on the actual device.
- No changes to replay rewards/order, policy semantics, Correct, Candidate lineage/promotion, ActionIntent, Executor or physical Home Assistant service dispatch.
- Parent-crash protection records parent PID/start-token in the versioned job, stops orphaned replay through a watchdog and refuses model publication after parent loss.
- A configuration change during training forces the newer agent configuration to `needs_retrain` after stale-result rollback; stale qualification can never survive.
- Full suite target: **1189 tests**.

# 0.14.79 — 2026-09-24

- Re-profile historical RoomBelief reconstruction after the 0.14.76–0.14.78 performance fixes and add a bounded shared context layer only around exact duplicate causal requests.
- Share immutable exact-as-of RoomBelief/AdaptivePresence snapshots between the existing onset and persistence replay cursors within one heavy training job. Mutable cursor/model state is never shared.
- Make cache identity causal and versioned: exact timestamp, event/received-time watermarks, visible-row fingerprint, topology revision, semantic-reliability revision, home-checkpoint identity, RoomBelief/AdaptivePresence versions and the active policy/schema/feature contract.
- Keep the established 30-second historical rebuild as the authoritative miss path. Rewind, late received data, future-by-receipt data, topology changes and feature-contract changes are covered by regression tests.
- Bound Raspberry Pi memory by default to 32 snapshots / 8192 source-weighted units; the LRU exists only for one training job and is never persisted.
- Expose cache hits, misses, evictions and actual RoomBelief render executions through historical-training diagnostics.
- Add a deterministic profile matrix for 1/5/20 synthetic agent timelines, 8/32/64 context sensors and static/dynamic histories. CI gates exact forecast parity and render-work reduction; process CPU time is measured directly; wall-clock/RSS remain informational host measurements.
- Final CI profile: all cases preserve exact forecast parity and reduce duplicate RoomBelief renders by 25%. In the representative dynamic 20-agent/64-sensor case CPU falls from 5.7755 s to 4.4976 s (1.284× speedup), with 25% cache hit-rate and 4768/8192 cache units used. Tiny fully-static cases remain sub-second and can be neutral/slightly slower due to snapshot bookkeeping.
- No changes to replay rewards, learned samples, policy update order, Candidate lineage, Correct, ActionIntent, Executor or physical HA dispatch.
- Full suite target: 1176 tests.

# 0.14.78 — 2026-09-24

- Remove the final synchronous SQLite write found on the normal Home Assistant websocket ACK path: own-command `ack_event_id` / `ack_time` provenance now queues in RAM and is persisted by the existing background provenance writer.
- Keep physical-control semantics unchanged. Command reservation/dispatch, Engine pending acknowledgement, reward timing, ActionIntent and Executor safety remain synchronous exactly as before; only audit metadata persistence is deferred.
- Batch queued acknowledgement updates in one transaction. Repeated ACKs preserve the legacy contract: the latest non-null event id wins while the first acknowledgement timestamp remains authoritative.
- Preserve strong explicit-read behavior: reading a provenance decision forces that decision's queued ACK durable before the SQLite SELECT.
- Add an integration regression and CI benchmark that hold the shared Store writer mutex in another thread while delivering a real own-command `state_changed`; websocket ingest must finish without waiting for SQLite and the ACK must still become durable after the lock is released.
- Extend provenance diagnostics with queued/coalesced/flushed ACK counts.
- No changes to replay order, observations, rewards, policies, Candidate lineage, promotion, Correct, ActionIntent, Executor or Home Assistant service dispatch.
- Full suite target: 1167 tests.

# 0.14.77 — 2026-09-24

- Change cooperative training preemption from **checkpoint-scoped** to **burst-epoch-scoped** scheduling. A heavy worker now performs one strict scheduler yield per realtime/user-priority burst and then returns to the normal bounded work/sleep quantum.
- Repeated `state_changed` / realtime-inference extensions inside the same bounded burst no longer multiply sleep by the number of fine-grained replay checkpoints.
- Preserve the existing 450 ms realtime burst cap and 200 ms cooldown. A new burst still forces an immediate yield; an explicit user action such as Correct can escalate an active realtime epoch once.
- Keep the existing 35 ms continuous-work bound and 65% cooperative duty target after the strict realtime yield, so sustained sensor traffic cannot starve historical learning.
- Add deterministic virtual-time coverage for 64 micro-checkpoints, burst extension, realtime→Correct escalation and steady 2/4/10 Hz HA traffic.
- Add `tools/benchmark_training_qos.py` to CI. The benchmark reports wall-clock work/sleep accounting and does not claim Linux process CPU utilisation.
- Preserve the persisted `training_cpu_duty_cycle` option name for compatibility, but expose diagnostics/UI as a **cooperative wall-clock duty target** rather than a CPU-utilisation measurement.
- No changes to replay ordering, samples, rewards, models, Candidate lineage, ActionIntent, Executor or physical-control semantics.

# 0.14.76 — 2026-09-24

- Remove the quadratic Live Correct chart lookup path. Observed Desired and physical Current are now merged in one forward pass over the already ordered streams instead of rebuilding complete timestamp lists for every rendered point.
- Preserve the exact Correct evidence contract: recorded runtime Desired only, physical Current from entity history, direct-parent Candidate comparison, pre-range seed behavior, duplicate timestamp resolution, `None` values and the existing 95-second stale-gap boundary.
- Make ordinary Correct/Teach history reads read-only. They no longer force `Teaching.flush()` and Live Correct no longer executes schema DDL while serving a chart or point request.
- Merge persisted `decision_history` rows with bounded RAM snapshots taken before and after the SQLite SELECT so a concurrent background flush cannot make a freshly observed Desired disappear from the interactive chart.
- Pre-index repeated Teach observed-history as-of lookups as well, keeping the older Teach/point inspector semantics unchanged.
- Add deterministic 1k/2k/4k/8k scaling coverage. CI gates exact old/new output parity plus linear optimized work growth; wall-clock speedup and chart JSON size are reported but are not brittle pass/fail thresholds.
- Add regressions proving Correct reads complete while the shared Python Store writer mutex is held and that interactive reads never invoke `Teaching.flush()`.
- No policy, reward, model, Candidate lineage, ActionIntent, Executor or physical-control semantics change.

# 0.14.75 — 2026-09-24

- Lock the current chart-based **Correct** and Candidate direct-parent behavior as permanent Stage-1 regression contracts; no Correct UX, reward, promotion, ActionIntent or Executor semantics are changed.
- Add a common persisted policy envelope with explicit `policy_backend`, backend/model-format version, feature-schema ID, feature-mask ID and model checksum.
- Preserve all legacy persisted agents: models without an explicit backend remain `diagonal_linucb` and do not require Rebuild merely because the envelope was introduced.
- Reject explicit unknown or unavailable backend identifiers instead of silently loading their payload as the current policy family.
- Align the existing Full Ridge shadow challenger with the same backend envelope while keeping it non-production and non-dispatching.
- Reserve `tiny_mlp` in backend capabilities for later stages only. 0.14.75 contains no neural training, neural inference in the product path or neural physical authority.
- Add a diagnostics-only Pi-oriented backend benchmark harness for inference p50/p95/p99, bounded update cost, model memory, 20/50-agent projections, serialization/deserialization and projected event→intent inference overhead.
- Add nine Stage-1 regression tests; full suite target: 1150 tests.

# 0.14.74 — 2026-09-23

- Fix the missing **Runtime debug log** section in Diagnostics & technical details.
- Explicitly serve `/runtime_debug_ui.js`; 0.14.73 referenced the asset from `index.html` but the base HTTP handler returned 404.
- Add the opt-in runtime debug summary to the hot `/api/status` payload so ON/OFF state, buffer count, event → intent p95 and active spans remain visible across normal UI refreshes.
- Keep the diagnostics read path RAM-only and avoid Engine.status()/historical aggregate reads.
- Add regression coverage for both static asset delivery and hot-status integration.
- Full suite target: 1141 tests.

# 0.14.73 — 2026-09-23

- Speed up explicit historical training without shortening the 7-day training window or changing reward/benchmark semantics.
- Raise the explicit training cooperative CPU duty cycle from 55% to 65% while retaining the 35 ms maximum continuous-work slice.
- Replace the old long realtime blackout behavior with reason-aware QoS: HA state changes request 300 ms priority, inference requests 400 ms, and repeated realtime traffic is capped to a 450 ms burst followed by a 200 ms cooldown in which replay can run.
- Keep longer interactive priority for explicit user workflows such as Correct; only HA realtime reasons use the shorter cap.
- Increase historical-experience persistence batches from 64 to 128 rows to reduce SQLite/WAL commit overhead.
- Increase the shared replay RAM query cache from 8,192 to 16,384 rows so the onset and persistence temporal trackers reuse more SQLite results instead of evicting them.
- Reuse successful Recorder coverage in RAM across repeated Rebuilds: an identical seven-day target/context range is skipped, while later runs fetch only a 30-minute overlap plus the new tail. A timed-out/skipped Recorder slice is never marked as complete coverage.
- Migrate only previously shipped defaults; explicit custom tuning remains authoritative.
- Add regression coverage for bounded realtime event storms and preservation of longer non-realtime interactive priority.
- Full suite target: 1139 tests.

# 0.14.72 — 2026-09-22

- Add an opt-in runtime debug logger inside **Diagnostics & technical details**.
- Show `event → intent p95` for the recent 60-second window and the retained telemetry window directly in Diagnostics.
- Add **Start debug log / Stop debug log** controls. Logging is disabled by default and stores only a bounded in-RAM ring buffer (4096 rows); it does not add disk writes or a new poller.
- While enabled, trace event passes, per-target/per-agent inference, Candidate lifecycle work and every shared `HEAVY_JOBS` owner. The panel surfaces currently active spans with age/thread/context.
- Log every `event_to_intent` latency sample together with the current recent p95 while debug logging is enabled. With logging disabled the hot observation path remains O(1).
- Add **Download log** beside the toggle. The JSON export includes the full bounded trace, active spans, telemetry snapshot, heavy-job owner, TrainingQueue state, Candidate-worker health, engine scheduler/realtime state and active thread list.
- Add seven regressions for disabled overhead, active-span visibility, event→intent logging, heavy-job tracing, API routes, UI controls and runtime instrumentation.
- Full suite target: 1132 tests.

# 0.14.71 — 2026-09-22

- Fix Candidate Correct failing during training with `ValueError: Stable correction base schema is incompatible`.
- Root cause: Stage-3 residual schema evolution tried to semantically remap a persisted stable base whose policy/schema version or feature dimensions did not match the current explicit feature contract. Rejecting the remap was correct for safety, but the exception incorrectly failed the whole Candidate.
- Detect incompatible stored correction bases before conservative Stage-3 fine-tuning and route the hidden Candidate through the existing historical `teach_rl` rebuild under the current schema.
- Preserve the Live parent unchanged while the compatibility rebuild runs; only the hidden Candidate is rebuilt.
- Keep old feature indexes isolated: no old numeric dimension is silently reinterpreted as a current semantic feature label.
- Run the normal full-rebuild offline gate after schema-upgrade training before future Shadow A/B can begin.
- Automatically recover the specific 0.14.70 failed Candidate on startup by requeuing it as `schema_upgrade_rebuild`, preserving its lineage and Correct feedback.
- Add seven regressions for current/legacy schema compatibility, rebuild routing, immediate scheduling, startup recovery and offline-gate coverage. Full suite contains 1125 tests.

# 0.14.70 — 2026-09-22

- Fix Candidate generations that remain indefinitely at `Queued · queue #1` while diagnostics show `Heavy job: idle`.
- The Candidate card's `candidate_worker` queue is a lifecycle queue owned by `AgentCandidateManager`, not the normal historical TrainingQueue. In 0.14.69 an unhandled lifecycle/decorator/SQLite exception could terminate that scheduler thread while the durable Candidate row remained queued, leaving no heavy job to execute it.
- Make the Candidate lifecycle scheduler resilient: per-Candidate, list and maintenance exceptions are caught and retried instead of terminating the scheduler for all generations.
- Add a single-flight recovery worker if the primary Candidate scheduler thread exits unexpectedly. Enqueue and Candidate status reads verify scheduler liveness, so an already-persisted queued Candidate can recover without requiring a new correction.
- Expose Candidate worker health in the Candidate status contract: alive state, heartbeat age, last error, error count and restart count.
- Throttle repeated identical worker-error events to one event per 30 seconds to avoid log storms while retaining diagnostics.
- Keep Candidate Correct semantics unchanged: exact direct-parent snapshot -> conservative correction/schema stages -> offline gate -> future Shadow A/B. No changes to ActionIntent, Executor or Home Assistant service dispatch.
- Add five 0.14.70 worker-recovery regressions, including a functional scheduler-fault recovery test; full suite contains 1118 tests.

# 0.14.69 — 2026-09-22

- Fix delayed Candidate-card hydration when Home Assistant Ingress transiently reports the iframe as hidden during initial navigation.
- Allow the first Candidate lifecycle read even while hidden, and refresh immediately when the document becomes visible or the first Live-agent payload confirms runtime readiness.
- Preserve the existing 4 s Candidate lifecycle cadence; the hydration fix is event-driven and does not add a faster database poller.
- Make Correct Candidate work explicit instead of appearing as an unexplained `Queued` state while the normal historical TrainingQueue is empty.
- Surface a dedicated `candidate_worker` queue contract with queued/active state, queue position, blocker and phase-aware progress on the existing Candidate card.
- Serialize Conservative Correct with the shared `HEAVY_JOBS` gate so snapshot fine-tune/offline scoring cannot silently compete with historical training or discovery.
- Add cooperative `TRAINING_BUDGET` checkpoints across Correct context reconstruction, supervised updates and offline scoring to preserve Ingress/realtime CPU priority.
- Keep Correct semantics unchanged: exact Live snapshot → conservative supervised fine-tune → same-row offline regression gate → future Shadow A/B; no destructive historical rebuild is introduced.
- No reward, schema, parent-model, promotion, ActionIntent, Executor or Home Assistant service semantics are changed.
- Add six regressions covering initial Candidate hydration plus Candidate Correct queue visibility, shared heavy-work serialization and cooperative CPU budgeting.
- Full suite contains 1113 tests.

# 0.14.68 — 2026-09-22

- Fix a Candidate lifecycle deadlock where a hidden Candidate could already own a pending TrainingQueue job while its durable Candidate state remained `queued`.
- Previously, `_start_build()` returned immediately for any non-null `queue.status_for(candidate_id)`; that left the Candidate permanently queued, so Shadow comparison never started and the card stayed at `Future samples 0` / `No fresh Shadow observation yet`.
- Add explicit Candidate queue-claim semantics. Pending Teach jobs are adopted/upgraded atomically to `teach_rl` and the Candidate advances to `building`.
- Replace incompatible not-yet-active pending jobs for feedback-undo full rebuild and Autonomous continuation with the exact requested lifecycle job.
- Never mutate an already-active external/history job. The Candidate manager waits for it to finish and claims the intended build on the next poll.
- Apply the same lifecycle repair to Correct/Teach, feedback-undo full rebuild and Autonomous continuation.
- Preserve the safety contract that `queued` and `building` Candidate weights do not run Shadow inference. Fresh Candidate events begin only after a successful build reaches `comparing` / `ready`.
- No event→intent, ActionIntent or Executor changes.
- Add four regressions covering pending-job adoption, active-job waiting/recovery, full-rebuild replacement and the Shadow-state boundary.
- Full suite contains 1107 tests.

# 0.14.67 — 2026-09-21

- Add bounded, Correct-driven semantic reliability for local presence evidence. The calibrator learns only from explicit binary Correct supervision and remains separate from the action policy.
- Admit humidity, temperature and moisture as RELIABILITY_CONTEXT with zero occupancy authority. Environmental context never means occupied/unoccupied by itself and no fixed “high humidity makes radar bad” rule is encoded.
- Require both-class Correct support and out-of-fold source correctness before learning any context-conditioned trust. Unsupported or ambiguous context stays exactly neutral at reliability factor 1.0.
- Learn local-sensor disagreement as an optional reliability context when Correct evidence shows that disagreement predicts source errors.
- Reliability context may only down-weight supported local evidence; it can never boost a source above its unconditioned quality.
- Keep transport and semantic reliability distinct: communication_reliability still represents source availability/transport health, while semantic_reliability represents Correct-driven evidence trust.
- Apply the same semantic reliability profile in live RoomBelief fusion, Adaptive Presence and causal historical replay.
- Persist bounded reliability calibration separately under `semantic_reliability_v1`; Candidate lineage copies are deduplicated by stable supervision_event_id and cannot inflate support.
- Record each Correct reliability-calibration result in the durable broad-context metadata and surface the latest result in Correct Learning Debug.
- Keep runtime evaluation RAM-only over already-materialized area sources: no SQLite access, no whole-HA scan and no new broad event→intent fanout.
- Restrict presence-reliability learning to fast binary/power agents; arbitrary climate or continuous-target Correct feedback cannot become occupancy supervision.
- Full suite contains 1103 tests.

# 0.14.66 — 2026-09-21

- Recognize real mmWave local signals including `stationary_energy`, still/move energy and explicit stationary/moving target-distance channels.
- Treat radar energy as local raw activity evidence: it improves RoomBelief observability and Adaptive Presence capability but never directly asserts room occupancy.
- Treat target-distance channels as nonoccupancy context only; they are never calibrated occupancy probabilities or direct virtual-presence raw sources.
- Share one target-relative evidence-role contract between RoomBelief and Correct broad snapshots: LOCAL_EVIDENCE, BOUNDARY_ARRIVAL_PRECURSOR, TRAJECTORY_CONTEXT and RELIABILITY_CONTEXT.
- Keep humidity/temperature in RELIABILITY_CONTEXT only, and keep remote PIR/radar activity as TRAJECTORY_CONTEXT rather than target-room occupancy truth.
- Support explicit `boundary_for` / `arrival_precursor_for` metadata as a short-lived runtime-only arrival prior. Boundary evidence can raise arrival probability but never `occupancy_now`, is not serialized, and is cleared with movement state after startup.
- Add sparse target-area → explicit-boundary-source event fanout so a mapped cross-room precursor wakes the target agent immediately without restoring whole-house presence fanout.
- Treat camera/detection/presence scores as raw non-probability evidence until independently calibrated; only explicitly probability-like sources retain probability semantics.
- Preserve automation thresholds such as bathroom >22 / <12 for 3 s as structural baseline metadata only; RoomBelief source semantics do not hardcode those thresholds.
- Keep Stage-5 reliability calibration out of this release. No new SQL/full scans are added to event→intent and Control/Executor authority is unchanged.
- Full suite contains 1093 tests.

# 0.14.65 — 2026-09-21

- Add residual-targeted Correct schema evolution after bounded Stage-2 margin repair leaves explicit supervision unresolved.
- Rank broad historical context against remaining Correct residuals with residual-weighted cross-validation instead of generic whole-home correlation.
- Limit automatic fast-target schema additions to LOCAL_EVIDENCE, BOUNDARY_ARRIVAL_PRECURSOR and TRAJECTORY_CONTEXT; humidity/temperature RELIABILITY_CONTEXT never becomes occupancy proof.
- Add at most two context entities per Candidate build, while preserving configured input filters and the normal schema-capacity limit.
- Support pre-0.14.63 Correct facts with bounded bulk historical as-of reconstruction.
- Migrate existing policy statistics by semantic feature label so shifted interaction slots cannot reinterpret old weights; initialize new feature slots from priors and reset calibration evidence.
- Rebuild both stable parent and schema-changed Candidate offline scores from the same raw entity_history timeline through SQLiteTemporalTracker + each policy's current policy.features, never legacy serialized feature indexes.
- Rebuild opposite-class stability anchors from the same raw historical feature contract after schema evolution.
- Refresh Candidate benchmark provenance from the schema-changed raw-history held-out replay before any later promotion.
- Report missing_context when no eligible discriminator exists or a bounded schema challenger still leaves any explicit supervision unresolved.
- Surface Missing context and automatic schema enrichment on the existing Candidate card without new polling.
- Keep all Stage-3 work on Candidate build paths; realtime event→intent inference and Executor authority are unchanged.
- Full suite contains 1083 tests.

# 0.14.64 — 2026-09-21

- Replace positive-only hard Correct repair with pairwise margin repair: reinforce Desired while explicitly penalizing the strongest competing wrong arm.
- Require a small positive decision margin, not only tie-broken class fit; publish before/after min/mean margins and unresolved supervision IDs.
- Bound repair by global rounds and per-supervision-event round budgets; stop early when fit/margin no longer improves.
- Re-check the originally selected opposite-class stability anchors after hard repair.
- Separate lineage parentage from optimization ancestry: audit/A-B parent stays unchanged, but Candidate weights restart from the newest retained offline-passed Candidate or Root Live.
- Never use an `offline_blocked` / failed Candidate as the next Correct weight base.
- Keep accumulated supervision flowing from the direct lineage parent after the weight reset.
- Expose correction base, margin diagnostics and stop reason through Candidate status and final runtime composition contracts.
- Keep all Stage-2 work on Candidate build paths; realtime event→intent inference and Executor authority are unchanged.
- Add deterministic reproduction showing 12 Desired-only updates cannot cross a strongly established wrong `DiagonalLinUCB` arm while pairwise repair does.
- Full suite contains 1065 tests.

# 0.14.63 — 2026-09-21

- Add a durable generation-independent `supervision_event_id` for Correct/Teach facts and deduplicate active Candidate training rows by supervision event instead of physical lineage copies.
- Capture one bounded historical broad-context snapshot after explicit feedback only, preserving existing target/actuator/electrical exclusions and keeping the event→intent hot path unchanged.
- Persist semantic context roles: `LOCAL_EVIDENCE`, `BOUNDARY_ARRIVAL_PRECURSOR`, `TRAJECTORY_CONTEXT`, `RELIABILITY_CONTEXT`; humidity/temperature remain reliability context rather than occupancy evidence.
- Store a fresh bounded as-of RoomBelief reconstruction plus source ages/recent deltas with each Correct context snapshot.
- Retain readable Home Assistant numeric-state thresholds, hold durations and action services as baseline metadata; automations remain structural priors, never ground truth.
- Add frozen-schema residual diagnostics: fit count/ratio, unresolved Correct supervision IDs and residual class distribution.
- Extend Correct Learning Debug with supervision-lineage counts and per-label broad context.
- Add Stage-1 regression tests for supervision deduplication, exclusions, semantic roles, baseline parsing, residual diagnostics and hot-path isolation.
- Full suite contains 1056 tests.

# 0.14.62 — 2026-09-21

- Fix full **Export debug** failing at the global 12 s GET safety timeout.
- Replace the long synchronous browser GET with a bounded asynchronous export job: POST starts the work, short GETs poll progress, and a final lightweight download endpoint serves the finished JSON.
- Keep the global 12 s read guard unchanged for normal UI/API reads; debug export no longer disables or weakens that protection.
- Allow only one heavy debug export at a time on low-power systems. Repeated clicks for the same agent attach to the existing job; another agent gets a clear conflict instead of starting competing history reconstruction.
- Keep finished reports in RAM for 10 minutes, then expire them automatically. No debug payload is persisted to SQLite.
- Show live progress directly on the button as `Exporting… N%`.
- Yield between reconstructed Correct points so realtime inference/Ingress can continue to make progress.
- Preserve all learning, Candidate, promotion, training and physical-control semantics.
- Full suite contains 1046 tests.

# 0.14.61 — 2026-09-21

- Fix **Export debug** doing nothing in 0.14.60.
- The button helper file was packaged and referenced by `index.html`, but the base HTTP handler did not expose `/debug_export_ui.js`; Ingress therefore returned 404 and the click handler was never installed.
- Serve `debug_export_ui.js` explicitly before runtime readiness gating, matching the other core static assets.
- Keep the 0.14.60 Correct-learning endpoint, export bounds and all learning/runtime semantics unchanged.
- Add a regression that fails if the helper is referenced by the UI but not reachable through the shipped HTTP handler.
- Full suite contains 1042 tests.

# 0.14.60 — 2026-09-21

- Add **Export debug** directly to every Live agent workflow card and every Candidate card.
- One click downloads the full bounded Correct-learning JSON: up to 256 Correct labels, ±120 s context windows and up to 768 raw rows per correction point.
- Keep the export single-flight per button with visible `Exporting…` / `Downloaded ✓` states so repeated clicks cannot launch overlapping historical reconstructions.
- Candidate export now accepts URL-encoded generation references such as `candidate:...` and resolves the same durable lineage as the Live root.
- Package and syntax-check the shared `debug_export_ui.js`; Candidate workflow buttons use responsive wrapping so the extra action does not compress the card.
- No policy, feedback, Candidate, promotion, training or physical-control semantics are changed.
- Add 5 release regressions; full validation suite contains 1041 tests.

# 0.14.59 — 2026-09-21

- Add a bounded, trusted-client-only Correct learning diagnostic endpoint at `/api/agents/{agent_id}/debug/correct-learning`.
- Summary mode exports Candidate lineage, retained model schemas, Correct labels, build/offline evidence, manual-feedback journal state, manual-context scores, Context Tournament state and current room evidence.
- `detail=full` adds per-label feature reconstruction, historical sensor-only comparison, cross-generation predictions and bounded raw context windows around each Correct point.
- Keep diagnostics observational: RoomBelief/AdaptivePresence reconstruction uses a cloned state and does not mutate production hysteresis, false-ON counters, Candidate state, policy weights or HA devices.
- Add hard bounds for labels, context entities, raw rows and history windows; full reconstruction remains opt-in.
- Add 4 regression/contract tests; full validation suite contains 1036 tests.

# 0.14.58 — 2026-09-21

- Fix newly created Correct/Teach Candidates that could remain permanently without Shadow events after build completion.
- Candidate-live polling could cache an empty generation set while the Candidate was still queued/building; synchronous Conservative Correct finishes inside `_start_build`, which previously did not invalidate that cache.
- Invalidate Candidate Shadow lifecycle caches after `_start_build` as well as asynchronous `_finish_build_if_ready`, so the newly observable Candidate joins passive HA-event and heartbeat inference immediately.
- Preserve observed-only Candidate history, offline promotion gates, reward semantics and physical-control isolation; this hotfix changes lifecycle cache visibility only.
- Add 0.14.58 regression coverage; full validation suite now contains 1032 tests.

# 0.14.57 — 2026-09-21

- Change user-visible **Discard** semantics to retire the whole unpromoted Candidate cycle. Hidden ancestor Candidates are no longer resumed after the visible leaf is discarded.
- Preserve discarded lineage metadata for audit, but remove its surrogate agents/models so future Correct/Change decision starts again from the current Live agent.
- Add a one-time migration that detects rollback-shaped branches left by older Discard behavior and retires them instead of allowing Gen 14/15-style resurrection after upgrade.
- Fix the exact Correct failure shown as `KeyError: 'candidate_id'`: deep-lineage enqueue may return a lineage status with `generation_id`, and workflow creation now accepts either status contract.
- Refresh the durable Live-parent model/config snapshot exactly when a new Candidate branches from Live. A Live agent rebuilt from scratch therefore cannot accidentally compare a new Candidate against stale lineage metadata.
- After Discard, the next Candidate cycle starts at **Gen 1** relative to the current Live generation. Full Rebuild remains a Live-agent reset and does not restore retired Candidates.
- Candidate physical-control isolation, paired-evidence gates, promotion checks and historical Correct labels are unchanged.

# 0.14.56 — 2026-09-21

- Fix the Live agent workflow action cache so a mode-only transition from Paused to Shadow immediately changes **Start Shadow** to **Pause Shadow**.
- Include `mode` in the action-render signature; previously the card header could already show SHADOW while the cached action row still reflected PAUSED.
- Add a regression reproducing the real path where training state remains PAUSED and only the agent mode changes.
- No training, policy, Candidate, reward, benchmark or physical-control semantics changed.

# 0.14.55 — 2026-09-21

- Fix Train/Rebuild semantics: **Train** now continues an already trained agent from its saved historical cursor and learns newly available data; it no longer resets a completed model just because progress is already 100%.
- Keep first-ever Train and schema-invalidated `needs_retrain` agents on the safe full-build path.
- Make **Rebuild** the only explicit action that clears the selected Live agent model, benchmark and cursor and replays local history from the beginning.
- Stop the Candidate HTTP layer from turning Live Rebuild into a hidden Candidate generation. After Candidate Discard, Rebuild now stays on the Live agent instead of making the discarded Candidate appear to return.
- Protect lineage integrity: while a current Candidate still exists, Live Rebuild returns a conflict asking the user to Discard or Promote it first.
- Keep full Candidate rebuilds for feedback-undo only; feedback corrections still preserve the immutable Live parent until promotion.

# 0.14.54 — 2026-09-20

- Fix the remaining `context_challenger_started` storm after 0.14.53: ordinary online `policy.update()` no longer rotates `tournament_revision`.
- Online rewards, manual demonstrations and other incremental weight learning still rotate `model_revision` and are persisted normally, but paired future-only Context Tournament evidence is not discarded.
- A genuinely fresh Train/Rebuild/replacement policy still gets a new `tournament_revision`; active schema changes and challenger reselection still invalidate old proof.
- `context_challenger_started` now reports `evaluation_reason` and `evaluation_champion_revision` for immediate diagnosis of any future reset.
- Add regressions proving online learning and lazy decay preserve challenger samples, while a fresh policy instance receives a distinct Tournament identity.

# 0.14.53 — 2026-09-20

- Fix repeated `context_challenger_started` bursts caused by deterministic lazy policy decay rotating the same `model_revision` that Sensor Tournament used as its future-only epoch identity.
- Add a separate persisted `tournament_revision`: real RL learning rotates both model and Tournament revisions, while the 60-second lazy decay rotates only provenance `model_revision`.
- Context Tournament now resets challenger proof only for a real learned champion revision change, active-schema change or challenger reselection; ordinary time decay no longer discards collected challenger evidence.
- Preserve backward compatibility: models without `tournament_revision` fall back to their existing `model_revision` on first load.
- Add regressions proving lazy decay keeps the challenger epoch/samples while a real learned policy update still invalidates old proof.
- Fast-light timing learning remains weight-only and does not rotate either Tournament epoch identity or physical-control semantics.

# 0.14.52 — 2026-09-20

- Speed up historical training replay without changing rewards, labels or policy semantics: incremental FeatureJournal reads now use two disjoint indexed ranges instead of an `event_time OR received_time` predicate that could scan old history on every empty step.
- Add an `(entity_id, received_time, event_time)` index for late-packet replay; ordinary event-time increments continue to use the existing entity/event-time index.
- Preserve the previous exact per-entity newest-64 ordering after merging the two causal branches, including late and out-of-order observations.
- Add regression coverage comparing the new split-range result to the legacy OR query and verifying SQLite chooses the received-time index.
- Include the open PR #130 Sensor Tournament fix: quality persistence now supplies 12 values for 12 columns, with restart/shadow regression coverage.
- Keep the 7-day manual training window, bounded RAM replay cache, Candidate lineage, Correct history and physical-control guards unchanged.

# 0.14.51 — 2026-09-20

- Make Candidate decision tiles last-known-state displays: `Desired`, `Candidate Desired` and Candidate confidence remain available until a newer real decision replaces them.
- Keep the existing 95-second freshness window as metadata only. Freshness no longer turns an observed decision back into `—` on the card.
- Preserve `shadow_active` as a freshness signal, separate from the last observed Candidate decision shown to the user.
- On restart, warm the latest Parent/Candidate decision once from durable decision history and keep subsequent 1-second card polling RAM-first.
- Harden the browser cache so sparse/heavy Candidate status payloads cannot erase a non-null last decision for the same generation.
- Keep paired A/B evidence, promotion gates, Correct history gap semantics and Candidate Executor isolation unchanged.

# 0.14.50 — 2026-09-20

- Fix intermittent Candidate-card `Desired` disappearing while `Candidate Desired` stays visible.
- Treat Parent Desired and Candidate Desired as two independently observed operational values, each with the existing 95-second freshness limit.
- Candidate-only passive/heartbeat observations no longer clear a still-fresh Parent Desired solely because their event ID differs from the Parent's last observation.
- Expose `parent_decision_paired` so diagnostics can distinguish an independently fresh display pair from a true same-event A/B pair.
- Keep paired future A/B evidence, comparison scoring, promotion gates and Candidate Executor isolation strictly same-event-only; no evidence semantics are relaxed.
- Preserve the 0.14.49 Candidate heartbeat, Correct chart fixes, seven-day training window and RAM-first hot paths.

# 0.14.49 — 2026-09-20

- Fix the quiet-home Candidate Shadow heartbeat. The intended 30-second refresh can now observe the same Home Assistant state revision again; revision dedupe still suppresses duplicate event-driven requests.
- Keep sparse Parent/Candidate Desired visible in Correct for the existing 95-second observed-decision validity window. A single real Shadow observation now draws a horizontal state segment instead of an invisible zero-length SVG move.
- Preserve genuine runtime gaps after the stale cutoff. No historical Desired is synthesized and policy replay remains disabled.
- Give direct Parent and Candidate Desired different dash patterns so identical G2/G3 decisions do not completely cover one another.
- Show separate Current, Parent and Candidate point counts in the Correct status line to make missing-generation telemetry immediately visible during debugging.
- Preserve Current history, seven-day training, RAM replay cache, reward/model/promotion semantics, Candidate Executor isolation and physical-control guards from 0.14.48.

# 0.14.48 — 2026-09-20

- Fix the remaining Correct chart Current regression. Recorder state is now projected across the selected range: the last state at/before `Od` is drawn from `Od`, and the last known state is extended to `Do`.
- Do not apply Candidate/Desired's stale-decision timeout to physical Current. A device that stays OFF or ON for ten minutes now renders a continuous Current line instead of two disconnected invisible points.
- Make normal Rebuild reuse the previous feature schema and selection metadata in RAM before learned heads are cleared. Policy weights are still rebuilt from scratch; only expensive sensor-selection work is retained.
- Scope the schema cache to the agent's active explicit training job so global model invalidation cannot accidentally resurrect an old schema.
- When first-time feature screening is genuinely required, stream only policy-admissible context entities plus the target instead of every archived entity.
- Add a bounded per-training replay LRU shared by onset and persistence temporal cursors. Repeated exact small history queries can now be served from RAM; the cache is capped at 8192 rows by default and disappears with the job.
- Keep the 0.14.47 seven-day training window, 55% cooperative duty cycle, 35 ms maximum uninterrupted work slice and realtime preemption unchanged.
- Preserve durable raw history, feedback, model checkpoints, benchmark/evidence and Candidate safety semantics.

# 0.14.47 — 2026-09-20

- Restore the Correct chart's physical Current history. Candidate charts now read Current directly from target entity_history instead of deriving it from Candidate observation rows, so gaps in Candidate inference no longer erase the real device-state curve.
- Fix Gen 2+ / Gen 3+ Candidate realtime routing. Active Candidate observers are indexed by durable lineage root_agent_id rather than agent_candidates.parent_agent_id, which becomes a Candidate surrogate after Gen 1.
- Limit explicit Train/Rebuild to a rolling seven-day history window anchored to current time. Older archive remains durable but no longer multiplies every interactive retrain.
- Clamp interrupted legacy 10+ day training windows forward into the new seven-day window on Resume.
- Remove fixed inter-chunk pauses from explicit selected-agent training with a dedicated agent_training_pause_ms=0 option. Discovery and background Recorder work keep the existing 1500 ms safety pause.
- Increase explicit training cooperative duty from 20% to 55%, reduce maximum uninterrupted Python work from 50 ms to 35 ms, and cap throttle sleeps at 0.5 s. Fresh HA state_changed events still request strict realtime priority.
- Preserve one-heavy-job FIFO, Candidate Executor isolation, durable history/evidence, and all 0.14.46 RAM-first hot-read behavior.

# 0.14.46 — 2026-09-19

- Move the 1 s Candidate live-card path to RAM. Current comes from the websocket-backed Engine state map; Candidate/Parent Desired, confidence and timestamp come from the in-memory generation runtime. SQLite is now only a cold restart/backfill source for these tiles.
- Keep the latest observed decision snapshot for every active Candidate generation in RAM on every inference, even when the existing durable 30 s history heartbeat does not need to write another row.
- Cache the active direct Parent/Candidate A/B edge in RAM so target transitions do not execute a SQLite lookup before outcome evaluation. Lifecycle mutations invalidate the cache synchronously.
- Cache hidden Candidate IDs, including retained lineage surrogates, in RAM. Normal live-agent enumeration and candidate-membership checks no longer query Candidate tables repeatedly.
- Prefer Engine.all_agent_configs for passive Candidate root configuration and Engine.models for already-materialized policy schema reads.
- Preserve persistence boundaries: models, training state, user feedback, promotion state, decision history and paired future evidence remain durable. Active RL policies were already resident in Engine.models, so this release deliberately avoids a second mutable model cache.
- Preserve Executor/HA isolation for Candidate Shadow and all 0.14.45 event-driven fallback semantics.

# 0.14.45 — 2026-09-19

- Fix false errors when switching a trained agent from Paused to Shadow. The successful mode PATCH is now separated from the subsequent layered UI refresh, so a transient renderer problem cannot be reported as a failed mode change or generate duplicate alerts.
- Harden retained Live-card mode/decision nodes and Candidate preference metric tiles against transient DOM replacement during layered refreshes.
- Give Candidate generations a persistent event-driven Shadow fallback instead of relying exclusively on Parent/Live `process_agent`. Active Candidate dependencies are indexed in memory from the target, explicit inputs, Parent schema, Candidate schema and target-area sources.
- Keep websocket work minimal: `state_changed` only queues Candidate observation; policy inference runs later on the existing Candidate worker.
- Prefer and deduplicate against normal Parent inference by Engine state revision. Passive fallback runs only when the same/newer revision was not already observed through the shared Parent path.
- Add a bounded 30-second Candidate Shadow heartbeat for periods where Parent is paused or no relevant event reaches Parent. The heartbeat records failed attempts and never self-wakes into a retry loop.
- Passive Candidate observations never touch Executor or Home Assistant services and never fabricate a Parent prediction. They use explicit `candidate-passive:` event IDs; A/B paired evidence still requires a real shared Parent+Candidate prediction event.
- Preserve training, discovery, reward, benchmark, promotion and physical-control semantics.

# 0.14.44 — 2026-09-19

- Replace misleading per-chunk training progress with a continuous whole-agent training progress contract. Recorder/screening/replay counters remain visible as the current stage and may restart between chunks without resetting the global percentage.
- Add a whole-training ETA derived from real wall-clock end-to-end progress, including Recorder waits, Raspberry-Pi cooperative throttling and completed replay chunks. Current-stage ETA and rows/s remain separate diagnostics.
- Overlay the in-memory global training progress onto the active agent card without adding periodic SQLite writes.
- Add a monotonic TrainingQueue lifecycle revision. Completion of one agent and start of the next forces a fresh cache-bypassing agent-list read, so cards cannot remain stuck on stale TRAINING state.
- Restore lifecycle actions hidden by the Generation Workflow action row: a trained `mode=paused` agent gets **Start Shadow**, an active Shadow can be paused, and `training_state=paused` gets **Resume training**.
- Keep the 20% Pi-safe training CPU duty cycle and 50 ms continuous-work slice unchanged. Long training is reported truthfully rather than accelerated at the cost of Home Assistant/UI responsiveness.
- Preserve discovery, model, reward, benchmark, Candidate, Teach/Correct and physical-control semantics.

# 0.14.43 — 2026-09-19

- Fix the false `Train failed: Cannot set properties of null (setting 'textContent')` alert after a successful manual Train queue admission.
- Make the retained-card P0 renderer tolerate the Generation Workflow layer replacing the original action row. Missing legacy mode controls are now treated as intentional ownership by the newer UI layer.
- Separate Train HTTP admission from the subsequent UI refresh. A renderer/refresh exception after a successful POST is logged for automatic retry instead of being reported as a failed Train request.
- Preserve TrainingQueue, discovery, model, Candidate, Teach/Correct and physical-control semantics.

# 0.14.42 — 2026-09-19

- Fix clean-install discovery completeness: the classifier uses the configured 10-day activity window, so the first low-memory scan now backfills the older part of that same window instead of importing only the most recent 24 hours.
- Keep the deep scan Raspberry-Pi friendly: state/value targets use minimal no-attribute Recorder responses in 24-hour windows; only attribute-only targets such as HVAC setpoints, cover position and humidity require bounded full-state history.
- Repair existing 0.14.41 installations automatically with one post-ready `deep_history_reconcile` pass when the durable full-window marker is missing. Later restarts stay quiet.
- Fix Recorder circuit-breaker data loss: discovery now waits cooperatively through a Recorder backoff and retries the same chunk instead of treating skipped chunks as successful zero-row reads.
- Fix the post-discovery agent-list refresh by using a per-discovery revision request key, bypassing the intentional 3-second `api/agents` polling cache.
- Add discovery reason diagnostics for inactive targets and expose whether the full discovery window has been completed.
- Preserve manual device selection: newly discovered agents remain WAITING/PAUSED and no training starts until the user explicitly presses **Train**.
- Preserve model, reward, qualification, Candidate, Teach/Correct and physical-control semantics.

# 0.14.41 — 2026-09-19

- Restore exactly one automatic low-memory controllable-device discovery pass on a genuinely clean installation, after HTTP/realtime startup is ready. Established installs with existing agents remain quiet and periodic Recorder maintenance stays disabled.
- Restore the pre-async-Rescan activity threshold override of 1 through the full async discovery path, including the TrainingQueue discovery-priority wrapper.
- Separate discovery from training: auto-discovered agents remain WAITING/PAUSED and are never placed into the initial-training queue. The user explicitly chooses which device to train with **Train**.
- Refresh the agent list immediately after a completed discovery run so newly detected devices appear without waiting for a later polling cycle.
- Preserve one-heavy-job resource protection, explicit Train/Resume/Rebuild/Teach queueing, existing model/reward/qualification semantics and physical-control guards.

# 0.14.27 — 2026-09-18

- Make Correct history genuinely observed-only for live generations. The Correct chart and point inspector now read the recorded `decision_history` plus the target entity's observed state history directly; they no longer invoke Teach-RL policy replay merely to draw the chart.
- Give fresh Home Assistant events strict short-lived priority over historical training. A state change opens a 0.75 s interactive window and the actual debounced inference pass extends priority for 1.0 s; the training worker yields at its next checkpoint so Shadow/Control inference is not left behind offline replay.
- Correct chart/point reads request the same cooperative priority window before touching SQLite; saving a Correct label gives its required context-signature reconstruction a 2.0 s interactive window as well.
- Cache the moving 30-second Room Belief replay window across forward samples. Rewinds still rebuild causally, but normal chronological replay promotes old window rows into per-entity seeds instead of re-querying every seed at every feature timestamp.
- Preserve observation-contract v12 semantics while advancing the moving Room Belief seed: late fast-journal observations remain gated by event and received time and can become the authoritative seed when their timestamp exits the active 30-second window.
- Add recent 60-second p95 telemetry for inference and event→intent latency. The UI shows this current window only (or — when there are no recent samples), so a one-off startup stall does not remain displayed for hundreds of later decisions.
- Preserve model, reward, feature-schema, qualification, provenance, Candidate, Correct/Teach, rollback and physical-control semantics. No retraining or raw-history deletion is required.

# 0.14.26 — 2026-09-18

- Fix the post-upgrade cold-start window where the HTTP API exposed a half-built Engine before runtime composition and realtime inference had actually started. Status remains available, but agent/live endpoints now stay in explicit startup state until the runtime is ready.
- Avoid creating a redundant `entity_history(entity_id,ts,id)` F22 index during runtime composition. The existing `entity_history(entity_id,ts)` secondary index already carries the INTEGER PRIMARY KEY/rowid tie-breaker; rebuilding a second index over hundreds of thousands of rows could consume minutes of CPU/I/O on Raspberry Pi before Shadow predictions appeared.
- Reduce incremental replay SQL batches from 150 to 32 entities so one SQLite statement cannot monopolize the process for long stretches even when total query count is already low.
- Remove redundant outer SQLite sorting from bounded UNION replay queries; the causal merge already performs the authoritative Python ordering.
- Lower the shipped explicit-training target from 25% to 20% cooperative duty cycle and the maximum continuous work slice from 75 ms to 50 ms. Values equal to the previous shipped defaults migrate automatically; other explicit user tuning remains unchanged.
- Preserve model, reward, qualification, Candidate, Correct/Teach, provenance, rollback and physical-control semantics. No retraining or history deletion is required.

# 0.14.25 — 2026-09-18

- Replace repeated per-entity temporal as-of reconstruction with bounded incremental replay cursors for selected policy inputs.
- First access and genuine timestamp rewinds use indexed bulk per-entity LIMIT queries; forward movement consumes only newly eligible rows and repeated requests for the same timestamp perform no SQLite read.
- Split historical replay into independent onset/anticipation and dwell-persistence cursors, and evaluate each cursor's requested timestamps in chronological order to avoid artificial rewinds between feature samples.
- Keep at most 64 temporal samples per selected input, including large forward jumps, while retaining bulk rewind support so overlapping agent dwells cannot leak future state into earlier features.
- Preserve the Room Belief replay contract: every query still reconstructs the same causal 30-second home window, but source seeds are fetched in indexed bulk rather than one SELECT per source.
- Extend observation-contract replay incrementally across both event time and received time. Late-arriving fast observations remain invisible before receipt and become visible causally without rebuilding the whole selected-input view.
- Keep the v12 same-timestamp fast-journal/archive merge rule and transition-edge semantics unchanged.
- Expose temporal replay diagnostics in History: SQL query count, forward advances, rewinds and estimated reduction versus the former per-entity as-of query path.
- Preserve reward math, feature schema, policy version, qualification thresholds, provenance gates, raw history, Candidate lineage, Correct/Teach labels, rollback and physical-control guards.

# 0.14.24 — 2026-09-18

- Batch historical replay audit writes into bounded SQLite transactions instead of committing one transaction for every completed dwell. The default batch size is 64 rows and remains configurable.
- Preserve crash safety: replay facts are flushed before model save, and the existing model history watermark still removes any facts committed by a failed pass.
- Load existing historical experience keys once per agent so replay deduplication no longer needs a write transaction merely to discover that a dwell was already processed.
- Batch the matching provenance audit rows as well, and preload replay provenance for target rows so the Stage-06 own-command exclusion does not reintroduce per-dwell SQLite lookups.
- Make feature screening schema-aware: only agents without a persisted model and still using wildcard inputs run the broad precursor scan.
- Reuse the persisted schema for later training chunks and Resume. Explicit Teach/Correct feature selections also bypass the broad whole-home scan.
- Do not even open the screening archive cursor when no agent in the batch needs feature discovery.
- Move broad-screening duplicate suppression into a SQLite change-only stream; raw bounded rows are still retained for fast occupancy/activity driver scoring.
- Preserve the provenance boundary in the batch path: own-command acknowledgements remain excluded before any policy update, and accepted/excluded replay provenance is journaled in bounded batches.
- Add a cooperative checkpoint after expensive target-edge precursor fan-out so one transition cannot monopolize the training worker between archive checkpoints.
- Preserve policy/reward math, qualification thresholds, raw history, Candidate lineage, Correct/Teach labels and the one-heavy-job safety boundary.

# 0.14.23 — 2026-09-18

- Make **Apply Correct** a durable, idempotent two-phase operation: the HTTP path stores a client request ID and returns `202 Accepted` before Candidate orchestration.
- Add a tiny restart-safe workflow-request worker. Requests left in `processing` are re-admitted after restart; repeated delivery of the same request ID never creates a duplicate correction edge.
- Keep the Correct dialog visible while the backend is busy. It now opens from the already-rendered card, retries metadata/history independently, and tracks the durable request after an HTTP timeout instead of blindly submitting the correction again.
- Add priority admission to historical training: `Teach/Correct Candidate` work runs before explicit user Train/Rebuild, which runs before automatic initial training; FIFO order is preserved inside each priority class.
- Do not preempt an already active heavy replay in this release. Interactive work becomes the next admitted heavy job, preserving the single-heavy-job safety boundary.
- Keep models, raw history, Correct/Teach labels, Candidate lineage, settings, generations and rollback state unchanged. No retraining or data migration is required.

# 0.14.22 — 2026-09-18

- Fix a restart regression that marked freshly trained policy-v11/schema-v12 models as NEEDS_RETRAIN before the observation contract was installed.
- Make storage migration version-monotonic: it quarantines only truly legacy pre-v10/schema11 models and leaves exact compatibility decisions to the active observation feature contract.
- Repair agents already affected by 0.14.21 when the persisted model is current and the historical benchmark evidence is still intact: passed benchmarks return to qualified + Shadow; non-passing completed benchmarks return to paused + Shadow.
- Do not auto-repair genuine configuration invalidations: changing input entities or action bounds still clears benchmark evidence and remains NEEDS_RETRAIN until retrained.
- Restore the saved training cursor/progress for repaired current-contract models; raw history, models, feedback, Candidate lineage, TrialRecords, Teach labels and rollback state are preserved.
- No threshold change and no Control bypass; Control still requires qualified state and the existing promotion/control guards.

# 0.14.21 — 2026-09-18

- Complete the post-training lifecycle: every completed policy with a persisted model returns to Shadow, even when its historical benchmark is insufficient for Control.
- Keep Control qualification strict: failed/insufficient benchmark results remain `training_state=paused`, so they can observe in Shadow but cannot enter Control.
- Preserve true Pause for interrupted/error training and explicit user CPU-saving pauses.
- Add explicit Shadow and Pause controls to agent Settings; Shadow is available only when a learned model exists and no rebuild/training is active.
- Wake realtime inference immediately after training finalization so a completed model does not wait for an unrelated HA event before becoming visible.
- No data/model migration or retraining is required for existing persisted policies.

# 0.14.20 — 2026-09-18

- Restore a complete cold-start lifecycle: auto-discovered agents now queue their first historical base-policy training automatically instead of remaining indefinitely in WAITING.
- Keep the first build on the real Live/base agent. Candidate generations are not created until the parent has a persisted model.
- Repair existing auto-created WAITING/PAUSED agents without a model on the next discovery/rescan by admitting them to the existing FIFO.
- Preserve Raspberry Pi resource bounds: exactly one heavy training job at a time, existing training duty-cycle throttling, no bypass of benchmark/qualification or Control safety gates.
- Update status/rescan/UI copy so automatic initial training is visible as active/queued instead of misleading users to press Train for every discovered agent.

# 0.14.19 — 2026-09-18

- Fix a Chromium/Ingress UI freeze during training caused by the confidence diagnostics observing the entire document subtree while also mutating that subtree.
- Make confidence metric text/style writes idempotent and observe only direct Device-agent card replacement; nested confidence decoration can no longer recursively wake its own MutationObserver.
- Keep the existing 2 s confidence refresh, 250 ms lightweight Current/Desired path and training CPU budget unchanged.
- Frontend-only hotfix: no retraining, data migration, policy/reward/schema change or physical-control change is required.

# 0.11.2 — 2026-09-14

- Separate historical Teach from Wrong decision; Wrong decision keeps its existing immediate correction path unchanged.
- Make Teach points persistent supervised RL examples instead of runtime overrides.
- Default the Teach chart to the last 10 minutes and add a visible gray translucent drag selection on the dark chart.
- Re-screen the broad eligible HA context from historical as-of states; allow strongly supported hidden sensors to replace occupied feature slots.
- Queue the normal full offline rebuild on the selected schema, then fine-tune rebuilt LinUCB heads with active Teach examples.
- Replay the same historical window using the new base RL policy after training; Teach labels remain visible as reference points.
- Keep Undo deterministic: remove the supervised label and retrain from history plus the remaining active Teach labels.
- Preserve the single heavy-job FIFO and bounded historical replay for Raspberry Pi operation.
- 218 automated tests pass on Python 3.11 and 3.13; anticipation simulator and Docker smoke test pass.

# 0.11.0 — 2026-09-14

- Reduce agent cards to Shadow/Control, Wrong decision, Settings and Teach; move other operations and diagnostics into Settings.
- Add zoomable historical teaching with precise as-of inspection, target labels and per-agent undo.
- Make button labels independent of base RL matrices: one correction changes a matching decision even after thousands of old samples; undo preserves unrelated learning.
- Route taught decisions through Control Executor with explicit user-label provenance, revalidation and normal device/qualification guards. Shadow dispatches nothing.
- Retire conflicting button labels after a genuine physical user correction; option reordering invalidates old categorical labels.
- Distinguish current-policy historical replay from recorded Desired; record future decisions in bounded batches with 31-day retention.
- Bound dense radar-history replay by indexed sampling; inspect selected points exactly and never borrow future/live home forecasts.
- Refresh Current through a lightweight 500 ms loop and bootstrap cards without waiting for diagnostics; prevent overlapping refreshes.
- 207 automated tests plus local browser checks. No model migration required from 0.10.9.

# 0.10.9 — 2026-09-14

- Add always-visible Naucz: label Desired without sending an HA service or imposing a manual hold, including Shadow and Paused.
- Keep Naucz / popraw as explicit physical Current correction plus learning.
- Persist contextual labels and policy updates; show the resulting model prediction and calibrated confidence.
- Prevent historical-training races; preserve pending physical outcomes and defer schema promotion while they exist.
- Route search through the active renderer; reconcile card ownership by agent ID and respect hidden cards in CSS.
- Preserve the 0.10.8 startup freeze fix; no DOM observer or new polling loop.
- 186 tests passed; local browser verified teaching, correction and search.

# 0.10.6 — 2026-09-13

- Fix crash before HTTP startup: manual context learning accessed core.STORE while it was None.
- Keep entrypoint imports free of database/runtime initialization; prepare adapters and manual learning after Store exists.
- Attach realtime timing and manual event observers before engine, event stream and history workers start.
- Report initialization-wrapper failures through startup status; keep HTTP diagnostics available.
- Make settings.APP_VERSION the canonical runtime version; adapters no longer overwrite it.
- Add four isolated packaged-entrypoint tests, including real HTTP requests during blocked initialization.
- Add network-isolated container readiness smoke check to CI; package checks cover every JS file and current version.
- 174 tests passed. Existing 0.10.5 models, manual correction features and data remain compatible.

# 0.10.1 — 2026-09-13

- Fix frontend startup ReferenceError from the removed toggleExplore function.
- Version every browser script URL to prevent stale/mixed JavaScript after upgrades.
- Execute app.js in a Node VM regression test and verify first API request, refresh timer and UI handlers.
- 153 tests passed; clean browser startup and experiment menu verified on a local fixture.
- Existing models, experiment results and Control configuration are preserved.

# 0.10.0 — 2026-09-13

- Add per-agent context experiment menu: presence, environment and other-device activity.
- Learn online with a separate sparse contextual bandit and interleaved baseline observations.
- Persist budgets, outcomes, model weights and manual-correction backoff across restarts.
- Bound physical probes, preserve Executor guards, and never reward ACK or interrupted observations.
- Retain qualified version-10/schema-11 models without retraining; experiments default off.
- Preserve latest main's FIFO training queue, realtime light timing and transactional Control handoff.
- 152 tests passed, including 25 experiment tests; local browser settings flow verified.

# 0.9.2 — 2026-09-13

- Fix Control transition blocked globally by unrelated unreadable automation configurations.
- Treat partial automation scans as visible diagnostics; disable and verify known target automations.
- Preserve successfully parsed target mappings across failed reads and restarts.
- Refresh cached mappings on successful edits and remove deleted or identity-replaced automations.
- Report missing configuration IDs and invalid responses per automation.
- 107 tests passed, including the HTTP mode-change regression and failed OFF confirmation.
- Retains trained 0.9 models and the bootstrap/presence fixes from 0.9.1.

# 0.9.1 — 2026-09-13

- Fix bootstrap failure after 8192 live events: aggregate bounded live statistics instead of buffering raw events.
- Commit shared model and history checkpoints together; failed installation preserves both.
- Distinguish PIR/presence from radar distance, thresholds, firmware and connectivity.
- Prefer binary presence over raw energy on the same device and area, while preserving agent policy context.
- Recognize custom PIR/motion binary sensors independently of integration brand.
- Add source diagnostics with entity, area and reason; count actual transitions separately from no-arrival trials.
- 97 tests passed, including bootstrap under 12000 concurrent live events and 30000-update bounded-memory regression.
- Existing 0.9 policies are retained. Re-run Home Model bootstrap; agent retraining is not forced.

# 0.9.0 — 2026-09-13

- Modular Context → Shared Home State → PolicyBackend → ActionIntent → Executor → Reward pipeline.
- Shared area transitions and occupancy forecasts at 1/3/5 seconds, manual streaming bootstrap.
- Single audited Executor for device commands, automation takeover and Verify; zero service calls in Shadow.
- Own command ACK recognition, event re-evaluation after in-flight commands and bounded retry.
- Exponential forgetting, age-weighted replay and timing-aware Reward v2.
- Manual training, one heavy job, disk-backed replay and recoverable checkpoints.
- Home Intelligence, inference exports, mathematical contributors and resource telemetry.
- Safe 0.8 migration preserves data, archives incompatible models and requires manual retraining.
- Deterministic inference; micro-exploration remains disabled.
- 84 regression tests and a learned anticipation simulator. Physical HA/Pi 4 targets remain unmeasured.


## 0.8.0 — feature-complete baseline (2026-09-12)

This release promotes the tested 0.7.14 implementation to the first relatively feature-complete 0.8.x baseline. The focus is predictable per-agent training, low Raspberry Pi resource use, broad Home Assistant context and safe Shadow→Control operation.

- Agent discovery no longer starts offline RL training automatically. Each agent waits for an explicit **Train** action.
- Only one training job can run at a time by default.
- Broad historical context screening is streamed from SQLite in bounded batches instead of materializing millions of rows in Python RAM.
- The replay phase materializes only the target plus the context entities selected for the active agent.
- Home Assistant Recorder reads use one worker by default and a longer background yield.
- Temporal state history stores compact state objects and a shorter per-entity deque.
- Rescan discovers targets only; it never starts training.
- Interrupted automatic jobs from 0.7.13 are paused on startup and can be resumed manually.

# Changelog

## 0.7.13
- Fix ESPHome/LD2411 context exclusion: configuration `number`/`select`/`switch` siblings no longer remove `sensor`/`binary_sensor` channels such as `kitchen_presence_presence` from training.
- Keep direct actuators and explicit electrical-unit telemetry excluded while preserving ESPHome sensory siblings.
- Force a new broad historical context rebuild so newly admitted ESPHome sensors are imported from Recorder and can compete during feature screening.
- Add measured replay progress, work counters and phase-specific ETA during long policy rebuilds instead of freezing the UI at 13%.
- Add a preparation pipeline explaining target discovery, context import, sensor screening, historical replay, benchmark and readiness.
- Surface eligible/selected ESPHome context counts and preserved sibling diagnostics.

## 0.7.12
- Make the context candidate universe broad by default: every parseable Home Assistant entity may compete during historical feature screening.
- Remove domain/name/device-class/diagnostic/hidden blacklists from context admission.
- Restrict electrical exclusion to explicit electrical `unit_of_measurement` values only (V/A/W/VA/var/Wh/kWh/Ah/ohm, etc.).
- Stop whole-device electrical blacklisting; a non-electrical sibling remains eligible even on a Shelly/ESPHome device.
- Preserve controllable-device hard exclusion, including Entity Registry siblings of detected actuators.
- Keep live CPU bounded by selecting a compact predictive subset after broad historical screening; fast targets retain 1/3/10 s time-series features.
- Refresh all eligible candidate histories once on the v0.7.12 training revision so phone/car/weather/virtual/custom entities can compete immediately.

## 0.7.11
- Fix ESPHome LD2411/LD24xx Still/Move Energy (%) false-positive electrical classification that could blacklist the entire radar device, including Presence.
- Add first-class numeric activity context for AI detection/radar scores.
- Import fast behavioural histories without 60-second numeric downsampling during model revision/Rebuild.
- Rank binary occupancy and numeric activity drivers against historical target ON/OFF transitions.
- Surface primary/ranked behavioural drivers in diagnostics.
- Preserve dedicated electrical-meter exclusions including Shelly 3EM.

## 0.7.10
- Discover the real occupancy/presence driver of fast lights from historical ON/OFF edge association instead of relying on HA area/name heuristics.
- Reserve historically proven presence drivers in the compact context even when the sensor is in another/unassigned HA area or the legacy automation targets a group/device/script indirectly.
- Use the discovered primary occupancy driver to anchor historical ON/OFF replay, including delayed legacy OFF actions.
- Refresh only occupancy/presence Recorder history before a feature-revision rebuild so previously omitted radars can be rediscovered without a full Recorder bootstrap.
- Add diagnostics for `Primary occupancy driver` and historical edge-association score.
- Treat detected/clear and occupied/unoccupied presence states as strong centered categorical states in addition to on/off.

## 0.7.9
- Narrow electrical-device filtering: a single battery-voltage sensor no longer blacklists useful occupancy/lux/temperature siblings on the same physical device.
- Keep direct electrical telemetry excluded, while whole-device exclusion is now reserved for dedicated meter-like devices such as Shelly 3EM.
- Fast binary agents use a compact causal context (default max 8 entities) and no longer fill unused slots with unrelated whole-home signals.
- Down-weight clock features for fast light/switch agents so short 1/3/10 s sensor sequences dominate simple presence-driven rules.
- Rebuild fast-policy schemas from the existing local archive; full Recorder bootstrap is not repeated.

## 0.7.8
- Fix 0% candidate confidence for reproducible devices whose historical transitions cannot be mapped to a literal HA automation target.
- Candidate qualification now benchmarks chronological held-out **recorded target behaviour**; HA automations remain the primary structural/context prior but are no longer a hard attribution gate.
- Binary ON/OFF benchmark remains balanced across actions, so an always-OFF model still cannot qualify on class imbalance.
- Benchmark diagnostics now report transition origins (`automation_assisted`, `anonymous_external`, `manual`) and detected automation-rule count.
- UI shows **Candidate confidence** while training/paused and **Live confidence** only after realtime inference exists, avoiding misleading 0% cards.
- Training revision v12 rebuilds policies from the existing local archive; no full Recorder bootstrap is required.

## 0.7.7
- Replace CANDIDATE/DORMANT lifecycle with explicit TRAINING / QUALIFIED / PAUSED states.
- Persist per-agent historical training start, cursor, end and progress.
- Add Resume: preserve model/experiences/benchmark and continue from the saved cursor to current data.
- Make Rebuild a true full reset of model/benchmark/cursor followed by complete historical indexing.
- Checkpoint long per-agent indexing in configurable chunks and automatically resume unfinished cursor-based jobs after restart.
- Keep TRAINING and PAUSED agents out of normal realtime inference; only QUALIFIED agents consume steady-state inference/training CPU.
- On completed pass, benchmark >78% moves the agent to QUALIFIED + Shadow; lower/insufficient candidates move to PAUSED.
- Rebuild broadly refreshes eligible Recorder sensor history so newly added sensors can participate; Resume refreshes only target + selected context.

## 0.7.6
- Treat historical Home Assistant automation behaviour as the primary candidate benchmark.
- Add chronological held-out automation imitation scoring; binary targets use balanced ON/OFF accuracy.
- Require >=78% benchmark with sufficient samples for QUALIFIED state.
- Mark lower-confidence/insufficient candidates DORMANT, dim their cards, block Control and skip normal inference/training.
- Add single-agent Rebuild & benchmark from the local archive.
- Reserve context slots for automation trigger/condition entities to improve rule-behaviour reproduction.
- Narrow post-bootstrap Recorder context maintenance to entities used by qualified policies.
- Preserve controllable-device/electrical exclusions and short 1/3/10 s fast time series.

## 0.7.5
- Exclude voltage, current, power, energy, reactive/apparent power, power factor, frequency and related electrical telemetry from every RL context.
- If any entity on a physical device is electrical-meter telemetry, exclude every sibling entity of that device; meters such as Shelly 3EM are therefore invisible to learning.
- Remove power/energy sensors from sensor recommendations.
- Fast light/switch agents now learn primarily from a short event-time series: current context plus ~1 s, 3 s and 10 s deltas.
- Bump the feature/training revision so existing policies rebuild from the local archive without a full Recorder re-import.

## 0.7.4
- Exclude every directly controllable Home Assistant entity from every agent input context.
- Exclude all Entity Registry siblings that belong to a detected controllable physical device, including sensor/diagnostic-style entities exposed by that actuator device.
- Keep the exclusion global across agents: one actuator may never become another agent's predictor.
- Apply a hard runtime zeroing guard for excluded entities so a stale schema cannot reintroduce actuator features.
- Clear in-memory policy schemas when Entity Registry device membership changes.
- Bump the feature/policy/training revision and rebuild policies from the existing local archive without re-importing Recorder history.

## 0.7.3
- Added a local-first fast-control profile for lights/switches: same-area/same-device/semantic occupancy sensors are reserved and ranked above remote automation hints.
- Shortened fast binary temporal features to seconds instead of minutes so neighbouring-room presence cannot keep a light ON long after the dedicated room sensor changed.
- Added causal replay anchors: historical ON/OFF actions are associated with the nearest dedicated local occupancy edge. For OFF, delays inherited from old HA automations are compressed back to the local vacancy edge.
- Stable-dwell replay for fast lights stops reinforcing ON after the primary local occupancy sensor becomes vacant (and OFF after it becomes occupied).
- Upstream/adjacent occupancy may still provide a weak early ON cue, but it cannot define OFF timing.
- WebSocket event debounce reduced to 25 ms and event-driven inference now schedules only agents affected by the changed entity; the 1 s proactive tick remains as fallback.
- Agent diagnostics now expose the primary local sensor, upstream cues and the latest context trigger.
- Training revision bumped; policies rebuild from the existing local archive without a full Recorder re-import.

## 0.7.2
- Fix own HA service echoes being classified as manual override.
- Discard unproven legacy holds; explicit Control releases manual hold.
- Parallel per-target execution, background polling and stale-state protection.
- Cancel superseded unacknowledged light intent without bypassing configured timing.
- Preserve existing model, context selection, calibration and training revision.
- Add control provenance and latency diagnostics.

## 0.7.1
- Control now takes priority by disabling matching automations and stopping their running actions.
- Verify OFF before transitioning; retry runtime failures with backoff. No auto-restore in Shadow.
- Match literal action destinations, excluding condition/template references.

## 0.7.0
- Shared acknowledgement, settling and persistent manual-priority lifecycle.
- Immediate manual preference learning, per-agent timing and context settings.
- Causal as-of replay, purged validation boundary and action-specific confidence.
- Device-limit quantization, duplicate-controller blocking and retry backoff.
- Readable Python sources; additive SQLite migration and connection cleanup.
- See RELEASE_0_7.md and TEST_REPORT.md.

## 0.6.0
- Changed the default interaction horizon to ~1 second; ordinary light/switch behavior is reactive to precursor events rather than 5–60 s speculative prediction.
- Reduced realtime inference debounce from 150 ms to 75 ms.
- Added chronological held-out confidence calibration: recent replay is evaluated before being folded into training, and runtime confidence is capped by empirical backtest reliability.
- Added held-out accuracy/sample count and structural-vs-calibrated confidence diagnostics.
- Manual historical actions use ~1 s precursor context; automation/external transitions use event-time context so immediate automations do not train against pre-trigger states.
- Fixed historical reward so short but normally accepted lighting dwells are positive evidence rather than being punished merely for ending inside the old 90-second window.
- Strong historical negative reward now primarily represents a rapid explicit user correction of an automatic/external action.
- Fixed binary/categorical context encoding so ON/home/open is strongly separated from OFF/not_home/closed, making presence and motion useful precursor signals.
- Removed feedback-window serialization for genuine desired-state reversals and shortened auto-agent action cooldowns for responsive lighting/switch control.
- Reuses the existing history archive and rebuilds policies without repeating the full Recorder bootstrap.

## 0.5.2
- Reworked the six agent metrics from one cramped row into a readable 3×2 grid on desktop while retaining the existing 2-column mobile layout.
- Emphasized Current and Desired state tiles so control intent is easier to scan.
- Persisted expanded per-agent diagnostics across the 4-second UI auto-refresh and across page reloads.
- Improved the diagnostics disclosure header and small card spacing/details without changing the RL/control runtime.

## 0.5.1
- Fixed target-state leakage that could make an ON device predict OFF simply because historical OFF transitions usually started from ON.
- Changed offline replay from transition-only learning to desired-state RL: stable accepted dwells contribute a bounded set of persistence experiences in addition to anticipatory onset experiences.
- The controlled property is no longer fed back as a policy feature; it is used only by the HOLD/control gate.
- Added Current vs Desired state to the agent UI.
- Control now blocks by default while enabled Home Assistant automations still target the same entity, preventing controllers from fighting each other. Shadow remains fully compatible with existing automations.

## 0.5.0
- Replaced the 192-bucket whole-home hash with 128 explicit, collision-free per-agent features.
- Added agent-specific relevance selection from the whole HA candidate pool (automation hints, area/device relations, sensor needs, semantic locality and historical precursor timing).
- Added temporal features: current value, ~1 min delta, ~5 min delta and recent-change recency.
- Target entities now expose their actual controlled property to the policy (brightness, setpoint, position, etc.).
- Added multi-horizon predictive RL heads (5/15/30/60 s by default, with longer target-specific horizons).
- Added historical-support and context-novelty estimates; Control is blocked when support is too low or context is too novel.
- Sensor recommendations now evaluate the context selected for the specific agent instead of the entire house globally.
- Dimmable-light 0% actions now use `light.turn_off` explicitly.
- Reuses the existing long-term history archive; upgrading from v0.4.x rebuilds policies without repeating the full Recorder bootstrap.
- Preserves realtime WebSocket inference, automation priors, direct-control verification, conflict warnings and confidence-first agent sorting from v0.4.x.

## 0.4.1
- Added ACTED / HOLD / BLOCKED / WAITING / ERROR control diagnostics.
- Added Verify control and Home Assistant service-call telemetry.
- Added warnings for enabled automations that also target the same entity.
- Automation/script overrides no longer count as negative human corrections.

## 0.4.0
- Added near-real-time WebSocket inference and predictive offline replay.
- Added read-only automation scanning as structural feature priors.
- Added Entity Registry filtering, broader device discovery, agent search/sorting and manual rescan.
- Reused the v0.3 long-term history archive during policy upgrades.
