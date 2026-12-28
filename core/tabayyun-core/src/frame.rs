//! [`SeriesFrame`]: one time series plus metadata, with Arrow conversion.

use crate::error::{Error, Result};
use crate::modes::ModeSpec;
use crate::quality::Quality;
use crate::time::snap_to_nice;
use arrow::array::{
    Array, ArrayRef, Float32Array, Float64Array, Int16Array, Int32Array, Int64Array, Int8Array, RecordBatch,
    StringArray, TimestampMicrosecondArray, TimestampMillisecondArray, TimestampNanosecondArray,
    TimestampSecondArray, UInt16Array, UInt32Array, UInt64Array, UInt8Array,
};
use arrow::datatypes::{DataType, Field, Schema, TimeUnit};
use serde::{Deserialize, Serialize};
use std::sync::Arc;

/// What the series represents; some checks are skipped for setpoints and status tags.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum SeriesKind {
    #[default]
    Measurement,
    Counter,
    Setpoint,
    Status,
}

/// Which irradiance a series in W/m² measures (ADR-0022, spec 043): global horizontal, direct
/// normal, diffuse horizontal, or in the plane of the array.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IrradianceComponent {
    Ghi,
    Dni,
    Dhi,
    Poa,
}

/// How the historian compressed the series (spec 075, ADR-0031): PI's exception and
/// compression settings or another historian's equivalents, deviations in the series' unit.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize, Default)]
pub struct Compression {
    /// Dead band of the interface: a value within it of the last sent one is not sent.
    /// 0 or above.
    #[serde(default)]
    pub exc_dev: Option<f64>,
    /// Swinging-door deviation of the archive: the archived points reconstruct the signal
    /// within it by linear interpolation. 0 or above.
    #[serde(default)]
    pub comp_dev: Option<f64>,
    /// A point is archived at least this often, in ns. Above 0.
    #[serde(default)]
    pub comp_max_ns: Option<i64>,
}

impl Compression {
    /// Whether the settings drop samples at all: a deviation that is a number above 0.
    pub fn compresses(&self) -> bool {
        self.dead_band().is_some()
    }

    /// The swinging-door deviation when it is a number above 0: linear runs between archived
    /// points are then the archive's drawing.
    pub fn swinging_door(&self) -> Option<f64> {
        self.comp_dev.filter(|d| d.is_finite() && *d > 0.0)
    }

    /// The larger of the two deviations when one is a number above 0: a signal that moves
    /// less than this is not recorded.
    pub fn dead_band(&self) -> Option<f64> {
        let above_0 = |d: Option<f64>| d.filter(|d| d.is_finite() && *d > 0.0);
        match (above_0(self.comp_dev), above_0(self.exc_dev)) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (a, b) => a.or(b),
        }
    }

    fn validate(&self) -> std::result::Result<(), &'static str> {
        let deviation = |d: Option<f64>| d.is_none_or(|d| d.is_finite() && d >= 0.0);
        if !deviation(self.exc_dev) {
            return Err("compression.exc_dev must be a number of 0 or above");
        }
        if !deviation(self.comp_dev) {
            return Err("compression.comp_dev must be a number of 0 or above");
        }
        if self.comp_max_ns.is_some_and(|ns| ns <= 0) {
            return Err("compression.comp_max_ns must be above 0");
        }
        Ok(())
    }
}

/// Series metadata. Everything optional except `id`; checks fall back to the baseline
/// [`crate::Profile`] when a field is missing.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
pub struct SeriesMeta {
    pub id: String,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub unit: Option<String>,
    #[serde(default)]
    pub kind: SeriesKind,
    /// Expected sampling interval in ns. `None` = derive from data.
    #[serde(default)]
    pub expected_interval_ns: Option<i64>,
    #[serde(default)]
    pub physical_min: Option<f64>,
    #[serde(default)]
    pub physical_max: Option<f64>,
    /// Smallest meaningful change; `None` = derive from data.
    #[serde(default)]
    pub resolution: Option<f64>,
    /// Explicit non-negativity. `None` = infer from unit.
    #[serde(default)]
    pub non_negative: Option<bool>,
    /// Latitude of the site in degrees, north positive (ADR-0022). With `longitude`: both or
    /// neither.
    #[serde(default)]
    pub latitude: Option<f64>,
    /// Longitude of the site in degrees, east positive.
    #[serde(default)]
    pub longitude: Option<f64>,
    /// Which irradiance the series measures; `None`: not said (the irradiance limits then
    /// take it for global horizontal irradiance).
    #[serde(default)]
    pub irradiance_component: Option<IrradianceComponent>,
    /// AC capacity of the plant the series belongs to, in the series' unit, above 0
    /// (ADR-0023). It is what says "this power series is a PV plant's" to the clipping check.
    #[serde(default)]
    pub ac_capacity: Option<f64>,
    /// How the historian compressed the series (ADR-0031); `None`: not said. `tby.flatline`,
    /// `tby.resolution_loss` and `tby.interpolation_artifacts` read it.
    #[serde(default)]
    pub compression: Option<Compression>,
    /// When the asset is idle or in maintenance (spec 090, ADR-0037); `None`: no modes. The
    /// registry segments the frame with it and the mode-aware checks see the running samples.
    #[serde(default)]
    pub operating_modes: Option<ModeSpec>,
}

impl SeriesMeta {
    pub fn new(id: impl Into<String>) -> Self {
        Self { id: id.into(), ..Default::default() }
    }

