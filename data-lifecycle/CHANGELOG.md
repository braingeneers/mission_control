2026-05-22 15:38 | docs | restructure README for backup operators and deletion web app users
2026-05-22 15:39 | backup pipeline | preserved slashful source keys and surfaced source access badkeys
2026-05-22 16:07 | validation skill | added two-run backup reprocessing check skill
2026-05-23 12:17 | backup service | add production scheduler entrypoint for Mission Control
2026-05-23 12:43 | backup service | include timezone in scheduler next-run log
2026-05-23 12:44 | backup service | show scheduler timezone as PST or PDT
2026-05-23 12:48 | backup service | make scheduler timezone logs consistent
2026-07-12 18:20 | backup service | add daily replicated volume sync to scheduled backup image
2026-08-17 21:00 | backup pipeline | make stage0-stage4 runtime inputs overrideable for stage-native Nextflow execution
2026-08-18 14:35 | backup pipeline | add Stage 3 memory heartbeats, comparison accounting, and a fail-before-upload majority guard
2026-08-18 17:20 | backup service | move the replicated-volume scheduler and sync implementation to mission_control
2026-08-20 | lifecycle | adopt zero-byte retention markers and monthly advisory report generator
2026-08-21 | v36 | move active workflow runtime and policy into mission_control/data-lifecycle and retire the web image
2026-08-21 | v38 | improve retention PDF layout and publish compact date-grouped Slack report text
2026-08-27 | v39 | replace the 9 GB Braingeneers/Anaconda base with a digest-pinned Python slim runtime, install only workflow dependencies and pinned command-line tools, and replace the sole `braingeneerspy` wrapper with the existing explicit NRP boto3 client
2026-10-25 | v40 | copy stored object bytes with smart_open compression disabled on source and destination; cover compressed and ordinary objects with real stream-wrapper regression tests
2026-12-03 | v41 | present Slack retention reports as data-owner notices with storage guidance, a prominent PDF link, and clearly separated date groups
2026-12-03 | v42 | label the first possible cleanup dates and explain which files remain restorable from Glacier
2026-12-04 | v43 | use a two-calendar-month window for monthly notices, set the pilot S3 age to 2531 days, and link the complete list when the PDF is abbreviated
2026-12-04 | v44 | bind notice candidates to exact object membership and add the read-only cleanup preview worker
2026-12-04 | v45 | keep preview modes in Workflows parameters and validate completed monthly report artifacts directly from S3
2026-12-08 | v46 | compare raw inventory coverage, recheck discrepancies and upload outcomes, and emit durable archive verification evidence
2026-12-12 | v47 | fail closed on incomplete inventories, unresolved source key identity, and transfer failures. Verify source generation and length before conditionally committing new scientific copies.
2026-12-15 | v48 | preserve nonzero objects named like listing prefixes, keep their backup checks separate from cleanup, and expose bounded source rejection diagnostics.
2026-12-15 | v50 | isolate recovery namespaces and add the bounded immutable generation pilot and source-independent restore worker.
2026-12-16 | v51 | verify exact source generations, preserve replacement bytes in immutable archive copies, reconcile recovery receipts, and fail closed on incomplete evidence.
2026-12-18 | v52 | bound and parallelize generation preflight using existing worker controls, report preflight progress, and preserve the complete-plan guard before transfers.
2026-12-18 | v53 | flag unsafe raw source spellings even when normalized archive metadata and enrolled source identities match; preserve explicit ambiguity and fail-closed publication.
2026-12-22 | v54 | isolate individual generation capture failures and seal verified copies together while preserving historical recovery and current-source audit failures.
