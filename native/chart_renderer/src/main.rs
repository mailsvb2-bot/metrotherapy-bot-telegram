#![forbid(unsafe_code)]

mod ad_image;

use plotters::prelude::*;
use plotters::style::text_anchor::{HPos, Pos, VPos};
use serde::Deserialize;
use std::io::{self, Read, Write};

const MAX_REQUEST: u64 = 8 * 1024 * 1024;
const MAX_FONT_BYTES: u64 = 8 * 1024 * 1024;
const MAX_POINTS: usize = 100_000;
const FONT: &str = "metro";

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Axis {
    label: String,
    min: f64,
    max: f64,
    ticks: Vec<f64>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Tick {
    x: f64,
    label: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Line,
    Bar,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Series {
    label: String,
    color: [u8; 3],
    kind: Kind,
    #[serde(default)]
    secondary: bool,
    #[serde(default)]
    bar_width: Option<f64>,
    values: Vec<(f64, Option<f64>)>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Chart {
    width: u32,
    height: u32,
    title: String,
    x_label: String,
    #[serde(default)]
    x_context: String,
    x_min: f64,
    x_max: f64,
    x_ticks: Vec<Tick>,
    y: Axis,
    secondary_y: Option<Axis>,
    series: Vec<Series>,
    #[serde(default)]
    zero_line: bool,
}

fn valid_range(min: f64, max: f64) -> bool {
    min.is_finite() && max.is_finite() && min < max && (max - min).is_finite()
}

fn axis_valid(axis: &Axis) -> bool {
    valid_range(axis.min, axis.max)
        && axis.label.chars().count() <= 80
        && axis.ticks.len() <= 32
        && axis
            .ticks
            .iter()
            .all(|t| t.is_finite() && *t >= axis.min && *t <= axis.max)
}

impl Chart {
    fn validate(&self) -> Result<()> {
        if !(640..=2048).contains(&self.width)
            || !(360..=1536).contains(&self.height)
            || !valid_range(self.x_min, self.x_max)
            || self.title.chars().count() > 180
            || self.x_label.chars().count() > 80
            || self.x_context.chars().count() > 80
            || self.x_ticks.len() > 80
            || self.series.len() > 8
            || !axis_valid(&self.y)
            || self
                .secondary_y
                .as_ref()
                .is_some_and(|axis| !axis_valid(axis))
            || self.x_ticks.iter().any(|t| {
                !t.x.is_finite()
                    || t.x < self.x_min
                    || t.x > self.x_max
                    || t.label.chars().count() > 40
            })
            || self.series.iter().any(|s| {
                s.label.chars().count() > 80
                    || s.values.len() > MAX_POINTS
                    || (s.secondary && self.secondary_y.is_none())
                    || s.bar_width.is_some_and(|width| {
                        !width.is_finite() || width <= 0.0 || width > self.x_max - self.x_min
                    })
                    || s.values.iter().any(|(x, y)| {
                        !x.is_finite()
                            || *x < self.x_min
                            || *x > self.x_max
                            || y.is_some_and(|value| !value.is_finite())
                    })
            })
            || self.series.iter().map(|s| s.values.len()).sum::<usize>() > MAX_POINTS
        {
            return Err("invalid or oversized chart".into());
        }
        Ok(())
    }
}

fn tick_label(value: f64) -> String {
    if value == 0.0 {
        return "0".into();
    }
    if value.abs() >= 1e8 || value.abs() < 0.01 {
        return format!("{value:.2e}");
    }
    if value.fract() == 0.0 {
        format!("{value:.0}")
    } else {
        format!("{value:.2}")
            .trim_end_matches('0')
            .trim_end_matches('.')
            .into()
    }
}

fn render(chart: &Chart) -> Result<Vec<u8>> {
    chart.validate()?;
    let (w, h) = (chart.width as i32, chart.height as i32);
    let mut buffer = vec![255; chart.width as usize * chart.height as usize * 3];
    {
        let root = BitMapBackend::with_buffer(&mut buffer, (chart.width, chart.height))
            .into_drawing_area();
        root.fill(&WHITE)?;
        let ink = RGBColor(35, 44, 58);
        let grid = RGBColor(217, 224, 232);
        let mut title_size = 36;
        while title_size > 14
            && root
                .estimate_text_size(
                    &chart.title,
                    &TextStyle::from((FONT, title_size).into_font().style(FontStyle::Bold)),
                )?
                .0
                > w as u32 - 32
        {
            title_size -= 1;
        }
        let title_style = TextStyle::from((FONT, title_size).into_font().style(FontStyle::Bold))
            .color(&ink)
            .pos(Pos::new(HPos::Center, VPos::Center));
        root.draw(&Text::new(chart.title.as_str(), (w / 2, 29), title_style))?;
        let regular = TextStyle::from((FONT, 22).into_font()).color(&ink);
        let center = regular.clone().pos(Pos::new(HPos::Center, VPos::Center));
        // Reserve a legend strip, leaving independent margins for secondary units.
        let left = 134;
        let right = w - if chart.secondary_y.is_some() { 134 } else { 28 };
        let top = 100;
        let bottom = h - if chart.x_label.is_empty() { 82 } else { 110 };
        let sx = |x: f64| {
            left + ((x - chart.x_min) / (chart.x_max - chart.x_min) * (right - left) as f64).round()
                as i32
        };
        let sy = |y: f64, axis: &Axis| {
            bottom
                - ((y.clamp(axis.min, axis.max) - axis.min) / (axis.max - axis.min)
                    * (bottom - top) as f64)
                    .round() as i32
        };
        for value in &chart.y.ticks {
            let py = sy(*value, &chart.y);
            root.draw(&PathElement::new(vec![(left, py), (right, py)], grid))?;
            root.draw(&Text::new(
                tick_label(*value),
                (left - 9, py),
                regular.clone().pos(Pos::new(HPos::Right, VPos::Center)),
            ))?;
        }
        if chart.zero_line && chart.y.min <= 0.0 && chart.y.max >= 0.0 {
            let py = sy(0.0, &chart.y);
            root.draw(&PathElement::new(
                vec![(left, py), (right, py)],
                ink.mix(0.55).stroke_width(2),
            ))?;
        }
        root.draw(&PathElement::new(
            vec![(left, top), (left, bottom), (right, bottom)],
            ink,
        ))?;
        if let Some(axis) = &chart.secondary_y {
            root.draw(&PathElement::new(vec![(right, top), (right, bottom)], ink))?;
            for value in &axis.ticks {
                root.draw(&Text::new(
                    tick_label(*value),
                    (right + 9, sy(*value, axis)),
                    regular.clone().pos(Pos::new(HPos::Left, VPos::Center)),
                ))?;
            }
            root.draw(&Text::new(
                axis.label.as_str(),
                (w - 18, (top + bottom) / 2),
                TextStyle::from((FONT, 24).into_font().transform(FontTransform::Rotate90))
                    .color(&ink)
                    .pos(Pos::new(HPos::Center, VPos::Center)),
            ))?;
        }
        root.draw(&Text::new(
            chart.y.label.as_str(),
            (20, (top + bottom) / 2),
            TextStyle::from((FONT, 24).into_font().transform(FontTransform::Rotate270))
                .color(&ink)
                .pos(Pos::new(HPos::Center, VPos::Center)),
        ))?;
        if !chart.x_label.is_empty() {
            root.draw(&Text::new(
                chart.x_label.as_str(),
                (w / 2, h - 15),
                center.clone(),
            ))?;
        }
        if !chart.x_context.is_empty() {
            root.draw(&Text::new(
                chart.x_context.as_str(),
                (right, h - 15),
                regular.clone().pos(Pos::new(HPos::Right, VPos::Center)),
            ))?;
        }
        let mut last_label_right = i32::MIN;
        for tick in &chart.x_ticks {
            let px = sx(tick.x);
            root.draw(&PathElement::new(
                vec![(px, top), (px, bottom)],
                grid.mix(0.65),
            ))?;
            root.draw(&PathElement::new(vec![(px, bottom), (px, bottom + 5)], ink))?;
            let label_width = tick
                .label
                .lines()
                .map(|line| {
                    root.estimate_text_size(line, &regular)
                        .map(|size| size.0 as i32)
                })
                .collect::<std::result::Result<Vec<_>, _>>()?
                .into_iter()
                .max()
                .unwrap_or(0);
            if px - label_width / 2 <= last_label_right + 8 && last_label_right != i32::MIN {
                continue;
            }
            for (line, text) in tick.label.lines().enumerate() {
                root.draw(&Text::new(
                    text,
                    (px, bottom + 19 + line as i32 * 23),
                    center.clone(),
                ))?;
            }
            last_label_right = px + label_width / 2;
        }
        // Draw bars below lines. Missing samples break runs rather than
        // inventing zero or connecting observations across absent measurements.
        for series in chart.series.iter().filter(|s| matches!(s.kind, Kind::Bar)) {
            let axis = if series.secondary {
                chart.secondary_y.as_ref().ok_or("missing secondary axis")?
            } else {
                &chart.y
            };
            let color = RGBColor(series.color[0], series.color[1], series.color[2]);
            let half = if let Some(width) = series.bar_width {
                (width / (chart.x_max - chart.x_min) * (right - left) as f64 / 2.0)
                    .round()
                    .clamp(1.0, (right - left) as f64) as i32
            } else {
                ((right - left) / (series.values.len().max(1) as i32 * 3)).clamp(1, 18)
            };
            let base = sy(0.0, axis);
            for (x, y) in &series.values {
                if let Some(value) = y {
                    let px = sx(*x);
                    let py = sy(*value, axis);
                    if *value != 0.0 {
                        root.draw(&Rectangle::new(
                            [
                                (px.saturating_sub(half).max(left), py.min(base)),
                                (px.saturating_add(half).min(right), py.max(base)),
                            ],
                            color.mix(0.32).filled(),
                        ))?;
                    }
                }
            }
        }
        for series in chart.series.iter().filter(|s| matches!(s.kind, Kind::Line)) {
            let axis = if series.secondary {
                chart.secondary_y.as_ref().ok_or("missing secondary axis")?
            } else {
                &chart.y
            };
            let color = RGBColor(series.color[0], series.color[1], series.color[2]);
            let mut last = None;
            for (x, y) in &series.values {
                if let Some(value) = y {
                    let p = (sx(*x), sy(*value, axis));
                    if let Some(previous) = last {
                        root.draw(&PathElement::new(vec![previous, p], color.stroke_width(3)))?;
                    }
                    root.draw(&Circle::new(p, 6, color.filled()))?;
                    last = Some(p);
                } else {
                    last = None;
                }
            }
        }
        let labelled: Vec<_> = chart
            .series
            .iter()
            .filter(|s| !s.label.is_empty())
            .collect();
        if !labelled.is_empty() {
            let slot = (right - left) / labelled.len() as i32;
            for (i, s) in labelled.iter().enumerate() {
                let x = left + slot * i as i32 + 5;
                let c = RGBColor(s.color[0], s.color[1], s.color[2]);
                if matches!(s.kind, Kind::Bar) {
                    root.draw(&Rectangle::new(
                        [(x, 51), (x + 18, 67)],
                        c.mix(0.32).filled(),
                    ))?;
                } else {
                    root.draw(&PathElement::new(
                        vec![(x, 59), (x + 18, 59)],
                        c.stroke_width(4),
                    ))?;
                }
                root.draw(&Text::new(
                    s.label.as_str(),
                    (x + 24, 59),
                    regular.clone().pos(Pos::new(HPos::Left, VPos::Center)),
                ))?;
            }
        }
        root.present()?;
    }
    let mut output = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut output, chart.width, chart.height);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Best);
        let mut writer = encoder.write_header()?;
        writer.write_image_data(&buffer)?;
    }
    Ok(output)
}