    /// The site's `(latitude, longitude)` when the metadata carries both, in range.
    pub fn location(&self) -> Option<(f64, f64)> {
        match (self.latitude, self.longitude) {
            (Some(lat), Some(lon)) if self.validate_location().is_ok() => Some((lat, lon)),
            _ => None,
        }
    }

    /// The plant's AC capacity when the metadata carries one that is a number above 0.
    pub fn capacity(&self) -> Option<f64> {
        self.ac_capacity.filter(|c| c.is_finite() && *c > 0.0)
    }

    /// The historian's compression settings when the metadata carries some that compress (a
    /// deviation above 0); settings that drop nothing are no compression.
    pub fn compression(&self) -> Option<&Compression> {
        self.compression.as_ref().filter(|c| c.validate().is_ok() && c.compresses())
    }

    /// The operating-mode definition when the metadata carries one that defines something
    /// (an idle rule or a maintenance window) and validates.
    pub fn operating_modes(&self) -> Option<&ModeSpec> {
        self.operating_modes.as_ref().filter(|m| !m.is_empty() && m.validate().is_ok())
    }

    /// What the metadata must hold wherever it enters the core: latitude and longitude come
    /// together, as numbers within −90..90 and −180..180; a capacity is a number above 0; a
    /// compression's deviations are numbers of 0 or above and its `comp_max_ns` is above 0;
    /// operating modes hold what [`ModeSpec::validate`] asks.
    pub fn validate(&self) -> Result<()> {
        self.validate_location()?;
        if let Some(Err(reason)) = self.operating_modes.as_ref().map(ModeSpec::validate) {
            return Err(Error::InvalidFrame(format!("series {}: {reason}", self.id)));
        }
        if let Some(Err(reason)) = self.compression.as_ref().map(Compression::validate) {
            return Err(Error::InvalidFrame(format!("series {}: {reason}", self.id)));
        }
        if self.ac_capacity.is_some() && self.capacity().is_none() {
            return Err(Error::InvalidFrame(format!(
                "series {}: ac_capacity must be a number above 0",
                self.id
            )));
        }
        Ok(())
    }

    fn validate_location(&self) -> Result<()> {
        let bad = |reason: &str| Err(Error::InvalidFrame(format!("series {}: {reason}", self.id)));
        match (self.latitude, self.longitude) {
            (None, None) => Ok(()),
            (Some(_), None) => bad("latitude without longitude"),
            (None, Some(_)) => bad("longitude without latitude"),
            (Some(lat), _) if !(-90.0..=90.0).contains(&lat) => bad("latitude must be within -90..90"),
            (_, Some(lon)) if !(-180.0..=180.0).contains(&lon) => bad("longitude must be within -180..180"),
            _ => Ok(()),
        }
    }

    /// Non-negativity: explicit flag, else inferred from the unit.
    pub fn is_non_negative(&self) -> bool {
        if let Some(v) = self.non_negative {
            return v;
        }
        match self.unit.as_deref().map(|u| u.trim().to_ascii_lowercase()) {
            Some(u) => NON_NEGATIVE_UNITS.contains(&u.as_str()),
            None => false,
        }
    }

    /// Physical limits: explicit, else unit defaults (percent, kelvin, relative humidity...).
    pub fn physical_limits(&self) -> (Option<f64>, Option<f64>) {
        if self.physical_min.is_some() || self.physical_max.is_some() {
            return (self.physical_min, self.physical_max);
        }
        match self.unit.as_deref().map(|u| u.trim().to_ascii_lowercase()) {
            Some(u) => match u.as_str() {
                "%" | "percent" | "pct" => (Some(0.0), Some(100.0)),
                "%rh" | "rh" => (Some(0.0), Some(100.0)),
                "k" | "kelvin" => (Some(0.0), None),
                "ph" => (Some(0.0), Some(14.0)),
                "w/m2" | "w/m²" | "wm-2" => (Some(-4.0), Some(2000.0)),
                _ => (None, None),
            },
            None => (None, None),
        }
    }
}

/// Units whose physical quantity cannot be negative. Energy import and power are handled per
/// series (bidirectional meters exist), so they are *not* listed here.
const NON_NEGATIVE_UNITS: &[&str] = &[
    "m3/h", "m³/h", "m3/s", "l/s", "l/min", "kg/h", "t/h", "kg/s", "nm3/h", "sm3/h", "ppm", "ppb", "mg/l",
    "g/l", "mol/l", "%rh", "rh", "k", "kelvin", "kwh", "mwh", "wh", "m", "mm", "cm", "bar", "bara", "kpa",
    "pa", "psia", "rpm", "hz", "lux",
];

/// One time series. Timestamps are ns since epoch (UTC), values `f64` with NaN for null.
/// The frame keeps the order in which the source delivered samples; call
/// [`SeriesFrame::normalized`] to get a sorted, de-duplicated view for value checks.
#[derive(Debug, Clone, PartialEq)]
pub struct SeriesFrame {
    pub meta: SeriesMeta,
    pub ts: Vec<i64>,
    pub values: Vec<f64>,
    pub quality: Vec<Quality>,
    /// When each sample reached the historian / Tabayyun (ns since epoch), if known.
    /// Enables the latency check.
    pub ingest_ts: Option<Vec<i64>>,
    /// The source's raw status code per sample when the connector keeps one (OPC UA
    /// `StatusCode`, spec 076); 0 is "no code". `None` = the source has no codes.
    pub quality_code: Option<Vec<u32>>,
}

/// What [`SeriesFrame::normalized`] changed.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Normalization {
    pub was_sorted: bool,
    pub exact_duplicates_removed: usize,
    pub conflicting_duplicates: usize,
}

