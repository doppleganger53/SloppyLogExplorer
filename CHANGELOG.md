# Changelog

All notable changes to Sloppy Log Explorer are documented in this file.

## [Unreleased]

## [0.3.0] - 2026-11-27

### Added

- Add daily and monthly reception history with a scrubbable map and pinned cell trends (#51). Both HeatMap views share the selected basemap, support automatic or manual gradient limits, and offer 5 m and 2 m grids (#53–55).
- Archive reviewed non-flight recordings in bulk and open a flight's source telemetry from its maintained log row (#45, #46).
- Share a bounded local imagery tile cache between Flight Map and HeatMap (#48).
- Add a Flight Logs workspace for selecting aircraft, reviewing detected flights, maintaining chronological Markdown logs, editing pilot notes, and exporting CSV tables (#42).
- Add default and per-aircraft telemetry choices with source-derived VFR minima, temperature maxima, exact sensor maxima, and exclusions.
- Add Google Sheets workbook creation and repeatable sync with aircraft tabs, an all-aircraft view, and pilot-note conflict checks (#42).
- Add draggable flight-log column ordering that persists to Markdown, CSV and Sheets without rebuilding existing flights.
- Capture servo-current maxima by default from matching named current/temperature telemetry pairs, retaining custom names and units with per-aircraft opt-out and sensor exclusions.
- Add personal Google account browser sign-in, a guided one-time OAuth setup, securely remembered authorization in Windows Credential Manager, and disconnect controls.

### Changed

- Reduce large-file parsing and chart redraw time while retaining original sample indices, spikes, and telemetry gaps (#49).
- Simplify flight review with a Needs review filter, selected-flight Accept/Reject actions, next-flight navigation, a generated-table preview, and immediate candidate decisions.
- Make rebuild approval a deliberate final action and show Sheets sync review inline before publishing.

### Fixed

- Filter out GPS fixes with implausible speeds or locations more than 10 km from the flying site in both HeatMap views. Reception history opens on the usual flying area, and Fit site restores that view (#56).
- Keep mostly horizontal telemetry zooms on the time axis, including when the pointer crosses a chart edge (#47).
- Recover from temporary imagery tile failures while the map camera stays in place (#48).

## [0.2.1] - 2026-10-06

### Added

- Add an aircraft-and-telemetry app icon for Windows Explorer, app windows, and the taskbar, embedded in the portable executable and included in source packages.
- Add a Flight Map ground-distance tool with multiple points, draggable endpoints, click-to-remove, undo, clear, and metric/imperial totals (#39).

### Fixed

- Remove solid ground-to-altitude walls from the Flight Map, preserving the elevated, telemetry-colored flight path. Validate the ribbon geometry and allow live map checks over a complete flight.
- Refresh NAIP imagery as the map zooms, retain available parent tiles after individual tile errors, and reuse the finest native detail above the imagery source's maximum zoom (#40).

## [0.2.0] - 2026-09-27

### Added

- GitHub issue and release workflow support for agent-assisted development.
- Added a shared `Imagery (NAIP → NASA GIBS)` basemap with OpenStreetMap fallback, live imagery opacity, and provider attribution to Flight Map and HeatMap.
- Added repeatable release UX evaluation with isolated synthetic flights, both themes, and desktop-size screenshots.

### Changed

- Renamed the Reception Map tab to HeatMap and hide optional reference inputs until normalization is enabled.
- Improved large-log GPS sampling and timeline processing, and aligned comparison cursor values by time.
- Required Python 3.10+, Plotly 7.1+, and Qt/Qt WebEngine 6.11.2+ for graph layout and security fixes.

### Fixed

- Reapply the latest HeatMap opacity and color-range controls after the current WebEngine document finishes loading.
- Prevent crafted telemetry text from injecting scripts or renderer template content into maps.
- Upgrade the bundled MapLibre runtime to 6.4.1 to address CVE-2026-85061, and migrate the local map views to its module-based distribution.
- Explicitly disable Plotly's cloud-sharing controls so telemetry stays local.
- Preserve all duplicate telemetry channels, detect comma/semicolon/tab files, and handle missing, nonfinite, extreme, and midnight-crossing timestamps.
- Protect existing logs during interrupted SD sync and reject overlapping directories, stale candidates, and paths outside the selected library.
- Preserve existing voice files when speech generation fails; report failures instead of substituting alarm tones, and validate Windows filenames.
- Protect unsaved flight notes, retain alias drafts and manual map ranges, and report disk/CSV errors in the UI.
- Improve compact-window layout, multi-axis graph readability, and map camera persistence.
- Retain telemetry axis grouping across log changes within a session, without persisting it across application launches (#36).
- Correct Windows build argument forwarding, build output documentation, displayed version, and atomic release-archive creation.
- Isolate the Windows build DLL search path so unrelated tools cannot contribute incompatible libraries to the portable executable.

## [0.1.0] - 2026-06-19

### Added

- Initial desktop telemetry explorer baseline with log parsing, native telemetry
  graphs, model-organized library browsing, battery tracking, SD-card sync,
  switch aliases, and voice-pack tooling.
- Added cursor-based telemetry inspection and comparison-flight parameter
  deltas.
- Added MapLibre/OpenStreetMap GPS flight maps with telemetry coloring and
  synchronized timeline playback.
- Added persistent flight notes with local video links.
- Added flying-site detection and 5 m multi-flight reception heatmaps with
  indexed-channel grouping and optional telemetry normalization.
