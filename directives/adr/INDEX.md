# ADR Index - ARES Trading System

| ID | Date | Title | Status |
|---|---|---|---|
| TASK-001 | 2026-05-04 | Dynamic PDL Oracle | Approved |
| TASK-002 | 2026-05-04 | Asset Agnostic | Approved |
| TASK-004 | 2026-05-05 | Supabase RLS Policy | Approved |
| TASK-005 | 2026-05-06 | Dhan PDH/PDL Fetching | Approved |
| TASK-006 | 2026-05-06 | Target Sorting Logic | Approved |
| TASK-007 | 2026-05-06 | Trade Analytics Persistence | Approved |
| TASK-009 | 2026-06-25 | ML Data Collection Pipeline | Approved |
| TASK-177 | 2026-07-06 | Trend-Continuation Detector | Approved |
| MANM-93 | 2026-08-31 | Dhan Redis API Removal & Local/Supabase State Architecture | Proposed |
| MANM-151 | 2026-09-11 | Trade ML Linkage via 4-Digit Display Signal ID Reconciliation | Superseded by MANM-150 |
| MANM-150 | 2026-09-12 | Canonical Signal-to-Trade UUID Joins and Safe Historical Backfill Plan | Proposed |
| MANM-157 | 2026-09-12 | Improve Confidence Calibration and Reliability Across Signal Tiers | Proposed |
| TASK-073 | 2026-09-05 | OI-wall directional bias, delayed entry qualification, and telemetry | Approved via PR #102; implementation under PR #103 review |
| TASK-073-R1 | 2026-09-05 | Replay evidence audit and repair contract (`TASK-073_replay-evidence-remediation.md`) | Superseded by human replay-waiver direction; no runtime changes |
| TASK-108 | 2026-09-09 | Remove automatic BE time-stop from trade exits | Approved |
| MANM-156 | 2026-09-12 | Enable SHAP Package Support, Interpretability Reporting, and Native Fallback | Proposed |
| MANM-152 | 2026-09-12 | Trade Exit Timestamp Validation, Anomaly Flagging, and Lifecycle Invariants | Proposed |
| TASK-153 | 2026-09-12 | Machine Learning Prediction Persistence in ml_predictions | Implemented |
| MANM-154 | 2026-09-12 | Feature Versioning, Missing Data Remediation, and Storage Contracts | Proposed |
| TASK-155 | 2026-09-12 | Decoupled ML Pipelines, Purged Walk-Forward CV & Promotion Gating | Proposed |
| MANM-158 | 2026-09-30 | OI Wall Retest Diagnosis and Validation | Implemented; out-of-sample validation pending |
| MANM-219 | 2026-10-03 | Fly.io Primary Region Migration to sin (Singapore) | Implemented via PR #124 |
| TASK-211 | 2026-10-08 | Jev in the first OI-wall ready-watch Discord embed | Implemented; local QA passed; PR review pending |
| MANM-176 | 2026-10-15 | Improve Options Entry, Exit, and SL Calculations using Greeks and Limit Orders | Proposed |
| TASK-258 | 2026-10-15 | TypeSafe SDK 0.7.5 Upgrade & Jev Model Compatibility Assessment | Proposed |
| TASK-20261030 | 2026-10-30 | Independent One-Lot Option-Premium Reference Accounting | Approved for implementation |
| TASK-20261118 | 2026-11-18 | Zero-Lag Execution Path for All Milestones and Exits | Approved |
| TASK-20261118b | 2026-11-18 | Dual-Domain Option Premium Target Triggers, Profit-Booking Mechanics, and Alert Transparency | Proposed |
| TASK-20261122 | 2026-11-22 | ML v11 Promotion & Jev Context Decoupling | Implemented |
| TASK-20261123 | 2026-11-23 | Decouple Option Trade Closure from Broker Execution | Implemented; PR #181 under review |
| TASK-20261124 | 2026-11-24 | Dual-Channel Signal Broadcasting (Discord & Telegram) with Resilient Transport | Proposed |

| TASK-20261127 | 2026-11-27 | Multiplexed Option WebSocket Streaming in ARES TickFeed | Implemented; PR #188 under review |
| TASK-20261209 | 2026-12-09 | Decoupled Shadow Market Regime Monitor (5m ADX + Efficiency Hysteresis) | Proposed — Pending Human Approval |