impl SeriesFrame {
    pub fn new(meta: SeriesMeta, ts: Vec<i64>, values: Vec<f64>, quality: Vec<Quality>) -> Result<Self> {
        if ts.len() != values.len() || ts.len() != quality.len() {
            return Err(Error::InvalidFrame(format!(
                "length mismatch: ts={} values={} quality={}",
                ts.len(),
                values.len(),
                quality.len()
            )));
        }
        meta.validate()?;
        Ok(Self { meta, ts, values, quality, ingest_ts: None, quality_code: None })
    }

    /// Attach the source's raw status codes (same length as `ts`, spec 076).
    pub fn with_quality_code(mut self, quality_code: Vec<u32>) -> Result<Self> {
        if quality_code.len() != self.ts.len() {
            return Err(Error::InvalidFrame(format!(
                "quality_code length {} != ts length {}",
                quality_code.len(),
                self.ts.len()
            )));
        }
        self.quality_code = Some(quality_code);
        Ok(self)
    }

    /// Attach ingest timestamps (same length as `ts`).
    pub fn with_ingest_ts(mut self, ingest_ts: Vec<i64>) -> Result<Self> {
        if ingest_ts.len() != self.ts.len() {
            return Err(Error::InvalidFrame(format!(
                "ingest_ts length {} != ts length {}",
                ingest_ts.len(),
                self.ts.len()
            )));
        }
        self.ingest_ts = Some(ingest_ts);
        Ok(self)
    }

    pub fn with_default_quality(meta: SeriesMeta, ts: Vec<i64>, values: Vec<f64>) -> Result<Self> {
        let q = vec![Quality::Good; ts.len()];
        Self::new(meta, ts, values, q)
    }

    pub fn len(&self) -> usize {
        self.ts.len()
    }

    pub fn is_empty(&self) -> bool {
        self.ts.is_empty()
    }

    pub fn is_sorted(&self) -> bool {
        self.ts.windows(2).all(|w| w[0] <= w[1])
    }

    pub fn first_ts(&self) -> Option<i64> {
        self.ts.iter().copied().min()
    }

    pub fn last_ts(&self) -> Option<i64> {
        self.ts.iter().copied().max()
    }

    /// Newest timestamp among samples whose quality is usable and whose value is finite.
    pub fn last_good_ts(&self) -> Option<i64> {
        self.ts
            .iter()
            .zip(&self.values)
            .zip(&self.quality)
            .filter(|((_, v), q)| q.is_usable() && v.is_finite())
            .map(|((t, _), _)| *t)
            .max()
    }

    /// Stable sort by timestamp and removal of exact duplicates (same ts, same value, same
    /// quality). Conflicting duplicates (same ts, different value) are kept (first wins for
    /// value checks) and counted so `timestamp_integrity` can report them.
    pub fn normalized(&self) -> (SeriesFrame, Normalization) {
        // Strictly increasing timestamps: nothing to sort and no duplicate to drop, so the
        // result is a copy. This is every series read from the cache, and each check
        // normalises its input, so the general path below was a tenth of a run (spec 050).
        if self.ts.windows(2).all(|w| w[0] < w[1]) {
            return (self.clone(), Normalization { was_sorted: true, ..Default::default() });
        }
        let mut idx: Vec<usize> = (0..self.len()).collect();
        let was_sorted = self.is_sorted();
        idx.sort_by_key(|&i| self.ts[i]);
        let mut ts = Vec::with_capacity(self.len());
        let mut values = Vec::with_capacity(self.len());
        let mut quality = Vec::with_capacity(self.len());
        let mut ingest: Vec<i64> = Vec::with_capacity(if self.ingest_ts.is_some() { self.len() } else { 0 });
        let mut codes: Vec<u32> =
            Vec::with_capacity(if self.quality_code.is_some() { self.len() } else { 0 });
        let mut report = Normalization { was_sorted, ..Default::default() };
        for &i in &idx {
            if let Some(&last_ts) = ts.last() {
                if last_ts == self.ts[i] {
                    let last_v: f64 = *values.last().unwrap();
                    let same_value = (last_v.is_nan() && self.values[i].is_nan()) || last_v == self.values[i];
                    let same_code = match &self.quality_code {
                        Some(c) => *codes.last().unwrap() == c[i],
                        None => true,
                    };
                    if same_value && *quality.last().unwrap() == self.quality[i] && same_code {
                        report.exact_duplicates_removed += 1;
                    } else {
                        report.conflicting_duplicates += 1;
                    }
                    continue;
                }
            }
            ts.push(self.ts[i]);
            values.push(self.values[i]);
            quality.push(self.quality[i]);
            if let Some(ing) = &self.ingest_ts {
                ingest.push(ing[i]);
            }
            if let Some(c) = &self.quality_code {
                codes.push(c[i]);
            }
        }
        let ingest_ts = self.ingest_ts.as_ref().map(|_| ingest);
        let quality_code = self.quality_code.as_ref().map(|_| codes);
        (SeriesFrame { meta: self.meta.clone(), ts, values, quality, ingest_ts, quality_code }, report)
    }

    /// Expected interval: metadata first, else the snapped mode of inter-arrival times.
    pub fn expected_interval_ns(&self) -> Option<i64> {
        if let Some(v) = self.meta.expected_interval_ns {
            return Some(v);
        }
        modal_interval(&self.ts)
    }

    // ---- Arrow conversion -------------------------------------------------------------

