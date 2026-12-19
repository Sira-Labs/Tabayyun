//! Small duration helpers. All timestamps in the core are `i64` nanoseconds since the Unix
//! epoch (UTC). Durations are `i64` nanoseconds too, which keeps arithmetic branch-free.

pub const NS_PER_SEC: i64 = 1_000_000_000;
pub const NS_PER_MIN: i64 = 60 * NS_PER_SEC;
pub const NS_PER_HOUR: i64 = 60 * NS_PER_MIN;
pub const NS_PER_DAY: i64 = 24 * NS_PER_HOUR;

/// Unit of epoch-integer timestamps (ADR-0014, spec 017).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TsUnit {
    S,
    Ms,
    Us,
    Ns,
}

impl TsUnit {
    /// Short name as used in files and APIs: `s`, `ms`, `us` or `ns`.
    pub fn as_str(self) -> &'static str {
        match self {
            TsUnit::S => "s",
            TsUnit::Ms => "ms",
            TsUnit::Us => "us",
            TsUnit::Ns => "ns",
        }
    }

    /// Long name for messages.
    pub fn name(self) -> &'static str {
        match self {
            TsUnit::S => "seconds",
            TsUnit::Ms => "milliseconds",
            TsUnit::Us => "microseconds",
            TsUnit::Ns => "nanoseconds",
        }
    }

    /// Nanoseconds per unit.
    pub fn ns(self) -> i64 {
        match self {
            TsUnit::S => NS_PER_SEC,
            TsUnit::Ms => 1_000_000,
            TsUnit::Us => 1_000,
            TsUnit::Ns => 1,
        }
    }

    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "s" => Some(TsUnit::S),
            "ms" => Some(TsUnit::Ms),
            "us" => Some(TsUnit::Us),
            "ns" => Some(TsUnit::Ns),
            _ => None,
        }
    }
}

/// The end of time as a range end. Ranges are half-open `[start, end)` everywhere, but no
/// instant follows `i64::MAX`, so an end there can only mean "no end": `[start, END_OF_TIME)`
/// includes `i64::MAX` itself. The cache's range checks go through [`before_end`] (issue #42).
pub const END_OF_TIME: i64 = i64::MAX;

/// Whether `t` lies before the half-open range end `end`; an end at [`END_OF_TIME`] has none.
pub fn before_end(t: i64, end: i64) -> bool {
    t < end || end == END_OF_TIME
}

/// Differences between consecutive timestamps. Timestamps are any `i64` (typed Arrow columns
/// are not range-checked), so differences saturate at the `i64` limits instead of overflowing.
pub fn steps(ts: &[i64]) -> impl Iterator<Item = i64> + '_ {
    ts.windows(2).map(|w| w[1].saturating_sub(w[0]))
}

/// Epoch-integer instants must fall in `[1971-01-01, 2200-01-01)` UTC (ADR-0014): a date in
/// 1970 or centuries ahead means the unit is wrong. Older data is read as text.
pub const PLAUSIBLE_RANGE_NS: (i64, i64) = (31_536_000 * NS_PER_SEC, 7_258_118_400 * NS_PER_SEC);

/// Unit of an epoch-integer column from the median of its absolute values, with ADR-0014's
/// thresholds as half-open ranges: below 1e11 seconds, below 1e14 milliseconds, below 1e17
/// microseconds, else nanoseconds. The API's `infer_epoch_unit` uses the same table
/// (`tests/data/epoch_cases.json`).
pub fn infer_epoch_unit(median_abs: i64) -> TsUnit {
    match median_abs {
        x if x < 100_000_000_000 => TsUnit::S,
        x if x < 100_000_000_000_000 => TsUnit::Ms,
        x if x < 100_000_000_000_000_000 => TsUnit::Us,
        _ => TsUnit::Ns,
    }
}

/// `value` read in `unit` as ns since the epoch; `None` when it overflows or falls outside
/// [`PLAUSIBLE_RANGE_NS`].
pub fn epoch_to_ns(value: i64, unit: TsUnit) -> Option<i64> {
    value.checked_mul(unit.ns()).filter(|ns| (PLAUSIBLE_RANGE_NS.0..PLAUSIBLE_RANGE_NS.1).contains(ns))
}

