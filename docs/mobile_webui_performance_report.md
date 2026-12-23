# Mobile WebUI performance report

## Summary

A reproducible mobile profile harness was added in
`scripts/profile_webui_mobile.py`. It serves the real bundled `chat.html`
against a deterministic mock backend, emulates an Android phone, throttles
CPU by 4x, and records Chrome DevTools Protocol CPU profiles, timeline traces,
frame pacing, long tasks, and renderer counters.

The profile found sustained main-thread work from several independent sources:

1. The ambient canvas redrew 11,880 line segments per frame at display refresh,
   even while idle, using trigonometry inside the inner loops.
2. The composer activity border was invisible while idle but kept a CSS
   animation of a registered custom property running every frame.
3. Ambient colour variables were transitioned on `body`, which invalidated the
   whole chat subtree while tool calls toggled `thinking` and `tool` states.
4. Tool rows used paint-heavy animations (`box-shadow`, `background-position`,
   height animations, blurred entrance transitions), and each tool event caused
   forced synchronous layout reads and writes.
5. Full-screen glass surfaces used `backdrop-filter` over an animated
   background, and scrolling recomputed them continuously.
6. Every tool event spawned a large filtered pulse ring without throttling, and
   many rings overlapped during active tool calls.

The optimized build reduces idle main-thread work by 84%, replay work by 39%,
active-stream work by about 30% (best run 40%), and scroll work by about 33%.
Frame rate during the compressed live stream improves from 4.7 to 23.1 fps, long
tasks drop from 126 to 48, and long-task time drops from 21.9 s to 2.9 s.

## Test workload

The deterministic dataset models a large real session, using the observed INTA
session as a scale reference (798 tool calls, 1,174 events):

- 40 turns, 80 chat messages, 640 tool calls, 1,575 history events, 628 KB of
  event JSON.
- Mixed tool names (`execute_command`, `web_search`, `read_file`, `browser`,
  `inspect_image`, `share_file`, `review_work`), realistic arguments, previews,
  failures, status notices, usage events, and markdown responses with headings,
  lists, tables, code blocks, links, and inline math.
- A live schedule of 113 events over 24 seconds: 36 tool calls across 8 turns,
  status updates, user and model messages, usage updates, and `busy`/`ready`.
- A scroll phase that moves the transcript 240 steps at 140 px per animation
  frame from bottom to top, with synthetic touch activity.

## Profiling setup

- Browser: bundled Chromium 156 via Playwright, 412x915 viewport, Android UA,
  mobile and touch emulation, device scale factor 2.625, 4x CPU throttle.
- Profilers: CDP `Profiler` with 1 ms sampling, CDP `Tracing` with timeline,
  frame, and renderer categories, CDP `Performance` counters, and browser
  `longtask` observations.
- Scenarios:
  - `replay`: load the full 1,575-event transcript, measure until all rows are
    inserted and replay has ended.
  - `idle`: after replay, measure 8 seconds of a visible settled chat.
  - `live`: after replay, stream 113 events over 24 seconds into the chat.
  - `scroll`: after replay, scroll the transcript through 240 animation-frame
    steps.
- Raw results and profiles are written to `logs/profile/` (ignored by git).

Run the optimized comparison:

```powershell
python scripts/profile_webui_mobile.py `
  --label optimized `
  --scenarios replay,idle,live,scroll `
  --variants current `
  --out logs/profile/optimized.json `
  --artifacts-dir logs/profile/artifacts
```

Run a baseline comparison against an older HTML build:

```powershell
git show HEAD:src/syna/assets/chat.html > baseline-chat.html
python scripts/profile_webui_mobile.py `
  --label baseline `
  --ui-html baseline-chat.html `
  --scenarios replay,idle,live,scroll `
  --variants current `
  --out logs/profile/baseline.json
```

## Results

All times are seconds under the 4x CPU throttle, single run. The live stream is
compressed to about 4.7 events per second, which stresses the UI harder than
typical LLM round-trip latency. Two runs of the final build varied by roughly
10% to 15%.

