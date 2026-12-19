# ML Signal Prediction Module

Standalone XGBoost-based prediction module for ARES. Predicts the probability
that a trade setup will hit Target 1 (T1) before Stop Loss (SL), using
live market data from Dhan API. Zero coupling to ARES — runs as an
independent process.

## Architecture

```
┌──────────────────────────────────────────────────────────┐
│  ARES Main Loop (Production In-Process)                  │
│                                                          │
│  SignalPredictor -> Enriches Discord Alerts (TASK-196)   │
│  MLCollector      -> Logs features to ml_collection      │
└──────────────────────────┬───────────────────────────────┘
                           │
                           ▼
               ┌──────────────────────┐
               │  ml_collection       │
               │  (Supabase table)    │
               └──────────────────────┘

Optional Standalone Processes:

┌─────────────────────┐     ┌─────────────────────┐
│  live.py            │     │  signal_consumer.py │
│  (continuous)       │     │  (event-triggered)  │
│                     │     │                     │
│  Polls Dhan directly│     │  Polls ares_signals │
│  Every 60s          │     │  Every 5s           │
│  Logs to            │     │  Logs predictions   │
│  ml_predictions     │     │  linked to signal   │
└─────────────────────┘     └─────────────────────┘
         │                           │
         └───────────┬───────────────┘
                     ▼
          ┌─────────────────────┐
          │  ml_predictions     │
          │  (Supabase table)   │
          └─────────────────────┘
```

> **Production Note**:
> Production ARES uses the **in-process `SignalPredictor`** (TASK-196) inside `main.py`, which enriches live Discord alerts with forward probabilities and persists nothing. Data collection is handled in-process by `MLCollector` writing to `ml_collection`. `live.py` and `signal_consumer.py` are optional standalone processes; the `ml_predictions` table is only written when running those optional scripts.

## Modules

| File | Purpose |
|------|---------|
| `config.py` | All configurable parameters |
| `features.py` | 50+ feature engineering functions (candle, IV, OI, Greeks, structure, meta) |
| `labeling.py` | Label generation (ARES outcomes + self-labeled candles) |
| `data.py` | Load training data from Supabase / Dhan API |
| `trainer.py` | Walk-forward training and Optuna tuning |
| `train_offline.py` | Offline dataset export & XGBoost model training |
| `backfill_labels.py` | Dry-run-first repair and catch-up script for `ml_collection` join keys, outcomes, historical BE-after-T1 P&L, orphan trade links, and legacy structure sentinels |
| `predictor.py` | In-process runtime inference wrapper (`SignalPredictor`) |
| `collector.py` | In-process feature logger (`MLCollector`) writing to `ml_collection` |
| `live.py` | Optional standalone continuous prediction loop |
| `signal_consumer.py` | Optional standalone event-triggered prediction on ARES signals |
| `schema.sql` | Supabase `ml_collection` and `ml_predictions` table definitions |

## Feature Categories

- **Candle**: body%, wick%, range%, VWAP distance, body-to-range ratio
- **Volume**: volume ratio vs rolling avg, volume slope
- **IV**: IV level, change(1/5), acceleration, percentile, CE-PE spread
- **OI**: PCR, OI bias, concentration, change%
- **Greeks**: gamma/theta ratio, total vega
- **Structure**: distance to nearest resistance/support, PDH/PDL
- **Meta**: DTE, expiry day flag, session phase

## Usage

### Continuous mode
```bash
DHAN_CLIENT_ID=... DHAN_ACCESS_TOKEN=... \
SUPABASE_URL=... SUPABASE_KEY=... \
python -m ml_signal.live
```

### Event-triggered mode
```bash
SUPABASE_URL=... SUPABASE_KEY=... \
python -m ml_signal.signal_consumer
```

### Training
```python
from ml_signal.trainer import train_pipeline

df = load_training_data(...)
model, metrics = train_pipeline(df, feature_cols, run_optuna=True)
```

### Offline training and SHAP reporting

Run the offline trainer (it reads source data without changing live systems) with:

```bash
python -m ml_signal.train_offline
```