    /// Build from a RecordBatch with a timestamp column, a numeric value column and an
    /// optional quality column (`UInt8`/`UInt16`/`Int32` code 0..3, or `Utf8` flag text).
    pub fn from_record_batch(
        meta: SeriesMeta,
        batch: &RecordBatch,
        ts_col: &str,
        value_col: &str,
        quality_col: Option<&str>,
    ) -> Result<Self> {
        Self::from_record_batch_ext(meta, batch, ts_col, value_col, quality_col, None)
    }

    /// As [`SeriesFrame::from_record_batch`], plus an optional ingest-timestamp column and an
    /// optional `quality_code` column (raw source status codes, found by name; spec 076).
    pub fn from_record_batch_ext(
        meta: SeriesMeta,
        batch: &RecordBatch,
        ts_col: &str,
        value_col: &str,
        quality_col: Option<&str>,
        ingest_col: Option<&str>,
    ) -> Result<Self> {
        let ts = timestamps_from_column(column(batch, ts_col)?)?;
        let values = values_from_column(column(batch, value_col)?)?;
        let quality = match quality_col {
            Some(c) => quality_from_column(column(batch, c)?)?,
            None => vec![Quality::Good; ts.len()],
        };
        let mut frame = Self::new(meta, ts, values, quality)?;
        if let Some(c) = ingest_col {
            frame = frame.with_ingest_ts(timestamps_from_column(column(batch, c)?)?)?;
        }
        // A column named `quality_code` that the caller configured as ts, value, quality or
        // ingest is that column, not raw status codes (a CSV may name its quality column so).
        let reserved = [Some(ts_col), Some(value_col), quality_col, ingest_col]
            .into_iter()
            .flatten()
            .any(|name| name == "quality_code");
        if !reserved {
            if let Some(col) = batch.column_by_name("quality_code") {
                let codes = quality_codes_from_column(col)?;
                // All-zero codes (or none at all) mean the source kept no codes.
                if codes.iter().any(|c| *c != 0) {
                    frame = frame.with_quality_code(codes)?;
                }
            }
        }
        Ok(frame)
    }

    /// Standard batch: `ts: Timestamp(ns, UTC)`, `value: Float64`, `quality: UInt8`, plus
    /// `ingest_ts: Timestamp(ns, UTC)` when the frame carries ingest times and
    /// `quality_code: UInt32` when it carries raw source status codes.
    pub fn to_record_batch(&self) -> Result<RecordBatch> {
        let ts_type = DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into()));
        let mut fields = vec![
            Field::new("ts", ts_type.clone(), false),
            Field::new("value", DataType::Float64, true),
            Field::new("quality", DataType::UInt8, false),
        ];
        let ts = TimestampNanosecondArray::from(self.ts.clone()).with_timezone("UTC");
        let values = Float64Array::from(
            self.values.iter().map(|v| if v.is_nan() { None } else { Some(*v) }).collect::<Vec<_>>(),
        );
        let quality = UInt8Array::from(self.quality.iter().map(|q| q.as_u8()).collect::<Vec<_>>());
        let mut columns: Vec<ArrayRef> = vec![Arc::new(ts), Arc::new(values), Arc::new(quality)];
        if let Some(ingest) = &self.ingest_ts {
            fields.push(Field::new("ingest_ts", ts_type, false));
            columns.push(Arc::new(TimestampNanosecondArray::from(ingest.clone()).with_timezone("UTC")));
        }
        if let Some(codes) = &self.quality_code {
            fields.push(Field::new("quality_code", DataType::UInt32, false));
            columns.push(Arc::new(UInt32Array::from(codes.clone())));
        }
        Ok(RecordBatch::try_new(Arc::new(Schema::new(fields)), columns)?)
    }
}

fn column<'a>(batch: &'a RecordBatch, name: &str) -> Result<&'a ArrayRef> {
    batch.column_by_name(name).ok_or_else(|| Error::InvalidFrame(format!("column `{name}` not found")))
}

fn timestamps_from_column(col: &ArrayRef) -> Result<Vec<i64>> {
    macro_rules! conv {
        ($arr:ty, $mult:expr) => {{
            let a = col.as_any().downcast_ref::<$arr>().unwrap();
            if a.null_count() > 0 {
                return Err(Error::InvalidFrame("timestamp column contains nulls".into()));
            }
            Ok(a.values().iter().map(|v| v * $mult).collect())
        }};
    }
    match col.data_type() {
        DataType::Timestamp(TimeUnit::Nanosecond, _) => conv!(TimestampNanosecondArray, 1),
        DataType::Timestamp(TimeUnit::Microsecond, _) => conv!(TimestampMicrosecondArray, 1_000),
        DataType::Timestamp(TimeUnit::Millisecond, _) => conv!(TimestampMillisecondArray, 1_000_000),
        DataType::Timestamp(TimeUnit::Second, _) => conv!(TimestampSecondArray, 1_000_000_000),
        DataType::Int64 => conv!(Int64Array, 1),
        other => Err(Error::InvalidFrame(format!("unsupported timestamp type {other}"))),
    }
}

fn values_from_column(col: &ArrayRef) -> Result<Vec<f64>> {
    macro_rules! conv {
        ($arr:ty) => {{
            let a = col.as_any().downcast_ref::<$arr>().unwrap();
            Ok((0..a.len()).map(|i| if a.is_null(i) { f64::NAN } else { a.value(i) as f64 }).collect())
        }};
    }
    match col.data_type() {
        DataType::Float64 => conv!(Float64Array),
        DataType::Float32 => conv!(Float32Array),
        DataType::Int64 => conv!(Int64Array),
        DataType::Int32 => conv!(Int32Array),
        other => Err(Error::InvalidFrame(format!("unsupported value type {other}"))),
    }
}