| Scenario | Metric | Baseline | Optimized | Change |
| --- | --- | ---: | ---: | ---: |
| Replay | Wall time | 5.83 | 3.65 | -37% |
| Replay | Main-thread task time | 5.35 | 3.24 | -39% |
| Replay | Script time | 1.92 | 0.82 | -57% |
| Replay | Layout time | 0.88 | 0.66 | -25% |
| Replay | Long tasks / long-task time | 14 / 1.35 | 8 / 0.80 | -43% / -41% |
| Idle | Main-thread task time (8.4 s window) | 8.42 | 1.38 | -84% |
| Idle | Script time | 3.70 | 0.33 | -91% |
| Idle | Style recalc time | 0.74 | 0.15 | -80% |
| Idle | Commit time | 0.71 | 0.11 | -85% |
| Live | Main-thread task time | 25.77 | 18.02 | -30% |
| Live | Script time | 2.48 | 1.71 | -31% |
| Live | Style recalc time | 10.91 | 3.96 | -64% |
| Live | Layout time | 3.12 | 1.39 | -55% |
| Live | Paint time | 5.79 | 1.39 | -76% |
| Live | Long tasks / long-task time | 126 / 21.95 | 48 / 2.95 | -62% / -87% |
| Live | Longest long task (ms) | 348 | 86 | -75% |
| Live | Observed frame rate | 4.67 | 23.11 | 4.9x |
| Scroll | Wall time | 13.56 | 9.09 | -33% |
| Scroll | Main-thread task time | 14.05 | 9.46 | -33% |
| Scroll | Script time | 2.32 | 0.24 | -90% |
| Scroll | Style recalc time | 2.38 | 0.95 | -60% |
| Scroll | Long tasks / long-task time | 170 / 10.60 | 19 / 0.98 | -89% / -91% |
| Scroll | Observed frame rate | 17.26 | 25.35 | 1.5x |

The remaining live cost is spread over forced style and layout work in the
event rendering path, plus the background canvas and the status/composer
activity indicators. The remaining scroll cost is layout and paint of rich
markdown content.

## Root causes and evidence

### Ambient canvas at display refresh

`webui/js/ambient.js` drew at the display refresh rate even when idle and when
the tab was visible but no interaction occurred. Each frame evaluated 180
points across 22 layers for three colours, about 11,880 `lineTo` calls plus
thousands of trigonometric evaluations. The idle baseline trace attributed
2.44 s of self time to `draw` alone and 3.81 s to animation frames in an 8.4 s
window; total main-thread task time was 8.42 s. Disabling the animation frame
loop reduced idle task time from 8.42 s to 0.63 s, proving the loop was the
dominant idle drain.

### Invisible composer spinner

The composer activity ring was a `::before` pseudo-element with `opacity: 0`
when idle yet with `animation: ang-spin` continuously running. The animation
rotated a conic gradient by animating the registered custom property `--ang`,
forcing style recalculation and paint each frame. In an isolated run with the
ambient loop paused, this invisible spinner still held main-thread task time at
about 7.46 s over 8.5 s (88% of wall time). In the live trace, the composer and
its pseudo-elements were among the top paint targets and style invalidations.

### Whole-subtree style invalidation from ambient variables

The baseline transitioned `--bgA`, `--bgB`, and `--c3` on `body` with a 2.4 s
transition and selectors keyed on `body[data-ambient]`. Every tool start and
finish toggled `data-ambient`, restarting inherited custom-property transitions
across the entire chat subtree. The live baseline spent 10.91 s in style
recalculation and 11.09 s in `UpdateLayoutTree` events. Moving colour state to
dedicated non-inherited layers and updating their opacity in the low-frequency
draw loop removed this whole-document invalidation path.

### Paint animations and layout thrash during tool events

The baseline used `box-shadow` animation for the tool completion flash,
`background-position` with `mix-blend-mode` for the sheen, height and padding
Web Animations for message entrance, and width and height animations for the
status row. On a large transcript these forced layout and paint every frame.
The live baseline spent 5.79 s painting, 3.12 s laying out, and 5.21 s inside
`scrollToBottom`, which performed frequent synchronous layout reads after DOM
writes. The compressed stream produced 126 long tasks and only 4.67 fps.

Diagnostic isolation on the optimized base showed that a single
`box-shadow`-animating tool row could raise main-thread task time from 2.9 s to
5.2 s in a 5.6 s window, and a single `background-position` sheen animation
could do the same. Converting those effects to opacity/transform pseudo-elements
and reducing their duty cycle cut paint time by 76% in the live run.

### Backdrop blur and animated background

The baseline applied `backdrop-filter: blur(18px) saturate(165%)` to bubbles,
tool rows, header, composer, and glass surfaces over a continuously animated
ambient background. Scrolling changed the backdrop under every visible glass
surface each frame. Removing backdrop filters during a diagnostic scroll run
reduced task time by roughly 27%, and removing ambient animation reduced it by
roughly 49% in the same diagnostic pass. On a phone GPU this blur work is a
major battery and heat source even when main-thread time looks moderate, so the
optimized build removes backdrop filters on coarse pointers while keeping the
translucent surface colour, frost texture, borders, and shadows.

### Pulse rings and repeated animations

