# PPE Dashboard — AI Analysis Summary Update

This package adds the approved compact video-analysis summary to the existing
React dashboard. It updates **only three frontend files**:

- `src/AnalysisUpload.jsx` — derives per-video frame classifications, filters
  the frame history, and opens the first flagged frame on request.
- `src/VideoSampler.jsx` — reuses the existing panel for Ready → Processing →
  Completed states, showing a live ETA during processing and a result summary
  after all sampled frames have been attempted.
- `src/MediaAnalysis.css` — styling for summary cards, frame filters, responsive
  screens, and dark mode.

## Installation

1. Back up your current `my-app/src/AnalysisUpload.jsx`, `VideoSampler.jsx`,
   and `MediaAnalysis.css` files.
2. Copy the three files in this package's `src` folder into `my-app/src`,
   replacing only those three files.
3. Leave `App.jsx`, `App.css`, `videoSampling.js`, and your backend untouched.
4. Run your usual frontend command, typically `npm run dev`.
5. Test a short video using a long sampling interval, then check:
   - Ready: one panel displays the sample interval and an illustrative estimate.
   - Processing: completed-frame progress and a live, observed-speed ETA.
   - Completed: compliant, unverified, flagged, and newly created incident counts.
   - Review flagged frames: the history filters to flagged timestamps, scrolls
     into view, and selects the first flagged frame without another API call.
   - All/Flagged/Unverified history filters and individual timestamp links.

## Important counting rules

Each successfully analysed frame belongs to one display category: flagged if
the model reported a violation, compliant if it reported compliance without
validation warnings, or unverified otherwise (unclear boots, no workers,
conflicting output, etc.). Failed frame requests are shown separately and never
counted as compliant. **Incidents created** counts unique incident IDs with a
`created` action, excluding repeated detections grouped into an older incident.

These are **model-reported** classifications, not verified safety findings.
The video-processing API, incident grouping, notifications, and database logic
are not changed.

## Verification

JSX for all frontend entry/component files parsed successfully. The summary
classification was checked with compliant, unclear, no-workers, conflicting,
flagged, grouped, and failed example frames. A full Vite build and end-to-end
backend run still need to be checked in your local project because dependencies
and the live backend were not included in these uploads.
