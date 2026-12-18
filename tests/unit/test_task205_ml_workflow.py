"""
TASK-205 — Unit tests for GitHub Actions ML training workflow configuration.

Verifies that .github/workflows/ml_training.yml exists,
contains required schedule (weekly Saturday 00:00 UTC) + workflow_dispatch triggers,
properly wires SUPABASE_URL and SUPABASE_KEY secrets, invokes train_offline,
and configures artifact uploads, retention, auto-commit, and step summaries.
"""
import os
import json
import re
import shutil
import subprocess

import pytest
import yaml

WORKFLOW_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    ".github",
    "workflows",
    "ml_training.yml",
)


def test_ml_workflow_file_exists():
    """Verify that .github/workflows/ml_training.yml exists."""
    assert os.path.exists(WORKFLOW_PATH), f"Workflow file missing at {WORKFLOW_PATH}"


def test_ml_workflow_structure():
    """Verify workflow triggers, secrets scoping, python version, retention, and execution steps via file inspection."""
    assert os.path.exists(WORKFLOW_PATH)
    with open(WORKFLOW_PATH, "r") as f:
        content = f.read()

    assert "name: Offline ML Model Training" in content

    # Triggers: workflow_dispatch and schedule cron for Saturday 00:00 UTC
    assert "workflow_dispatch:" in content
    assert 'cron: "0 0 * * 6"' in content or "cron: '0 0 * * 6'" in content

    # Job & Runner & Permissions
    assert "runs-on: ubuntu-latest" in content
    assert "contents: write" in content

    # Env secrets scoped to training step
    assert "SUPABASE_URL: ${{ secrets.SUPABASE_URL }}" in content
    assert "SUPABASE_KEY: ${{ secrets.SUPABASE_KEY }}" in content

    # Steps & Configuration
    assert "actions/checkout@v4" in content
    assert "actions/setup-python@v5" in content
    assert 'python-version: "3.10"' in content
    assert "python -m ml_signal.train_offline" in content
    assert "--enforce-gate" not in content
    assert 'PROMOTED=$(jq -r \'.promoted // false\' "$METRICS_PATH")' in content
    assert "promoted=$PROMOTED" in content

    # Auto-commit & push
    assert "git commit -m" in content
    assert "git push origin main" in content

    # Artifacts & Step summary
    assert "actions/upload-artifact@v4" in content
    assert "ml_signal/models/" in content
    assert "reports/ml/" in content
    assert "retention-days: 30" in content
    assert "$GITHUB_STEP_SUMMARY" in content

    # Weekly report carries performance and the generated SHAP chart to Discord.
    assert "Post weekly ML report to Discord" in content
    assert "secrets.DISCORD_WEBHOOK_URL" in content
    assert "sharpe_annualized" in content
    assert "shap_summary.png" in content
    assert 'rm -f "$METRICS_PATH"' in content
    assert "continue-on-error: true" in content
    assert "active-trading-day" in content


def test_promoted_model_commits_runtime_calibration_evidence():
    with open(WORKFLOW_PATH, "r") as f:
        content = f.read()

    # The deploy job checks out main afresh, so artifact upload alone cannot
    # supply these files to the runtime confidence gate.
    assert 'git add "ml_signal/models/${VERSION}.joblib" "$METRICS_PATH"' in content
    assert 'git add "ml_signal/models/${VERSION}.joblib.calibrator.joblib"' in content
    assert 'git add reports/ml/calibration_validation_record.json' in content
    assert 'reports/ml/confidence_calibration_stratified_report.json' in content
    assert 'test -f reports/ml/calibration_validation_record.json' in content
    assert 'rm -f reports/ml/calibration_validation_record.json' not in content
    assert 'test "$(jq -r \'.model_version\' reports/ml/calibration_validation_record.json)" = "$VERSION"' in content
    assert 'test "$(jq -r \'.active_production_version\' "$METRICS_PATH")" = "$VERSION"' in content
    assert 'test -f "ml_signal/models/${VERSION}.joblib.calibrator.joblib"' in content


