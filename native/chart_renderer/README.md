# Rust chart renderer evaluation (not enabled in production)

This draft migrates bot chart owners to the Rust rendering stack. The actual working production version is not changed. The operator-only dashboards keep explicit plotting via locally saved PNG previews (also usable headlessly); the review includes removing the legacy plotting dependencies. The legacy evaluator remains offline, isolated from runtime.
It uses Plotters' bitmap backend, ab_glyph fonts and PNG encoding, with a
bounded JSON request on stdin and a PNG on stdout. The caller must provide
a known font file; the build pins and verifies the bundled licensed fonts.

## Reproduce

From the repository root, with the existing Python dependencies installed
and the Rust 1.97.1 toolchain available:

```sh
cargo test --locked --manifest-path native/chart_renderer/Cargo.toml
cargo build --release --locked --manifest-path native/chart_renderer/Cargo.toml
python tests/tools/evaluate_native_chart_renderer.py \
  --legacy-root /tmp/metrotherapy-legacy-checkout \
  --binary native/chart_renderer/target/release/metro-chart-renderer \
  --font /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf \
  --font-bold /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf \
  --output /tmp/metro-chart-evaluation --samples 8
```

Use an isolated checkout of main c8eccb9cfcff99a58e15b5eb2a9b99e96379ffa2 for --legacy-root. The evaluator invokes the actual previous six chart owners with synthetic
ratings and a disposable SQLite database, captures the actual plotted
coordinates, missing points, axes, ticks and labels from their matplotlib
figures, and uses these for the candidate. Both output PNGs are verified
and retained outside the source tree. No real messenger request goes out.
This evaluator is not a production dependency or alternative execution path.

## Measured on 2026-12-22 (Linux, 8 warm samples per rendering)

Median raster/PNG encoding including Rust process startup, not entire
messenger delivery or a production SLA. Old figure data preparation is
excluded on both sides. The candidate uses high compression.

| Existing chart | Old ms | Rust ms | Old bytes | Rust bytes |
|---|---:|---:|---:|---:|
| Work/home mood | 94.70 | 38.22 | 62177 | 43613 |
| Overall mood | 87.81 | 36.95 | 57724 | 40701 |
| Current-state ratings | 90.39 | 33.79 | 58949 | 41199 |
| Tariff dynamics | 120.37 | 41.21 | 56602 | 45476 |
| VK/MAX progress | 118.80 | 53.18 | 66684 | 59309 |
| Admin tariff report | 122.18 | 40.41 | 45249 | 46771 |

Confirmed: six PNGs with the original dimensions, readable Cyrillic,
price and payment axes, date context, bars, gaps in measurements, separate
series. Dense ticks are thinned for legibility without dropping data.
This is not pixel-identical and not a production acceptance.

## Remaining migration gate

- [Implemented in draft] Replace rendering *within* the existing owners in `services/charts.py`,
  `services/admin_tariffs.py`, and `services/messenger/progress_charts.py`,
  keeping cache identities, permissions, period filtering, state and
  messenger contracts. Derive JSON from their real data without depending
  on Matplotlib; this evaluator's figure extraction is only a comparison.
- [Implemented in draft] Preserve explicit operator plotting in `dashboard/sla_dashboard.py` and
  `dashboard/sla_retention_money.py` including histogram and local browser PNG inspection through the existing CLI boundary.
- [Bot prewarm and immutable build integrated in draft] Preserve rollback and verify release on exact platform.
  Build a SHA-bound renderer for supported Linux and Windows CI and the
  production artifact, pin licensed fonts and verify their Cyrillic glyphs.
- Validate missing data, long histories, narrow screens, cache reuse,
  corrupt images, concurrent renders, timeout and missing binary; no
  silent fallback to a second production renderer.
- Run Rust tests and supply-chain audit (release gate invokes pinned RustSec cargo-audit), exact Python regression suite,
  release hygiene, PostgreSQL, actual Telegram/VK/MAX delivery acceptance,
  and compare cold/warm latency, RSS under realistic load, and PNG size.
- Remove Matplotlib and Pillow only after all runtime imports and dependency locks
  are migrated and audited. No security scan exception or gate bypass.

## Local migration validation (2026-12-22)

- Clean Python 3.12 environment without Pillow, Matplotlib, or NumPy: 2,365
  tests passed; measured combined coverage 73.54%, branch coverage 65.33%.
- Both Rust validation tests passed; the hermetic regression, deep user
  journey, strict validation, lint, dependency lock, and release hygiene
  checks passed. Python runtime lock audit reported no known vulnerabilities.
- RustSec cargo-audit 0.23.0 scanned 46 locked crates: no known
  vulnerabilities; one maintenance warning, RUSTSEC-2026-0192
  (ttf-parser 0.25.1 is unmaintained). The parser receives only bundled,
  SHA-verified fonts, never uploaded images or fonts. Follow upstream for
  a maintained successor. CI still audits the lock without advisory ignores.
- The production and physical messenger delivery gates are not waived.
