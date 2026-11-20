# Directive: TASK-20261120b — ML Feature Sanitization Whitelist for Market Session Phase

## 1. Problem Statement
During forensic investigation of Signal #4806 (OI_WALL_REJECTION), a critical data corruption bug was identified in `storage.py::sanitize_feature_snapshot`. 
The PII/credential sanitizer used a broad substring filter checking `"session"` in `SENSITIVE_KEY_SUBSTRINGS` (intended for session tokens/IDs like `session_id`). 
Because the substring `"session"` was matched across all dictionary keys, the core quantitative market feature `meta_features__session_phase` (and `session_phase`) was matched and silently stripped (converted to `None`/omitted) from every persisted feature snapshot in `ml_predictions` across all models (`v1` through `v10` and `market_movement_v11`). 
While live inference in memory had the feature value populated, every database record saved to Supabase had `session_phase = NULL`, corrupting offline training, evaluation, and post-trade diagnostics.

## 2. Solution & Implementation
1. **Explicit Market Feature Whitelist**:
   - Introduced `ALLOWED_MARKET_FEATURE_KEYS` in `storage.py` containing `{"session_phase", "meta_features__session_phase"}`.
   - Updated `_is_prohibited_key` to check `ALLOWED_MARKET_FEATURE_KEYS` or `meta_features__` prefixes with `session_phase` before checking sensitive substrings, guaranteeing that legitimate market timing features are preserved.
2. **Preservation of Security Boundaries**:
   - Confirmed that real security credentials (`session_id`, `user_session_token`, `access_token`, `client_id`, etc.) remain 100% blocked and redacted.
3. **Automated Regression Test**:
   - Added `test_sanitize_preserves_session_phase_and_market_session_features` in `tests/unit/test_task153_prediction_persistence.py`.
   - Verified that `meta_features__session_phase` and `session_phase` are preserved with their exact integer values while `session_id` and `user_session_token` are completely removed.

## 3. Verification & Test Results
- Unit test suite: `tests/unit/test_task153_prediction_persistence.py` passes 31/31 tests.
- Storage test suite: `tests/unit/test_storage.py` passes 23/23 tests.
- ML test suites: `tests/unit/test_ml_feature_fidelity.py` and `tests/test_ml_labeling.py` pass 24/24 tests.
- Ruff linter check: All checks pass cleanly.