/// An epoch-integer value that does not convert to a plausible instant.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EpochError {
    /// Zero-based position in the column.
    pub index: usize,
    pub value: i64,
    pub unit: TsUnit,
}

impl std::fmt::Display for EpochError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} read as {} is not between 1971-01-01 and 2199-12-31", self.value, self.unit.name())
    }
}

impl std::error::Error for EpochError {}

/// Convert a whole epoch-integer column with one unit: the declared one, else the unit of
/// its median absolute value. Every value must convert (see [`epoch_to_ns`]); the first
/// that does not is the error. An empty column reads as nanoseconds, as the API's does.
pub fn resolve_epoch_column(values: &[i64], unit: Option<TsUnit>) -> Result<(Vec<i64>, TsUnit), EpochError> {
    let unit = unit.unwrap_or_else(|| {
        if values.is_empty() {
            return TsUnit::Ns;
        }
        let mut abs: Vec<u64> = values.iter().map(|v| v.unsigned_abs()).collect();
        let mid = (abs.len() - 1) / 2;
        let (_, median, _) = abs.select_nth_unstable(mid);
        infer_epoch_unit(i64::try_from(*median).unwrap_or(i64::MAX))
    });
    let ns = values
        .iter()
        .enumerate()
        .map(|(index, &value)| epoch_to_ns(value, unit).ok_or(EpochError { index, value, unit }))
        .collect::<Result<Vec<i64>, EpochError>>()?;
    Ok((ns, unit))
}

/// "Nice" sampling intervals that a mode of inter-arrival times is snapped to when it is
/// within 5 %. Anything else is kept verbatim.
pub const NICE_INTERVALS_NS: &[i64] = &[
    NS_PER_SEC / 10,
    NS_PER_SEC / 2,
    NS_PER_SEC,
    2 * NS_PER_SEC,
    5 * NS_PER_SEC,
    10 * NS_PER_SEC,
    15 * NS_PER_SEC,
    30 * NS_PER_SEC,
    NS_PER_MIN,
    2 * NS_PER_MIN,
    5 * NS_PER_MIN,
    10 * NS_PER_MIN,
    15 * NS_PER_MIN,
    30 * NS_PER_MIN,
    NS_PER_HOUR,
    2 * NS_PER_HOUR,
    6 * NS_PER_HOUR,
    12 * NS_PER_HOUR,
    NS_PER_DAY,
];

/// Snap `interval_ns` to the closest nice interval if within 5 %, else return it unchanged.
pub fn snap_to_nice(interval_ns: i64) -> i64 {
    if interval_ns <= 0 {
        return interval_ns;
    }
    let mut best = interval_ns;
    let mut best_rel = f64::INFINITY;
    for &nice in NICE_INTERVALS_NS {
        let rel = ((nice - interval_ns).abs() as f64) / (interval_ns as f64);
        if rel < best_rel {
            best_rel = rel;
            best = nice;
        }
    }
    if best_rel <= 0.05 {
        best
    } else {
        interval_ns
    }
}

/// Parse a human duration such as `5m`, `90s`, `2h`, `1d`, `250ms` into nanoseconds.
pub fn parse_duration(s: &str) -> Option<i64> {
    let s = s.trim();
    let split = s.find(|c: char| !c.is_ascii_digit() && c != '.')?;
    let (num, unit) = s.split_at(split);
    let n: f64 = num.parse().ok()?;
    let mult = match unit.trim() {
        "ns" => 1.0,
        "us" | "µs" => 1e3,
        "ms" => 1e6,
        "s" => NS_PER_SEC as f64,
        "m" | "min" => NS_PER_MIN as f64,
        "h" => NS_PER_HOUR as f64,
        "d" => NS_PER_DAY as f64,
        _ => return None,
    };
    Some((n * mult).round() as i64)
}