The chronological held-out test split is explained with `shap.TreeExplainer`,
using the fitted model's `best_iteration`. On Python 3.10 SHAP/XGBoost
compatibility failures, or when the SHAP package is unavailable, the trainer
falls back to XGBoost's native exact TreeSHAP contributions and checks
additivity in raw-margin units. A failed explanation remains nonfatal.

The CLI reserves a purged chronological evaluation tail before fitting the
persisted market or trade-outcome model, then passes that same fitted model and
untouched tail to the SHAP reporter; it never retrains a second generic model
for the report. Final refits exclude prefix rows whose labels overlap the
evaluation start and apply the configured pre-test embargo (15 minutes for
Stage 1, 30 minutes for Stage 2). In hybrid runs, Stage 1 is bounded by the
trade evaluation start, and its exact training subset must contain both
classes. Stage 2's reserved frame receives fresh cross-fitted probabilities;
evaluation probabilities come from the persisted Stage 1 model.
The stability audit covers the combined training and evaluation rows in time
order; training/testing metadata retains the original separate boundaries.

Each training attempt clears prior versioned SHAP artifacts before fitting.
Skipped or failed report generation also removes the versioned JSON and both
plots, including partially written outputs. Plot rendering failures remove the
affected PNG; cleanup I/O failures are logged without aborting training.

Training writes the model under `ml_signal/models/`, a canonical report at
`reports/ml/task183_offline_metrics.json`, a versioned report at
`reports/ml/v{n}_offline_metrics.json`, plus headless 150-DPI summary and
beeswarm charts at `reports/ml/v{n}_shap_summary.png` and
`reports/ml/v{n}_shap_beeswarm.png`. Reports include the model version,
training/testing windows, feature schema metadata, drift-audit results, and
stable SHAP status/backend/output-unit fields, as well as
an annualized active-trading-day Sharpe diagnostic computed from realized NIFTY
spot P&L at a zero risk-free rate. The diagnostic groups P&L by the trade's IST
exit date, includes only days with a closed trade, reports its date window and
trade count, and is not a
capital-return or after-cost Sharpe. The weekly Discord report uses only files
created by the current successful training run; notification delivery is
best-effort and does not block artifact publication or deployment.
The weekly report includes the number of labeled trades, AUC, Brier score and
raw walk-forward HIGH/MEDIUM/LOW counts. Raw counts describe candidate scores
before the runtime confidence gate. The weekly workflow restores the private
pre-reset archive and combines it with post-reset Supabase data using
`--include-backups`. A requested archive must contain both non-empty CSVs.
Combined candidates must pass the existing promotion gates on both the whole
history and a separate post-reset walk-forward test with earlier resolved
trades included in each training fold. The `recent_validation` report records
the latter results.

Detector confidence uses independently evaluated pre-gate tiers from resolved
post-reset trades in `reports/ml/detector_confidence_validation.json`. The
existing sample-size and significance requirements still apply. A rejected or
research-only ML candidate writes versioned calibration evidence and leaves
the active ML model's records intact. The weekly workflow can commit updated
detector evidence even when ML promotion fails. Candidate model artifacts and
their matching calibration records are only committed when the model passes.
The workflow deploys after a successful change to runtime evidence, and its
Discord notification distinguishes validation and publication from the pending
deployment.
SHAP values are mean absolute contributions in raw-margin/log-odds units, with
the top 15 features retained.

This is offline analysis only: it does not change training predictions or live
inference. SHAP describes association and model behavior, not causation, and
does not automatically improve a model metric.

### Label and P&L repair
```bash
SUPABASE_URL=... SUPABASE_KEY=... \
python -m ml_signal.backfill_labels
```

The backfill command is report-only by default. Re-run with `--apply` after
reviewing the dry-run output to write repairs, including historical
`STOPPED_OUT_AT_BE` rows whose stored P&L must be recalculated from exact
`active_trades` or `ares_signals` target sources.

## Requirements

- Python 3.10+
- Dhan API credentials
- Supabase access
- See `requirements.txt`