@pytest.mark.parametrize("promoted,record_version,sidecar,should_publish", [
    (False, "v12", True, False),
    (True, "v11", True, False),
    (True, "v12", False, False),
    (True, "v12", True, True),
])
def test_weekly_publication_checks_matching_model_and_calibration(
    tmp_path, promoted, record_version, sidecar, should_publish,
):
    if shutil.which("jq") is None or shutil.which("bash") is None:
        pytest.skip("jq and bash are required")
    with open(WORKFLOW_PATH) as f:
        workflow = yaml.safe_load(f)
    step = next(s for s in workflow["jobs"]["train"]["steps"]
                if s.get("name") == "Commit and push updated model artifact to main")
    models = tmp_path / "ml_signal/models"
    reports = tmp_path / "reports/ml"
    models.mkdir(parents=True)
    reports.mkdir(parents=True)
    (models / "v12.joblib").touch()
    (models / "v12_unpromoted.joblib").touch()
    if sidecar:
        (models / "v12.joblib.calibrator.joblib").touch()
    (reports / "metrics.json").write_text(json.dumps({
        "promoted": promoted, "model_version": "v12",
        "active_production_version": "v12" if promoted else "v11",
    }))
    (reports / "calibration_validation_record.json").write_text(json.dumps({
        "model_version": record_version, "probability_calibrated": True,
    }))
    (reports / "confidence_calibration_stratified_report.json").write_text("{}")

    # Record publication commands without performing a real Git push.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$GIT_CALL_LOG"\n')
    fake_git.chmod(0o755)
    git_log = tmp_path / "git.log"
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
             "GIT_CALL_LOG": str(git_log), "METRICS_PATH": "reports/ml/metrics.json"},
    )
    if should_publish:
        assert result.returncode == 0
        commands = git_log.read_text()
        assert "add ml_signal/models/v12.joblib reports/ml/metrics.json" in commands
        assert "add ml_signal/models/v12.joblib.calibrator.joblib" in commands
        assert "v12_unpromoted" not in commands
    else:
        assert (result.returncode == 0) is (not promoted)
        assert not git_log.exists()


def test_ml_workflow_uses_primary_supabase_only_and_reports_promotion_status():
    """Verify CI trains on primary Supabase data only (no backups) and Discord reports promotion status."""
    with open(WORKFLOW_PATH, "r") as f:
        content = f.read()

    assert "Restore archived pre-reset ML backups" not in content
    assert "ml-backups-2026-11-12" not in content
    assert "--include-backups" not in content
    assert "python -m ml_signal.train_offline --promote" in content

    assert "active_production_version" in content
    assert "gate_reasons" in content
    assert "**PROMOTED**" in content
    assert "**NOT PROMOTED**" in content
    assert "training_data.trade_samples" in content
    assert "prediction_distribution.high_count" in content
    assert "brier_score" in content
    assert "(.auc_roc | isnan)" in content


def test_walk_forward_default_min_train_samples_evaluates_post_reset_window():
    """Verify default WalkForwardPurgedCV evaluates >= 4 folds on a 97-trade post-reset dataset."""
    import pandas as pd
    from ml_signal.validation import WalkForwardPurgedCV

    cv = WalkForwardPurgedCV()
    assert cv.min_train_samples == 30

    timestamps = pd.date_range("2026-11-12 09:30:00+05:30", periods=97, freq="60min")
    df = pd.DataFrame({
        "timestamp": timestamps,
        "resolution_timestamp": timestamps + pd.Timedelta(minutes=15),
    })
    splits = list(cv.split(df))
    assert len(splits) >= 4


def test_ml_workflow_discord_auc_jq_handles_nan_null_and_float():
    """Verify the Discord AUC jq filter formats NaN, null, and numeric values properly."""
    if shutil.which("jq") is None:
        pytest.skip("jq binary not installed")

    with open(WORKFLOW_PATH, "r") as f:
        workflow = yaml.safe_load(f)

    discord_step = next(
        s for s in workflow["jobs"]["train"]["steps"]
        if s.get("name") == "Post weekly ML report to Discord"
    )
    match = re.search(r'AUC="\$\(jq -r \'([^\']+)\' "\$METRICS_PATH"\)"', discord_step["run"])
    assert match is not None, "AUC jq filter not found in Discord report step"
    jq_filter = match.group(1)

    for raw_json, expected in [
        ('{"auc_roc": NaN}', "n/a"),
        ('{"auc_roc": null}', "n/a"),
        ('{"auc_roc": 0.66}', "0.66"),
    ]:
        res = subprocess.run(
            ["jq", "-r", jq_filter],
            input=raw_json,
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == expected


def test_ml_workflow_discord_brier_jq_handles_missing_and_float():
    if shutil.which("jq") is None:
        pytest.skip("jq binary not installed")
    with open(WORKFLOW_PATH, "r") as f:
        workflow = yaml.safe_load(f)
    step = next(s for s in workflow["jobs"]["train"]["steps"]
                if s.get("name") == "Post weekly ML report to Discord")
    pattern = r'BRIER="\$\(jq -r \'([^\']+)\' "\$METRICS_PATH"\)"'
    jq_filter = re.search(pattern, step["run"]).group(1)
    for raw_json, expected in [
        ("{}", "n/a"),
        ('{"brier_score": NaN}', "n/a"),
        ('{"brier_score": null}', "n/a"),
        ('{"brier_score": 0.23}', "0.23"),
    ]:
        result = subprocess.run(["jq", "-r", jq_filter], input=raw_json,
                                capture_output=True, text=True, check=True)
        assert result.stdout.strip() == expected