Every visual event called `ambientKick`, creating a 46vmax filtered ring with
large shadows and a 1.9 s animation. Tool calls created two rings each and many
overlapped. Invalidation tracing showed pulse-ring animations as the largest
single style-invalidation source in a live run (1,242 invalidations in 5.6 s).
Rings are now throttled (220 ms on desktop, 900 ms on coarse pointers), and
coarse pointers pause the ambient draw loop during touch or wheel scrolling.

## Changes implemented

- `webui/js/ambient.js`
  - Precomputed wave and angle sine/cosine tables; removed trigonometry from
    inner drawing loops while preserving the same geometry and colours.
  - Replaced display-refresh scheduling with a timer plus animation-frame draw
    at 8 fps for idle and active states; reduced motion still renders one frame.
  - Interpolated background layer opacity in the draw loop instead of animating
    CSS custom properties.
  - Throttled pulse rings and paused ambient drawing during coarse-pointer
    touch or wheel interaction.
- `webui/css/ambient.css`, `webui/index.html`
  - Replaced inherited body colour-variable transitions with three static
    background layers crossfaded by opacity.
  - Scoped glow colour to the ambient root and composer root.
- `webui/css/composer.css`, `webui/index.html`
  - Replaced the animated `--ang` custom property with a real `.composer-ring`
    element whose pseudo-element rotates with a compositor-friendly `transform`.
  - The ring animation stays paused outside the busy state.
  - Coarse pointers disable backdrop filters on glass, bubbles, header,
    composer, banner, and modal backdrops; desktop visuals keep blur.
- `webui/css/chat.css`, `webui/js/chat.js`
  - Collapsed tool groups use `content-visibility: hidden` so hidden rows are
    skipped by layout and paint.
  - Tool row breathing, sheen, flash, and completion pop use opacity/transform
    pseudo-elements and spans; coarse pointers use a static warm glow, static
    ellipsis, and no row sweep or completion paint animation.
  - Coarse pointers skip height-growing entrance animations, status width and
    collapse animations, and use a single scroll adjustment rather than a
    continuous follow loop.
  - `scrollToBottom` only writes when the scroll position is not already at the
    target; repeated identical status labels skip layout reads.
  - Popups, expand/collapse, detail panels, and desktop entrance motion keep
    their animated behavior.

## Visual and functional verification

- Static shell screenshots at the same viewport show a mean absolute pixel
  difference of 0.64/255 and 0.001% of pixels above a 10-level threshold when
  the random-phase ambient canvas is hidden. With the ambient canvas visible,
  the only additional difference is its random wave phase (mean 2.7/255). The
  static layout, surfaces, text, controls, and colours are preserved.
- The mobile-only changes remove or freeze decorative motion during active work
  and scrolling: tool-row sweep, completion flash, grow entrance, pulse ring
  frequency, and backdrop blur are simplified on touch devices. All controls,
  tool detail expansion, status removal, composer activity indication, and
  message layout work with no browser page errors.
- Browser checks confirmed collapsed/expanded tool groups, tool spans, ambient
  layer opacity, status cleanup, and composer ring presence.
- Passing checks: `test_bg_labels_js.py`, `test_speech_chunker_js.py`,
  `test_persistent_chat_api.py`, `test_persistent_sessions_docs.py`,
  `test_tool_feedback.py`, `test_slash_commands.cjs`, and Ruff lint/format on
  the new profiler script. A pre-existing failure in
  `test_tool_run_grouping.cjs` for three unclassified event types is unchanged.

## Limitations and next steps

- This profile uses headless Chromium with software rasterization. CPU profile
  and main-thread metrics are reliable for JavaScript, style, layout, and paint
  ordering, but real phone GPU cost for filters, compositing, and display
  refresh is not directly measured. Validate the final build with Android
  remote debugging and Perfetto or Battery Historian on the actual phone.
- CPU throttling at 4x is a proxy for a mid-range phone, not a hardware power
  measurement. Absolute seconds are less meaningful than the baseline to
  optimized ratios.
- The live schedule is compressed to 4.7 events per second. Real Syna sessions
  usually wait on model and tool latency; the profile intentionally stresses
  event-driven UI work.
- Further headroom remains in the live event path: batching DOM writes and
  scroll reads across multiple events, reducing style invalidation from
  status/composer animations on phones, and rendering collapsed tool rows
  lazily. A diagnostic removing all 520 hidden rows only saved about 3% in this
  workload because content-visibility already skips their layout, so lazy rows
  are lower priority than batching layout reads.
- The page still loads about 4.84 MB of assets on first visit, including a
  4.0 MB Material Symbols font. The font is cached after first load, but
  subsetting it or shipping the used icons would reduce first-load network,
  parse, and memory cost.
- Scroll remains dominated by markdown layout and paint. If further scroll
  optimization is needed, consider a lighter mobile rendering budget for
  distant transcript ranges or splitting large markdown bubbles.
