# Design for optional 3D heatmaps

**Status** — Requirements reviewed with the owner. Ready for implementation.
**Scope** — [Enhancement #60](https://github.com/doppleganger53/SloppyLogExplorer/issues/60), based on `main` at `a6eba62`.

A pilot should be able to see whether reception or another selected telemetry metric changes with height over a particular part of the flying site. Both **Combined heatmap** and **Reception history** open in 2D. Switching dimensions uses the current result. In History the pilot can rotate the scene, scrub, play, and return to 2D at the current timeline position.

## Display requirements

| Decision | Consequence |
| --- | --- |
| One colored cube per occupied volume (confirmed) | Use the selected grid resolution on all three axes. Two readings 1 m apart inside the same 5 × 5 × 5 m volume contribute to one cube. Two passes over the same patch in different height bands appear in separate cubes. |
| User selects the height sensor (confirmed) | In 3D offer **GPS altitude** (metres or feet) and **Altitude (m)** separately, with coverage for the active selection. Use the selected source throughout. A missing source contributes to the coverage shortfall. |
| Treat selected altitude as height above the surface | Zero is the map surface for every flight. Convert feet to metres, clamp finite negative values to zero and include their metric in the lowest cube. A recording whose minimum is 30 m contributes at 30 m. The axis reads **Height above surface (m, assumed)**. The source selector identifies the sensor. |
| True proportions over the current basemap | Draw cubes with equal edge lengths and the zero band resting on the surface. Keep the selected street map or aerial image, imagery opacity, attribution, and the History offline grid. |

The shared height reference is a display assumption. The application has no terrain elevation or sensor datum from these headers. Flight Map uses the lowest rendered path point as its baseline, a 5× vertical exaggeration and a 12 m display floor. The agreed cube geometry uses the selected reading directly at true scale. [Flight Map payload](../sloppy_log_explorer/plotting.py) · [Flight Map renderer](../sloppy_log_explorer/gps_map_renderer.py)

## Existing data and state

| Boundary | What the implementation already owns |
| --- | --- |
| [Combined aggregation](../sloppy_log_explorer/reception.py) | `build_reception_heatmap` validates GPS, groups duplicate channel columns, applies the selected reference transformation, takes a median within each recording and ground cell, then takes the median of those recording medians. The emitted cells carry polygons, values and counts. |
| [History ingestion](../sloppy_log_explorer/history_sources.py) and [binning](../sloppy_log_explorer/history_cells.py) | `build_site_history` reads recordings and `bin_history_recording` builds both 2 m and 5 m grids using the stable site grid origin. Each entry contains east index, north index, median and sample count. The live site center used for GPS rejection can differ from this origin. |
| [History model](../sloppy_log_explorer/assets/history-model.js) | The browser prepares the filtered periods, per-period medians, age-weighted historical coverage, comparable-channel trends and color limits. History auto range uses per-recording grid values from the comparable metric family at the selected resolution. |
| [History viewer](../sloppy_log_explorer/assets/history-viewer.html) and [Qt map widget](../sloppy_log_explorer/qt_plot.py) | The viewer owns fractional timeline position, playback, pin, and camera. `rebuild()` stops playback and rounds to a period when restoring position. `ReceptionMapWidget.set_heatmap()` replaces the document. A display toggle needs an in-page redraw. |
| [Parser](../sloppy_log_explorer/parser.py) and [Spektrum conversion](../sloppy_log_explorer/spektrum_history.py) | The parser can find altitude in a GPS field or a separate column. The current Spektrum reception CSV projection emits latitude, longitude and reception fields only. Some otherwise usable records will have no plottable height. |

## Data path

1. Keep the current 2D aggregation as the authority for ground coverage, chart trends and color limits. Calculate 3D observations while the corresponding source rows are available. Reconstructing them from the existing ground-cell payload is impossible.
2. Pair height with the **same retained source row** as horizontal position and metric. Combined uses the value after indexed-channel grouping and normalization. History uses the existing per-channel row median. Preserve current GPS rejection, reference handling, date assignment and source eligibility for each view.
3. Resolve both sources against actual columns. Map `GPS alt(m)` and `GPS alt(ft)` to GPS altitude, multiplying feet by 0.3048. Read `Altitude(m)` as its own source. The parser normally chooses just one altitude column. Count a recording as covered when at least one retained position/metric row has a finite reading from that source. Show covered/eligible recordings and readings for each source in the active selection. Use the current period or cumulative scope in History. A period with no height stays on the timeline and reports its coverage.
4. Group the retained readings by the existing horizontal grid indices and `floor(max(0, height_m) / cell_size_m)`. The 5 m grid places −3 m, 0 m and 4.99 m in [0, 5), and exactly 5 m in [5, 10). Missing and nonfinite readings are ineligible for 3D. Compute one median per recording per occupied cube, then the median across contributing recordings. In historical carry mode reuse the chronological half-life update for each cube independently. Derive the original ground-cell medians directly from the readings so the 2D result includes samples with missing height.
5. Keep the default 2D generation path independent of 3D aggregation. On first use of a height source, submit a cancellable worker for the active result and retain its sparse per-recording cube aggregates for reuse. One possible row layout within each recording, source, resolution and channel is `[eastIndex, northIndex, heightIndex, median, sampleCount]`. The recording already identifies the model and date. For History, prepare period changes on demand for the active selection and keep the existing bounded endpoint cache pattern. Avoid a dense volume or a full copy per timeline step.
6. Key a completed result by the source recording fingerprints and the inputs that change its aggregation, including grid origin and size, height source/reference, and metric transformation. Deliver it to the current page only if its generation and selected inputs still match. Color, camera, opacity and timeline changes reuse existing aggregates. Keep cube data local and temporary under the same lifetime as the generated view. Existing loose and archived logs remain read-only.

### Desktop-to-view boundary

The main window owns the generated Combined selection, while History's aircraft, link, channel and grid controls live inside the page. Put the dimension and source controls at the same HeatMap location for both views. Follow the existing Qt WebChannel pattern in the map widget to send the active History selection to the worker and return cube aggregates to the loaded page. The worker resolves recording identities against the current site's snapshot. Reuse the existing History model for period membership, half-life weighting and frame lookup by extending the cell key to include the height index for the 3D map. Preserve the horizontal key for the chart.

While preparing data, keep the current map and timeline interactive and show a loading state on the 3D control. On completion render the **then-current** position, including any scrub or playback progress made during the load. Changing back to 2D cancels or supersedes the pending switch. Repeated toggles on a ready result should cause zero recording reads or page reloads.

## Interaction and rendering

- Add a **Display** control with **2D** and **3D** in each view. It operates on the displayed dataset. Keep the selectors, grid size, legend and existing color scale active, including manual limits, opacity and reversed loss-metric ramp where applicable.
- Label the horizontal axes **East (m)** and **North (m)** relative to the applicable grid origin. Label the vertical axis with the selected height source, reference and units. Cube inspection shows its height interval, metric value and unit, sample and recording counts, and History observation date where applicable.
- Implement a shared cube layer with the bundled MapLibre custom WebGL layer pattern used in Flight Map. Generate cube corners in local metres and project them into the map coordinate system. Reuse cube geometry across instances and pick the visible cube under the pointer. Draw labeled axes against the same projection. Use the existing tile configuration for online layers and a tile-free ground grid for offline History.
- History's 2D canvas currently drives a non-interactive basemap. While 3D is active, suspend its 2D camera synchronization, hide the 2D overlay and give the 3D view camera gestures. Restore the 2D viewport and input handlers on return. Blend occupied cubes at the two date endpoints by opacity so a transition between dates cannot imply a flight trajectory.
- Expose an in-page display-mode setter in the [Combined renderer](../sloppy_log_explorer/reception_map_renderer.py) and History viewer. Keep each 2D camera available while rotating in 3D. Switching back restores that camera. Fit site in 3D uses the existing horizontal field footprint.
- Drive both History renderers from one period list, one fractional position and one playback clock. Draw the same pair of endpoints with the current blend. Preserve the playing/paused state. The existing trend chart and its ground-cell pin keep their current meaning. Selecting a 3D mark can supply its horizontal cell to the existing pin action.
- Use the current render generation to discard stale callbacks after a site or result change. When no eligible heights exist, show an empty 3D scene with a reason and an immediate path back to 2D. If the renderer cannot initialize, leave the working 2D map accessible.

## Validation for implementation

| Check | Evidence of acceptance |
| --- | --- |
| Two passes, one patch | In the 5 m grid, recording A supplies 100 readings of 80 at 10 m. Recording B supplies one reading of 40 at 11 m and one of 20 at 60 m in the same horizontal cell. Combined and same-period History must show exactly two cubes. The lower cube is 60 from 101 readings and two recordings. The upper cube is 20 from one reading and one recording. Verify boundaries, negative heights and a 2 m grid independently. |
| Height validity | Switch between both sensors in one log. Verify feet-to-metres conversion in a GPS-only log, a missing source, and coverage for the active filters. A −3 m reading contributes its metric to the ground cube, a missing reading contributes no 3D sample, and a log starting at 30 m retains that height. Assert 2D values, counts and dates against the current fixtures. |
| Combined round trip | Generate a filtered map with indexed channels, reference normalization, manual limits and a nondefault opacity. Switch to 3D, rotate, and return. Compare the 2D cells, scale, controls and viewport. Repeat at both resolutions and with auto range. |
| History round trip | Scrub between periods, pin a ground cell, switch dimensions, advance in 3D and return. Assert the exact paused blend. Repeat during playback and check continuous forward progress. Cover daily/monthly periods and a period with no plottable height. In historical mode, readings of 80 then 20 in the same cube one half-life apart yield 40; a neighboring cube with no revisit keeps its own last-seen date. |
| Desktop and capacity | Exercise both pages in Qt WebEngine using the existing [runtime probe](../tools/validate_reception_map_runtime.py) and [History UI tests](../tests/test_reception_history_ui.py). Check rotation, labels, hit testing, basemap behavior and offline operation. Measure generation time, payload size, peak memory and playback frame time on a representative multi-date 2 m dataset before choosing a data reduction strategy. |

Implementation should start with the two-pass fixture and the accepted height rule, then connect Combined, reuse the same observation semantics in History, and finish with both desktop round trips. The checks above are acceptance work for implementation.
