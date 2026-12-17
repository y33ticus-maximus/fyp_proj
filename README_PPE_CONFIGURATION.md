# PPE Configuration update

Source: your uploaded backend(1).zip and src.zip (the latest files supplied in this chat). This patch only includes changed/new source files, not the full project. No `.env`, credentials, database files, evidence, archives, or dependencies are included. Do not replace or delete your project folders.

## What changes
- New PPE Configuration page, saved global configuration in the current database, presets Construction Site, School Demonstration (default), Laboratory (example), and custom settings.
- At least one PPE requirement must be enabled. In demonstration mode helmets and enclosed shoes are required; slippers, sandals, flip-flops and bare feet are violations when clearly visible. In the work-boot mode ordinary closed shoes are ambiguous, and image appearance cannot certify protective footwear.
- Prompt generated on the backend for enabled requirements. Disabled categories are excluded from the classification and persisted as `not_assessed`. The previous hardcoded prompts are retained for reference but are no longer used by the configured inference paths.
- Individual images use the configuration saved at request time. Uploaded videos lock the configuration when the first frame request is accepted. Live monitoring locks its configuration at session creation. Existing active pre-feature live sessions must be stopped and restarted; pre-feature video jobs cannot be resumed under new rules.
- Nullable snapshots on analyses, incidents and monitoring sessions. No historical result is updated or guessed. Older records display `Legacy - configuration not recorded`. The analytics page has a profile filter, and incident details, analysis results, session views, report previews and PDFs display saved requirements. Telegram alerts use the saved footwear terminology for newly configured incidents; the existing delivery behavior is unchanged.
- Overview aggregate compliance combines different rules; compare like profiles using analytics. Legacy data may contain the earlier demonstration vest placeholder and is not corrected by this patch.

## 1. Apply locally first
1. Commit or back up your current working files. Stop active monitoring and video analyses.
2. Extract the ZIP to a temporary folder. Copy its `backend` and `my-app` folders into the root of your existing repository, merging folders and replacing only the included same-name files. Do not delete folders or overwrite `.env`.
3. No new third-party Python or npm dependency is required. Use your existing environment.
4. Start your backend in a terminal from the repository root:

```powershell
cd backend
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

5. From a second terminal at the repository root:

```powershell
cd my-app
npm.cmd run build
npm.cmd run dev
```

Use the local URL printed by Vite (normally http://localhost:5173). The API configuration does not require Ollama. If your local .env points to production Neon, startup will migrate that database; for an isolated local test, use a test SQLite DB and ensure DATABASE_URL is not configured locally. Never expose local credentials.

## 2. Test before pushing
- Open PPE Configuration from the sidebar. School Demonstration should appear as the default unless a configuration is already saved.
- Enable/disable items, save, refresh, and verify persistence. Turning off all three must disable saving; the API also rejects that input.
- Switch to Construction Site, save, and return to School Demonstration. Restart the backend and verify the selected configuration remains saved.
- Open a pre-feature incident (if present): the old results must be unchanged and the profile must say Legacy - configuration not recorded.
- Open Monitoring Sessions and any saved report previews. Existing records should remain accessible. Verify the build and browser console.
- Once Ollama is reachable, test photos of a helmet + enclosed shoes, helmet + slippers, and missing helmet + enclosed shoes; assess disabled vest even if the model returns a vest violation. Verify that the stored vest result is Not assessed, not Worn. Check a new incident, change settings, then reopen it; the original snapshot must remain unchanged.
- Start a live session or video, save a different configuration, and check that the session continues using its initial rules. Stop/restart to apply the new rules. Use a test environment for these checks.

## 3. Deploy after local checks
Back up important existing database records before deployment. From the repository root:

```powershell
git status --short
git add backend/main.py backend/storage.py backend/ppe_config.py backend/live_sessions.py backend/live_frames.py backend/reporting.py backend/session_reporting.py backend/telegram_notifier.py backend/tests/test_ppe_configuration.py my-app/src/App.jsx my-app/src/AnalysisUpload.jsx my-app/src/LiveCamera.jsx my-app/src/MonitoringSessions.jsx my-app/src/ReportPreview.jsx my-app/src/SessionReportPreview.jsx my-app/src/PPEConfiguration.jsx my-app/src/PPEConfiguration.css
git diff --cached --stat
git commit -m "Add configurable PPE policies and historical snapshots"
git push origin dashboard
```

If the repo has other staged changes, review them first. Render should rebuild the backend and frontend. No new environment variables are required. Existing Neon connection, login and object storage are retained. On startup the backend creates two tables (`ppe_settings`, `ppe_video_policies`) and adds the nullable `ppe_config_json` column to three existing tables (incidents, analyses, monitoring_sessions). This is an additive migration in both SQLite and PostgreSQL. It does not delete rows. The previous schema file is unchanged. The database user must be permitted to create tables and alter these existing tables.

Check backend `/api/health` first, then sign in to the frontend and open `/api/ppe-config` or the new page. Test save and refresh in the hosted app. If the backend fails startup, inspect the Render logs; do not reset your database. If you roll back the source, the additional nullable columns/tables can remain, but do not create new legacy records under the old prompt unless you intend to revert the policy feature.

## 4. Tests performed on this patch
Original supplied backend (isolated local SQLite): 83 passed, 2 failed, 2 subtests passed. Updated backend: 90 passed, 2 failed, 2 subtests passed. Seven added tests passed: settings validation/persistence, disabled item exclusion, historical snapshots, video grouping lock, live session snapshot lock, mocked inference API, and additive migration of existing SQLite records. The two unchanged failures are `test_ambiguous_boots_review_switch` and `test_saved_evidence_is_sent_as_photo`; both also fail on the original uploaded source. All supplied JSX files passed TypeScript transpile syntax checks. The full Vite dependency build was not run because only src was supplied, not package.json/package-lock.json or node_modules. Live Neon PostgreSQL migration, actual Ollama predictions, hosted rewrite for PUT, real Telegram delivery and browser visual testing remain unverified. No production deployment or database mutation was performed here.