fn quality_from_column(col: &ArrayRef) -> Result<Vec<Quality>> {
    macro_rules! conv_num {
        ($arr:ty) => {{
            let a = col.as_any().downcast_ref::<$arr>().unwrap();
            Ok((0..a.len())
                .map(|i| if a.is_null(i) { Quality::Good } else { Quality::from_u8(a.value(i) as u8) })
                .collect())
        }};
    }
    match col.data_type() {
        DataType::UInt8 => conv_num!(UInt8Array),
        DataType::UInt16 => conv_num!(UInt16Array),
        DataType::Int32 => conv_num!(Int32Array),
        DataType::Int64 => conv_num!(Int64Array),
        DataType::Utf8 => {
            let a = col.as_any().downcast_ref::<StringArray>().unwrap();
            Ok((0..a.len())
                .map(|i| {
                    if a.is_null(i) {
                        Quality::Good
                    } else {
                        Quality::parse(a.value(i)).unwrap_or(Quality::Bad)
                    }
                })
                .collect())
        }
        other => Err(Error::InvalidFrame(format!("unsupported quality type {other}"))),
    }
}

/// Raw status codes of a `quality_code` column (spec 076); null is 0. A value outside the
/// `u32` range is refused instead of being truncated to a different status code.
fn quality_codes_from_column(col: &ArrayRef) -> Result<Vec<u32>> {
    let n = col.len();
    macro_rules! conv {
        ($arr:ty) => {{
            let a = col.as_any().downcast_ref::<$arr>().unwrap();
            let mut codes = Vec::with_capacity(n);
            for i in 0..n {
                if a.is_null(i) {
                    codes.push(0);
                    continue;
                }
                let v = a.value(i);
                codes.push(
                    u32::try_from(v)
                        .map_err(|_| Error::InvalidFrame(format!("quality_code out of range: {v}")))?,
                );
            }
            Ok(codes)
        }};
    }
    match col.data_type() {
        DataType::UInt32 => conv!(UInt32Array),
        DataType::UInt64 => conv!(UInt64Array),
        DataType::Int64 => conv!(Int64Array),
        DataType::Int32 => conv!(Int32Array),
        DataType::Int16 => conv!(Int16Array),
        DataType::Int8 => conv!(Int8Array),
        DataType::UInt16 => conv!(UInt16Array),
        DataType::UInt8 => conv!(UInt8Array),
        other => Err(Error::InvalidFrame(format!("unsupported quality_code type {other}"))),
    }
}

