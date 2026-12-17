# PPE Dashboard — System Health and Monitoring Locations

Incremental patch for the **PPE Configuration Patch** previously installed in the project. It was built from `backend(1).zip`, `src.zip`, and the prior configuration patch. If you edited one of the included files after installing that patch, review/merge your local changes instead of blindly overwriting it. No credentials, databases or evidence images are included.

## Install locally first

1. Stop active camera sessions, uploads, the backend, and the frontend dev server.
2. Back up your current changes (or commit them to a local Git branch). If running a SQLite database, copy it while the backend is stopped. For PostgreSQL, use an isolated Neon branch/test database if possible before upgrading production.
3. Extract the ZIP into your project root (the directory containing `backend` and `my-app`). Merge directories and replace only the included files. Keep your `.env`, existing data and unlisted source files. No new dependencies are required.
4. From the project root, run `cd backend` and `python -m uvicorn main:app --host 127.0.0.1 --port 8000` in one PowerShell terminal. If your local `.env` points to Neon, startup applies the additive migration to that database; use SQLite or a test branch for isolated testing.
5. From the project root in a second terminal, run `cd my-app`, `npm.cmd run build`, then `npm.cmd run dev`. Open the address Vite displays.

## System Health

The Overview page includes a System Health panel with a refresh button, last checked time, and four checks:
- Backend: the authenticated `/api/system-health` request received a valid response. The original public `/api/health` stays unchanged for Render.
- Database: runs `SELECT 1`; shows SQLite or PostgreSQL. It is a connectivity check, not an application CRUD test.
- Evidence storage: lists up to one S3 object with the evidence prefix. No remote uploads, downloads or deletes are performed. An online result verifies listing/access only, not permission to upload or retrieve specific files. Local storage is marked limited when the temporary local read/write succeeds; missing cloud configuration on Render is marked not configured.
- Ollama: calls `/api/tags` using the configured endpoint; it checks enabled model names. No inference request is made. If no endpoint is configured, it shows Not configured. If the endpoint cannot be reached, it shows Unavailable. If some configured models are missing, it shows Limited.

Checks run concurrently when the Overview mounts and on manual refresh; there is no polling loop. The frontend waits up to 30 seconds before asking the user to retry. Backend, DB, evidence and Ollama failures do not disclose secrets or raw exception messages. Detailed checks and locations endpoints are behind the existing demo authentication middleware when authentication is enabled.

## Monitoring Locations

1. Open Monitoring Locations in the sidebar. Choose Add location.
2. Enter a unique name (e.g. School Workshop), select a preset or customize PPE requirements, then save. You cannot save all requirements disabled. Names are matched case-insensitively. Names remain fixed; this initial version supports creation and policy edits, not renaming or deletion.
3. Add another location (e.g. Laboratory) with different PPE requirements.
4. Open AI analysis or Live Camera and select a registered location from the dropdown. For other locations, retain the free-text entry. A registered location takes precedence over the global PPE Configuration setting. Unregistered locations use the global fallback. The displayed profile is a preview of the most recently loaded configuration; the server resolves the authoritative setting at the start of analysis/session.
5. Edit an existing location's configuration and refresh. Future analyses use the updated profile. Existing incident records and active video/live sessions retain their saved snapshots. Uploaded video sessions lock both the location name and the policy when the first frame is analyzed. Live sessions lock both at session creation.
6. Location cards report all-time saved analysis count, incident count (including historical and archived records), and model-reported compliance among decisive predictions only. No data means a dash for compliance. These historical metrics match names case-insensitively and may include legacy records and multiple historical PPE policies; they are not current-policy-only or verified safety metrics. The original analytics page keeps its existing exact-name filtering behavior.

Database migration: creates `ppe_locations` and adds nullable `location_name` to `ppe_video_policies`. Existing incidents, analyses, saved PPE configurations, evidence, sessions, and review history are not rewritten. Previously saved video policies without a location are locked to their recorded location on their next analysis attempt, or to the first location if no analysis exists. Existing records without a configuration remain legacy. No sample locations are created automatically.

## Test checklist

- Overview loads; backend/database health is online locally, and storage shows local/limited if not using Neon. Ollama may be unavailable or not configured; it must not falsely show online.
- Click Refresh; confirm a new last-checked timestamp.
- Add School Workshop (helmet and enclosed shoes) and Laboratory (enclosed shoes only); save and refresh the page.
- Duplicate name in different case is rejected, as is a policy with all requirements disabled.
- Verify both locations appear in image/video analysis and live camera selectors. Unregistered location shows global fallback.
- Restart backend and check locations persist. Old incidents and reports still open with the original location and policy.
- When Ollama is available, perform image and live/video tests for two different locations. Change a location policy while a video/session is active and confirm it stays locked until a new session.
- Confirm mobile layout and both light/dark modes.
- Run backend tests: from `backend`, `python -m pytest -q tests`. Use local isolated test settings (do not use production credentials for tests).

Validation performed in an isolated code reconstruction: 8 new tests passed; previous PPE configuration tests passed; 91 passed and 1 failed overall (plus 2 subtests passed). Previous-patch baseline: 83 passed and the same 1 failed (plus 2 subtests passed). The failure is the existing `test_ambiguous_boots_review_switch` expectation (`boots_unverified` vs `unclear`). The existing consistency test's mock was adjusted for the new `(location, config)` return contract, preserving its original assertions. Python compilation and JSX parsing succeeded. SQLite and mock Ollama/S3 were exercised; no live Neon/PostgreSQL or Ollama requests were made, and no full frontend build/browser test was possible without the full frontend package manifest/dependencies.

## Deploy after local testing

From your project root, inspect `git status --short` and `git diff --stat`. Stage only the files in this patch that you intend to deploy (do not stage `.env`, backups, ZIPs, databases, evidence, or unrelated modifications):

```powershell
git add backend/main.py backend/storage.py backend/live_sessions.py backend/system_health.py backend/location_config.py backend/tests/test_health_locations.py backend/tests/test_consistency.py my-app/src/App.jsx my-app/src/AnalysisUpload.jsx my-app/src/LiveCamera.jsx my-app/src/PPEConfiguration.jsx my-app/src/SystemHealth.jsx my-app/src/MonitoringLocations.jsx my-app/src/SystemHealthLocations.css
git diff --cached --stat
git commit -m "Add system health checks and monitoring locations"
git push origin dashboard
```

If the prior PPE Configuration patch has not yet been pushed, include those previously tested changes as well in a separate or combined reviewed commit. Deploy the backend latest commit first, verify `/api/health`, then deploy the frontend latest commit. If auto-deploy is enabled both may deploy automatically; verify both reach the new commit. Existing environment variables and API rewrite stay unchanged. Check Overview and Monitoring Locations on the live site. The public Render backend will still be unable to reach the school Ollama private endpoint until an approved connection or alternative provider is available.