/// Render nanoseconds as a compact human duration, e.g. `1h30m`, `45s`, `250ms`.
pub fn format_duration(ns: i64) -> String {
    let neg = ns < 0;
    let mut rem = ns.abs();
    let mut parts = Vec::new();
    for (unit, size) in [("d", NS_PER_DAY), ("h", NS_PER_HOUR), ("m", NS_PER_MIN), ("s", NS_PER_SEC)] {
        if rem >= size {
            parts.push(format!("{}{}", rem / size, unit));
            rem %= size;
        }
        if parts.len() == 2 {
            break;
        }
    }
    if parts.is_empty() {
        if rem >= 1_000_000 {
            parts.push(format!("{}ms", rem / 1_000_000));
        } else {
            parts.push(format!("{}ns", rem));
        }
    }
    let s = parts.join("");
    if neg {
        format!("-{s}")
    } else {
        s
    }
}

/// The civil date (year, month, day) of a count of days since 1970-01-01 (proleptic
/// Gregorian, 400-year eras from 0000-03-01).
pub fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month as u32, day as u32)
}

/// Days since 1970-01-01 of a civil date (the inverse of [`civil_from_days`]).
pub fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let m = i64::from(month);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + i64::from(day) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Whether `year` has a 29 February.
pub fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

/// The same time of day `years` calendar years before `ts` (UTC): the same date and time,
/// where 29 February in a year without one becomes 28 February. None when the result lies
/// outside the range of an `i64` count of nanoseconds.
pub fn years_before(ts: i64, years: u32) -> Option<i64> {
    let days = ts.div_euclid(NS_PER_DAY);
    let time_of_day = ts.rem_euclid(NS_PER_DAY);
    let (year, month, day) = civil_from_days(days);
    let year = year.checked_sub(i64::from(years))?;
    let day = if month == 2 && day == 29 && !is_leap_year(year) { 28 } else { day };
    let earlier =
        i128::from(days_from_civil(year, month, day)) * i128::from(NS_PER_DAY) + i128::from(time_of_day);
    i64::try_from(earlier).ok()
}

/// The same time of day `years` calendar years after `ts` (UTC); the right inverse of
/// [`years_before`] (29 February becomes 28 February in a year without one). None when the
/// result lies outside the range of an `i64` count of nanoseconds.
pub fn years_after(ts: i64, years: u32) -> Option<i64> {
    let days = ts.div_euclid(NS_PER_DAY);
    let time_of_day = ts.rem_euclid(NS_PER_DAY);
    let (year, month, day) = civil_from_days(days);
    let year = year.checked_add(i64::from(years))?;
    let day = if month == 2 && day == 29 && !is_leap_year(year) { 28 } else { day };
    let later =
        i128::from(days_from_civil(year, month, day)) * i128::from(NS_PER_DAY) + i128::from(time_of_day);
    i64::try_from(later).ok()
}