fn register_font(path: std::ffi::OsString, style: FontStyle) -> Result<()> {
    let font_file = std::fs::File::open(path)?;
    let mut bytes = Vec::new();
    font_file.take(MAX_FONT_BYTES + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_FONT_BYTES {
        return Err("font oversized".into());
    }
    let bytes = Box::leak(bytes.into_boxed_slice());
    plotters::style::register_font(FONT, style, bytes).map_err(|_| "invalid font")?;
    Ok(())
}

fn run() -> Result<()> {
    // Explicit trusted font paths from the canonical caller. No network, DB,
    // shell, or user information in argv. Fonts are pinned by the build.
    let mut args = std::env::args_os().skip(1);
    let font_path = args.next().ok_or("font required")?;
    if font_path == "--validate-ad-image" {
        if args.next().is_some() {
            return Err("unexpected image validation argument".into());
        }
        let mut input = Vec::new();
        io::stdin()
            .lock()
            .take(ad_image::MAX_BYTES as u64 + 1)
            .read_to_end(&mut input)?;
        let result = ad_image::inspect(&input).map_or_else(|err| err.code(), |()| "AD_IMAGE_OK");
        io::stdout().lock().write_all(result.as_bytes())?;
        return Ok(());
    }
    register_font(font_path, FontStyle::Normal)?;
    if let Some(bold) = args.next() {
        register_font(bold, FontStyle::Bold)?;
    }
    let mut input = Vec::new();
    io::stdin()
        .lock()
        .take(MAX_REQUEST + 1)
        .read_to_end(&mut input)?;
    if input.len() as u64 > MAX_REQUEST {
        return Err("request oversized".into());
    }
    let chart: Chart = serde_json::from_slice(&input)?;
    io::stdout().lock().write_all(&render(&chart)?)?;
    Ok(())
}

fn main() {
    if run().is_err() {
        eprintln!("CHART_RENDER_FAILED");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn fixture() -> Chart {
        serde_json::from_str(r#"{"width":1280,"height":672,"title":"Динамика","x_label":"Практики","x_min":0,"x_max":4,"x_ticks":[{"x":0,"label":"10:00"}],"y":{"label":"Оценка","min":-10.5,"max":10.5,"ticks":[-10,0,10]},"secondary_y":null,"series":[{"label":"До","color":[255,0,0],"kind":"line","values":[[0,2],[1,null],[2,-3]]}],"zero_line":true}"#).unwrap()
    }
    #[test]
    fn rejects_invalid_budget_and_secondary_axis() {
        let mut c = fixture();
        assert!(c.validate().is_ok());
        c.width = 100_000;
        assert!(c.validate().is_err());
        c.width = 1280;
        c.series[0].secondary = true;
        assert!(c.validate().is_err());
        c.series[0].secondary = false;
        c.series[0].values[0].1 = Some(f64::NAN);
        assert!(c.validate().is_err());
    }
    #[test]
    fn invalid_ranges_and_outside_ticks_fail() {
        let mut c = fixture();
        c.x_max = c.x_min;
        assert!(c.validate().is_err());
        c.x_max = 4.0;
        c.x_ticks[0].x = 5.0;
        assert!(c.validate().is_err());
    }
}
