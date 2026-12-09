# Changelog

All notable changes to Sloppy Log Explorer are documented in this file.

## [Unreleased]

## [0.4.0] - 2026-12-09

This may be the last Python release of Sloppy Log Explorer. Follow the Rust rewrite at [RustyLogExplorer](https://github.com/doppleganger53/RustyLogExplorer).

### Added

- Explore telemetry by height in the **Combined heatmap** and **Reception history** views. Switch from the default 2D display to an interactive 3D view. The selected 2 m or 5 m grid sets the cube size on all three axes, and cube inspection shows the height band, metric value, and sample and recording counts. The existing color limits, opacity, and applicable metric normalization and weighting carry over. (#60, #62, #63)
- Choose GPS altitude or the separate **Altitude (m)** sensor as the HeatMap height source and see how many recordings and readings have usable height data. The display assumes the selected readings are height above a flat site surface, converts GPS feet to metres, and places negative heights at the surface. (#60, #63)
- Rotate and inspect Reception History in 3D with street maps, imagery, or the tile-free **Offline grid**. The timeline keeps scrubbing and playing across 2D and 3D. Switching back restores the 2D viewport and keeps the pinned ground-cell trend. (#60, #63)
- Toggle **Exaggerate altitude (5×)** on the Flight Map. It defaults to 5× and switches to 1× in place, preserving the camera, playback position, and recorded altitude values. (#61, #63)

### Changed

- Flight Map, Combined HeatMap, and Reception History immediately draw reusable cached NAIP and NASA GIBS imagery and check for updates in the background. A shared 256 MiB cache persists across launches and evicts the least recently used tiles. Refreshes honor provider caching rules, prioritize tiles missing from the cache, and share work across map views. (#58, #59)
- Imagery refreshes replace only tiles with changed, usable imagery without resetting the camera. Unchanged responses leave existing pixels in place, and comparable acquisition dates help prefer newer images. Confirmed coverage loss reveals the fallback layer. Cached imagery remains available for previously visited areas and zoom levels when provider rules allow reuse. (#58, #59)
- Clarified repository workflows for research, local changes, issues, and releases. Issue preflight now verifies the intended branch and checks for unreviewed local edits. (a6eba62)

### Fixed

- Ready the Flight Map and Combined HeatMap even when NAIP requests are slow or time out. Preserve valid cached imagery through interrupted zooms, and keep it visible during temporary provider outages or rate limits where provider rules permit. (#58, #59)
- Preserve valid imagery fallback tiles and keep refresh schedules consistent when stale tiles expire or providers return a partial HTTP 304 response. (#59, #63)
- Honor feet and metres in inline GPS altitude headers when preparing 3D HeatMaps. (#63)
- Stabilize the Windows WebEngine tests for imagery timeouts and background refresh.

[Full comparison from v0.3.0 to v0.4.0](https://github.com/doppleganger53/SloppyLogExplorer/compare/v0.3.0...v0.4.0)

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
