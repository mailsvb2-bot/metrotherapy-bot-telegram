# Rust chart renderer evaluation (not enabled in production)

This isolated candidate evaluates replacing the Python Matplotlib/Pillow
rendering stack. It does not change any bot entry point, dependency lock,
systemd unit, deployment script, persisted chart, or production database.
It uses Plotters' bitmap backend, ab_glyph fonts and PNG encoding, with a
bounded JSON request on stdin and a PNG on stdout. The caller must provide
a known font file; the eventual release must pin and verify its fonts.

## Reproduce

From the repository root, with the existing Python dependencies installed
and the Rust 1.97.1 toolchain available:

```sh
cargo test --locked --manifest-path native/chart_renderer/Cargo.toml
cargo build --release --locked --manifest-path native/chart_renderer/Cargo.toml
python native/chart_renderer/evaluate.py \
  --binary native/chart_renderer/target/release/metro-chart-renderer \
  --font /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf \
  --font-bold /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf \
  --output /tmp/metro-chart-evaluation --samples 8
```

The evaluator invokes the actual existing six chart owners with synthetic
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

- Replace rendering *within* the existing owners in `services/charts.py`,
  `services/admin_tariffs.py`, and `services/messenger/progress_charts.py`,
  keeping cache identities, permissions, period filtering, state and
  messenger contracts. Derive JSON from their real data without depending
  on Matplotlib; this evaluator's figure extraction is only a comparison.
- Preserve explicit operator plotting in `dashboard/sla_dashboard.py` and
  `dashboard/sla_retention_money.py` including histogram and interactive
  inspection, or migrate those through their existing CLI boundary.
- Migrate prewarm and runtime paths; preserve immutable build and rollback.
  Build a SHA-bound renderer for supported Linux and Windows CI and the
  production artifact, pin licensed fonts and verify their Cyrillic glyphs.
- Validate missing data, long histories, narrow screens, cache reuse,
  corrupt images, concurrent renders, timeout and missing binary; no
  silent fallback to a second production renderer.
- Run Rust tests and supply-chain audit, exact Python regression suite,
  release hygiene, PostgreSQL, actual Telegram/VK/MAX delivery acceptance,
  and compare cold/warm latency, RSS under realistic load, and PNG size.
- Remove Matplotlib and Pillow only after all imports and dependency locks
  are migrated and audited. No security scan exception or gate bypass.