/// Mode of positive inter-arrival times, snapped to a nice interval. Requires ≥ 3 samples.
pub fn modal_interval(ts: &[i64]) -> Option<i64> {
    if ts.len() < 3 {
        return None;
    }
    let mut sorted = ts.to_vec();
    sorted.sort_unstable();
    let mut iats: Vec<i64> = crate::time::steps(&sorted).filter(|d| *d > 0).collect();
    if iats.is_empty() {
        return None;
    }
    iats.sort_unstable();
    // Mode with 1 % tolerance bucketing, so jittered sources still yield one interval.
    let mut best = (iats[0], 0usize);
    let mut i = 0;
    while i < iats.len() {
        let anchor = iats[i];
        let tol = (anchor as f64 * 0.01).max(1.0) as i64;
        let mut j = i;
        while j < iats.len() && iats[j] - anchor <= tol {
            j += 1;
        }
        let count = j - i;
        if count > best.1 {
            best = (iats[i + count / 2], count);
        }
        i = j;
    }
    Some(snap_to_nice(best.0))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::time::NS_PER_MIN;

    #[test]
    fn normalization_sorts_and_dedupes() {
        let meta = SeriesMeta::new("t");
        let f = SeriesFrame::with_default_quality(meta, vec![3, 1, 2, 2, 2], vec![3.0, 1.0, 2.0, 2.0, 9.0])
            .unwrap();
        let (n, r) = f.normalized();
        assert_eq!(n.ts, vec![1, 2, 3]);
        assert_eq!(n.values, vec![1.0, 2.0, 3.0]);
        assert!(!r.was_sorted);
        assert_eq!(r.exact_duplicates_removed, 1);
        assert_eq!(r.conflicting_duplicates, 1);
    }

    /// A series already in order without duplicates comes back as it is (the copy path of
    /// spec 050); one equal timestamp is enough to take the general path, with the same
    /// answer as before.
    #[test]
    fn normalization_of_an_ordered_series_is_a_copy() {
        let frame = |ts: Vec<i64>| {
            let n = ts.len();
            let values: Vec<f64> = (0..n).map(|i| if i == 2 { f64::NAN } else { i as f64 }).collect();
            let quality = vec![Quality::Good; n];
            let ingest: Vec<i64> = ts.iter().map(|t| t + 5).collect();
            SeriesFrame::new(SeriesMeta::new("s"), ts, values, quality)
                .unwrap()
                .with_ingest_ts(ingest)
                .unwrap()
        };
        let bits = |f: &SeriesFrame| f.values.iter().map(|v| v.to_bits()).collect::<Vec<_>>();
        let f = frame(vec![10, 20, 30, 40]);
        let (n, r) = f.normalized();
        assert_eq!(
            (&n.ts, bits(&n), &n.quality, &n.ingest_ts, &n.meta),
            (&f.ts, bits(&f), &f.quality, &f.ingest_ts, &f.meta)
        );
        assert_eq!(
            r,
            Normalization { was_sorted: true, exact_duplicates_removed: 0, conflicting_duplicates: 0 }
        );
        for empty_or_one in [frame(vec![]), frame(vec![7])] {
            let (n, r) = empty_or_one.normalized();
            assert_eq!((n.len(), r.was_sorted), (empty_or_one.len(), true));
        }
        // In order but with a repeated timestamp: sorted, and the second sample is dropped.
        let (n, r) = frame(vec![10, 20, 20, 40]).normalized();
        assert_eq!((n.ts, n.ingest_ts), (vec![10, 20, 40], Some(vec![15, 25, 45])));
        assert_eq!((r.was_sorted, r.exact_duplicates_removed + r.conflicting_duplicates), (true, 1));
    }

    #[test]
    fn modal_interval_snaps() {
        let ts: Vec<i64> = (0..100).map(|i| i * NS_PER_MIN + (i % 3) * 200_000_000).collect();
        assert_eq!(modal_interval(&ts), Some(NS_PER_MIN));
    }

    #[test]
    fn arrow_round_trip() {
        let meta = SeriesMeta::new("t");
        let f = SeriesFrame::new(
            meta.clone(),
            vec![1, 2, 3],
            vec![1.0, f64::NAN, 3.0],
            vec![Quality::Good, Quality::Bad, Quality::Estimated],
        )
        .unwrap();
        let b = f.to_record_batch().unwrap();
        let g = SeriesFrame::from_record_batch(meta, &b, "ts", "value", Some("quality")).unwrap();
        assert_eq!(g.ts, f.ts);
        assert!(g.values[1].is_nan());
        assert_eq!(g.quality, f.quality);
    }

    #[test]
    fn quality_code_round_trip() {
        let meta = SeriesMeta::new("t");
        let f = SeriesFrame::with_default_quality(meta.clone(), vec![1, 2, 3], vec![1.0, 2.0, 3.0])
            .unwrap()
            .with_quality_code(vec![0, 0x0096_0000, 0x4090_0000])
            .unwrap();
        let b = f.to_record_batch().unwrap();
        assert_eq!(b.schema().field_with_name("quality_code").unwrap().data_type(), &DataType::UInt32);
        let g = SeriesFrame::from_record_batch(meta.clone(), &b, "ts", "value", Some("quality")).unwrap();
        assert_eq!(g.quality_code, f.quality_code);
        // No column (a batch of another source) and all-zero codes mean no codes at all.
        let plain =
            SeriesFrame::with_default_quality(meta.clone(), vec![1, 2, 3], vec![1.0, 2.0, 3.0]).unwrap();
        let pb = plain.to_record_batch().unwrap();
        assert!(pb.schema().field_with_name("quality_code").is_err());
        assert_eq!(
            SeriesFrame::from_record_batch(meta.clone(), &pb, "ts", "value", Some("quality"))
                .unwrap()
                .quality_code,
            None
        );
        let zeros = plain.clone().with_quality_code(vec![0; 3]).unwrap();
        let zb = zeros.to_record_batch().unwrap();
        assert_eq!(
            SeriesFrame::from_record_batch(meta, &zb, "ts", "value", Some("quality")).unwrap().quality_code,
            None
        );
        // Normalizing keeps the codes with their rows; a differing code is not an exact duplicate.
        let shuffled =
            SeriesFrame::with_default_quality(SeriesMeta::new("t"), vec![3, 1, 2], vec![3.0, 1.0, 2.0])
                .unwrap()
                .with_quality_code(vec![0x4090_0000, 0, 0x0096_0000])
                .unwrap();
        let (n, _) = shuffled.normalized();
        assert_eq!(n.quality_code, Some(vec![0, 0x0096_0000, 0x4090_0000]));
        let dup = SeriesFrame::with_default_quality(SeriesMeta::new("t"), vec![1, 1], vec![2.0, 2.0])
            .unwrap()
            .with_quality_code(vec![0x0096_0000, 0x0030_0000])
            .unwrap();
        let (n, r) = dup.normalized();
        assert_eq!((n.len(), r.exact_duplicates_removed, r.conflicting_duplicates), (1, 0, 1));
        assert_eq!(n.quality_code, Some(vec![0x0096_0000]));
        assert!(SeriesFrame::with_default_quality(SeriesMeta::new("t"), vec![1], vec![1.0])
            .unwrap()
            .with_quality_code(vec![])
            .is_err());
        // Signed columns of any width are accepted (Int16 here; an empty Int8 column too).
        let int16 = RecordBatch::try_new(
            Arc::new(Schema::new(vec![
                Field::new("ts", DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())), false),
                Field::new("value", DataType::Float64, true),
                Field::new("quality_code", DataType::Int16, false),
            ])),
            vec![
                Arc::new(TimestampNanosecondArray::from(vec![1i64]).with_timezone("UTC")),
                Arc::new(Float64Array::from(vec![Some(1.0)])),
                Arc::new(Int16Array::from(vec![512i16])),
            ],
        )
        .unwrap();
        let g = SeriesFrame::from_record_batch(SeriesMeta::new("t"), &int16, "ts", "value", None).unwrap();
        assert_eq!(g.quality_code, Some(vec![512]));
        let int8 = RecordBatch::try_new(
            Arc::new(Schema::new(vec![
                Field::new("ts", DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())), false),
                Field::new("value", DataType::Float64, true),
                Field::new("quality_code", DataType::Int8, false),
            ])),
            vec![
                Arc::new(TimestampNanosecondArray::from(vec![1i64]).with_timezone("UTC")),
                Arc::new(Float64Array::from(vec![Some(1.0)])),
                Arc::new(Int8Array::from(vec![0i8])),
            ],
        )
        .unwrap();
        let g = SeriesFrame::from_record_batch(SeriesMeta::new("t"), &int8, "ts", "value", None).unwrap();
        assert_eq!(g.quality_code, None);
    }

    #[test]
    fn a_configured_column_named_quality_code_is_not_raw_codes() {
        // A CSV whose quality column is named `quality_code` (string) must still load (spec 076).
        let batch = RecordBatch::try_new(
            Arc::new(Schema::new(vec![
                Field::new("ts", DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())), false),
                Field::new("value", DataType::Float64, true),
                Field::new("quality_code", DataType::Utf8, true),
            ])),
            vec![
                Arc::new(TimestampNanosecondArray::from(vec![1i64]).with_timezone("UTC")),
                Arc::new(Float64Array::from(vec![Some(1.0)])),
                Arc::new(StringArray::from(vec![Some("bad")])),
            ],
        )
        .unwrap();
        let g = SeriesFrame::from_record_batch_ext(
            SeriesMeta::new("t"),
            &batch,
            "ts",
            "value",
            Some("quality_code"),
            None,
        )
        .unwrap();
        assert_eq!(g.quality, vec![Quality::Bad]);
        assert_eq!(g.quality_code, None);
    }

    #[test]
    fn quality_code_out_of_range_is_refused() {
        let batch = |arr: ArrayRef| {
            RecordBatch::try_new(
                Arc::new(Schema::new(vec![
                    Field::new("ts", DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())), false),
                    Field::new("value", DataType::Float64, true),
                    Field::new("quality_code", arr.data_type().clone(), false),
                ])),
                vec![
                    Arc::new(TimestampNanosecondArray::from(vec![1i64, 2]).with_timezone("UTC")),
                    Arc::new(Float64Array::from(vec![Some(1.0), Some(2.0)])),
                    arr,
                ],
            )
            .unwrap()
        };
        for arr in [
            Arc::new(UInt64Array::from(vec![0x1_0096_0000u64, 1])) as ArrayRef,
            Arc::new(Int64Array::from(vec![-1i64, 1])) as ArrayRef,
            Arc::new(Int32Array::from(vec![-5i32, 1])) as ArrayRef,
        ] {
            let b = batch(arr);
            let err = SeriesFrame::from_record_batch(SeriesMeta::new("t"), &b, "ts", "value", None)
                .expect_err("an out-of-range quality_code must be refused");
            assert!(matches!(err, Error::InvalidFrame(ref m) if m.contains("out of range")), "{err}");
        }
        // The top of the u32 range is still a valid status code.
        let ok = batch(Arc::new(UInt64Array::from(vec![u32::MAX as u64, 0])) as ArrayRef);
        let f = SeriesFrame::from_record_batch(SeriesMeta::new("t"), &ok, "ts", "value", None).unwrap();
        assert_eq!(f.quality_code, Some(vec![u32::MAX, 0]));
    }

    #[test]
    fn location_is_both_or_neither_and_in_range() {
        let meta = |lat: Option<f64>, lon: Option<f64>| SeriesMeta {
            latitude: lat,
            longitude: lon,
            ..SeriesMeta::new("pv")
        };
        assert_eq!(meta(None, None).location(), None);
        assert_eq!(meta(Some(48.1), Some(11.6)).location(), Some((48.1, 11.6)));
        assert_eq!(meta(Some(-90.0), Some(180.0)).location(), Some((-90.0, 180.0)));
        for (lat, lon, message) in [
            (Some(48.1), None, "latitude without longitude"),
            (None, Some(11.6), "longitude without latitude"),
            (Some(90.5), Some(0.0), "latitude must be within"),
            (Some(0.0), Some(-181.0), "longitude must be within"),
            (Some(f64::NAN), Some(0.0), "latitude must be within"),
            (Some(0.0), Some(f64::INFINITY), "longitude must be within"),
        ] {
            let m = meta(lat, lon);
            assert_eq!(m.location(), None);
            let err = SeriesFrame::with_default_quality(m, vec![1], vec![1.0]).unwrap_err();
            assert!(matches!(err, Error::InvalidFrame(_)) && err.to_string().contains(message), "{err}");
        }
        // The keys read from JSON and default to none.
        let m: SeriesMeta =
            serde_json::from_str(r#"{"id": "pv", "latitude": 48.1, "longitude": 11.6}"#).unwrap();
        assert_eq!(m.location(), Some((48.1, 11.6)));
        assert_eq!(serde_json::from_str::<SeriesMeta>(r#"{"id": "pv"}"#).unwrap().location(), None);
        // So does the irradiance component, as a lower-case word.
        assert_eq!(m.irradiance_component, None);
        for (word, component) in [
            ("ghi", IrradianceComponent::Ghi),
            ("dni", IrradianceComponent::Dni),
            ("dhi", IrradianceComponent::Dhi),
            ("poa", IrradianceComponent::Poa),
        ] {
            let json = format!(r#"{{"id": "pv", "irradiance_component": "{word}"}}"#);
            let m: SeriesMeta = serde_json::from_str(&json).unwrap();
            assert_eq!(m.irradiance_component, Some(component));
            assert_eq!(serde_json::to_value(&m).unwrap()["irradiance_component"], word);
        }
        assert!(
            serde_json::from_str::<SeriesMeta>(r#"{"id": "pv", "irradiance_component": "tilted"}"#).is_err()
        );
    }

    #[test]
    fn capacity_is_a_number_above_0() {
        let meta = |capacity: Option<f64>| SeriesMeta { ac_capacity: capacity, ..SeriesMeta::new("pv") };
        assert_eq!(meta(None).capacity(), None);
        assert!(meta(None).validate().is_ok());
        assert_eq!(meta(Some(100.0)).capacity(), Some(100.0));
        assert_eq!(meta(Some(1e-9)).capacity(), Some(1e-9));
        for bad in [0.0, -5.0, f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let m = meta(Some(bad));
            assert_eq!(m.capacity(), None, "{bad}");
            let err = SeriesFrame::with_default_quality(m, vec![1], vec![1.0]).unwrap_err();
            assert!(
                matches!(err, Error::InvalidFrame(_))
                    && err.to_string().contains("ac_capacity must be a number above 0"),
                "{err}"
            );
        }
        // A capacity that is refused does not take the location with it, and the other way round.
        let mut m = meta(Some(-1.0));
        (m.latitude, m.longitude) = (Some(48.1), Some(11.6));
        assert_eq!(m.location(), Some((48.1, 11.6)));
        let mut m = meta(Some(80.0));
        m.latitude = Some(48.1);
        assert_eq!((m.location(), m.capacity()), (None, Some(80.0)));
        assert!(m.validate().is_err());
        // The key reads from JSON, defaults to none and is written back.
        let m: SeriesMeta = serde_json::from_str(r#"{"id": "pv", "ac_capacity": 250}"#).unwrap();
        assert_eq!(m.capacity(), Some(250.0));
        assert_eq!(serde_json::to_value(&m).unwrap()["ac_capacity"], 250.0);
        assert_eq!(serde_json::from_str::<SeriesMeta>(r#"{"id": "pv"}"#).unwrap().ac_capacity, None);
        assert!(serde_json::from_str::<SeriesMeta>(r#"{"id": "pv", "ac_capacity": "big"}"#).is_err());
    }

    #[test]
    fn compression_is_validated_and_only_counts_when_it_compresses() {
        let meta = |exc_dev: Option<f64>, comp_dev: Option<f64>, comp_max_ns: Option<i64>| SeriesMeta {
            compression: Some(Compression { exc_dev, comp_dev, comp_max_ns }),
            ..SeriesMeta::new("p")
        };
        // Refused: a value that is not finite, a negative deviation, a CompMax not above 0.
        for (bad, field) in [
            (meta(Some(f64::NAN), None, None), "exc_dev"),
            (meta(Some(f64::INFINITY), None, None), "exc_dev"),
            (meta(Some(-0.1), None, None), "exc_dev"),
            (meta(None, Some(f64::NAN), None), "comp_dev"),
            (meta(None, Some(f64::NEG_INFINITY), None), "comp_dev"),
            (meta(None, Some(-1e-9), None), "comp_dev"),
            (meta(None, Some(0.2), Some(0)), "comp_max_ns"),
            (meta(None, Some(0.2), Some(-1)), "comp_max_ns"),
            (meta(None, None, Some(i64::MIN)), "comp_max_ns"),
        ] {
            let message = bad.validate().unwrap_err().to_string();
            assert!(message.contains("series p") && message.contains(field), "{message}");
            assert!(bad.compression().is_none());
            assert!(SeriesFrame::with_default_quality(bad, vec![0], vec![1.0]).is_err());
        }
        // Accepted, and compressing when a deviation is above 0.
        let pi = meta(Some(0.1), Some(0.2), Some(28_800_000_000_000));
        pi.validate().unwrap();
        let c = pi.compression().unwrap();
        assert_eq!((c.dead_band(), c.swinging_door()), (Some(0.2), Some(0.2)));
        let interface_only = meta(Some(0.5), Some(0.0), None);
        let c = interface_only.compression().unwrap();
        assert_eq!((c.dead_band(), c.swinging_door()), (Some(0.5), None));
        assert_eq!(meta(Some(0.5), Some(0.2), None).compression().unwrap().dead_band(), Some(0.5));
        // Accepted, but no compression: nothing set, zero dead bands, CompMax alone.
        for idle in [meta(None, None, None), meta(Some(0.0), Some(0.0), None), meta(None, None, Some(1))] {
            idle.validate().unwrap();
            assert!(idle.compression.is_some() && idle.compression().is_none());
        }
        assert!(SeriesMeta::new("p").compression().is_none());
        // JSON: absent by default, the three keys optional, unknown shapes refused.
        let parsed: SeriesMeta = serde_json::from_str(
            r#"{"id":"p","compression":{"exc_dev":0.1,"comp_dev":0.2,"comp_max_ns":28800000000000}}"#,
        )
        .unwrap();
        assert_eq!(parsed, pi);
        let parsed: SeriesMeta =
            serde_json::from_str(r#"{"id":"p","compression":{"comp_dev":0.2}}"#).unwrap();
        assert_eq!(parsed, meta(None, Some(0.2), None));
        assert_eq!(serde_json::from_str::<SeriesMeta>(r#"{"id":"p"}"#).unwrap().compression, None);
        assert!(
            serde_json::from_str::<SeriesMeta>(r#"{"id":"p","compression":{"comp_dev":"wide"}}"#).is_err()
        );
    }

    #[test]
    fn unit_inference() {
        let mut m = SeriesMeta::new("x");
        m.unit = Some("%".into());
        assert_eq!(m.physical_limits(), (Some(0.0), Some(100.0)));
        m.unit = Some("m3/h".into());
        assert!(m.is_non_negative());
        m.non_negative = Some(false);
        assert!(!m.is_non_negative());
    }
}