/// An instant as UTC text for a summary: `2024-01-03` at midnight, else `2024-01-03 06:30Z`
/// (seconds are dropped).
pub fn format_utc(ns: i64) -> String {
    let days = ns.div_euclid(NS_PER_DAY);
    let minutes = ns.rem_euclid(NS_PER_DAY) / NS_PER_MIN;
    let (year, month, day) = civil_from_days(days);
    if minutes == 0 {
        format!("{year:04}-{month:02}-{day:02}")
    } else {
        format!("{year:04}-{month:02}-{day:02} {:02}:{:02}Z", minutes / 60, minutes % 60)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn formats_instants_as_utc_text() {
        assert_eq!(format_utc(0), "1970-01-01");
        assert_eq!(format_utc(1_704_067_200 * NS_PER_SEC), "2024-01-01");
        assert_eq!(format_utc(1_709_188_200 * NS_PER_SEC), "2024-02-29 06:30Z");
        assert_eq!(format_utc(1_735_689_599 * NS_PER_SEC), "2024-12-31 23:59Z");
        assert_eq!(format_utc(-NS_PER_DAY), "1969-12-31");
    }

    #[test]
    fn civil_dates_round_trip_and_years_go_back_calendar_years() {
        for days in [0i64, 1, 59, 365, 19_723, -1, -365, 2_932_896, -719_162] {
            let (y, m, d) = civil_from_days(days);
            assert_eq!(days_from_civil(y, m, d), days, "{days}");
        }
        assert_eq!(civil_from_days(19_723), (2024, 1, 1));
        assert_eq!(civil_from_days(19_782), (2024, 2, 29));
        let t = 1_709_188_200 * NS_PER_SEC; // 2024-02-29 06:30Z
        assert_eq!(format_utc(years_before(t, 1).unwrap()), "2023-02-28 06:30Z");
        assert_eq!(format_utc(years_before(t, 4).unwrap()), "2020-02-29 06:30Z");
        let t = 1_704_067_200 * NS_PER_SEC; // 2024-01-01
        assert_eq!(format_utc(years_before(t, 1).unwrap()), "2023-01-01");
        assert_eq!(format_utc(years_after(t, 1).unwrap()), "2025-01-01");
        let leap = 1_709_188_200 * NS_PER_SEC; // 2024-02-29 06:30Z
        assert_eq!(format_utc(years_after(leap, 1).unwrap()), "2025-02-28 06:30Z");
        assert_eq!(years_before(years_after(leap, 4).unwrap(), 4), Some(leap));
        assert!(is_leap_year(2024) && !is_leap_year(2100) && is_leap_year(2000));
    }

    #[test]
    fn range_ends_are_exclusive_except_end_of_time() {
        assert!(before_end(9, 10) && !before_end(10, 10) && !before_end(11, 10));
        assert!(!before_end(i64::MAX, i64::MAX - 1));
        assert!(before_end(i64::MAX, END_OF_TIME) && before_end(i64::MIN, END_OF_TIME));
    }

    /// The table shared with `api/tests/test_ts_unit.py`.
    fn cases() -> serde_json::Value {
        serde_json::from_str(include_str!("../tests/data/epoch_cases.json")).unwrap()
    }

    #[test]
    fn infer_thresholds() {
        for c in cases()["infer"].as_array().unwrap() {
            let m = c["median_abs"].as_i64().unwrap();
            assert_eq!(infer_epoch_unit(m).as_str(), c["unit"], "median {m}");
        }
    }

    #[test]
    fn range_check() {
        for c in cases()["convert"].as_array().unwrap() {
            let (v, unit) =
                (c["value"].as_i64().unwrap(), TsUnit::parse(c["unit"].as_str().unwrap()).unwrap());
            assert_eq!(epoch_to_ns(v, unit), c["ns"].as_i64(), "{v} {unit:?}");
        }
    }

    #[test]
    fn column_takes_one_unit_from_its_median() {
        // Mostly seconds with one millisecond value: the column is seconds, and the stray
        // value is the error, not silently read as milliseconds.
        let col = [1_700_000_000, 1_700_000_060, 1_700_000_120_000, 1_700_000_180];
        let err = resolve_epoch_column(&col, None).unwrap_err();
        assert_eq!(err, EpochError { index: 2, value: 1_700_000_120_000, unit: TsUnit::S });
        assert!(err.to_string().contains("read as seconds"), "{err}");
        let (ns, unit) = resolve_epoch_column(&col[..2], None).unwrap();
        assert_eq!((ns, unit), (vec![1_700_000_000_000_000_000, 1_700_000_060_000_000_000], TsUnit::S));
        // A declared unit wins over the median.
        assert_eq!(resolve_epoch_column(&[1_700_000_000_000], Some(TsUnit::Ms)).unwrap().1, TsUnit::Ms);
        assert_eq!(resolve_epoch_column(&[], None).unwrap(), (vec![], TsUnit::Ns));
        // i64::MIN has no positive twin; the median still works.
        assert!(resolve_epoch_column(&[i64::MIN], None).is_err());
    }

    #[test]
    fn parses_and_formats() {
        assert_eq!(parse_duration("5m"), Some(5 * NS_PER_MIN));
        assert_eq!(parse_duration("1.5h"), Some(90 * NS_PER_MIN));
        assert_eq!(parse_duration("250ms"), Some(250_000_000));
        assert_eq!(parse_duration("x"), None);
        assert_eq!(format_duration(90 * NS_PER_MIN), "1h30m");
        assert_eq!(format_duration(45 * NS_PER_SEC), "45s");
    }

    #[test]
    fn snaps_close_intervals_only() {
        assert_eq!(snap_to_nice(59_900_000_000), NS_PER_MIN);
        assert_eq!(snap_to_nice(7 * NS_PER_SEC), 7 * NS_PER_SEC);
    }
}
