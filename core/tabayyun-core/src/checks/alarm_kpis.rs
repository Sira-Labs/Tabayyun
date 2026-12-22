//! `tby.alarm_kpis` — the EEMUA 191 / ISA-18.2 alarm KPIs on an alarm group (catalogue #41,
//! spec 082, ADR-0032).
//!
//! An `alarm` group names the alarm state series of one operator area: each member is one
//! alarm point, its usable samples the state (`0` = normal, above `active_above` = active,
//! default 0.5). On the aligned grid of the members (spec 008) a bin is active, inactive or
//! unknown (no usable sample); an **activation** is an active bin whose previous bin is not
//! known to be active, so a state series that starts while an alarm is up counts it once.
//!
//! Three rules, each its own finding with `rule` in the evidence:
//!
//! - `flood`: more than `flood_count` (10) activations of any members within any
//!   `flood_window` (10m) — the research 05 §7 alarm flood. Marked activations closer than
//!   `flood_window` merge into one episode, reported on the member with the most of them.
//! - `chattering`: `chatter_repeats` (3) or more activations of one member, each within
//!   `chatter_interval` (1m) of the previous one (every gap, not the whole span).
//! - `stale`: one member active without a break for longer than `stale_after` (24h).
//!
//! A member without an active or unknown bin between two runs breaks them: the rules never
//! bridge missing data (an unknown bin breaks a stale run and a run of chatter gaps).

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{in_group, member_name as name, with_group_params, CrossCheck, GroupKind, SeriesGroup};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "tby.alarm_kpis";
/// Why the check did not run: the aligned grid would need more than `align::MAX_CELLS`.
pub const TOO_MANY_CELLS: &str = "the aligned grid would need too many cells";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct AlarmKpis {
    /// A usable sample above this value is an active alarm.
    pub active_above: f64,
    /// More than this many activations within `flood_window` is an alarm flood.
    pub flood_count: usize,
    /// Length of the sliding window an alarm flood is counted in.
    pub flood_window: String,
    /// Activations of one member that make it a chattering alarm ...
    pub chatter_repeats: usize,
    /// ... each within this interval of the previous one.
    pub chatter_interval: String,
    /// An alarm active without a break for longer than this is stale.
    pub stale_after: String,
    /// Alignment grid: `auto` (coarsest expected interval) or a duration.
    pub grid: String,
    pub severity: Severity,
}

impl Default for AlarmKpis {
    fn default() -> Self {
        Self {
            active_above: 0.5,
            flood_count: 10,
            flood_window: "10m".into(),
            chatter_repeats: 3,
            chatter_interval: "1m".into(),
            stale_after: "24h".into(),
            grid: "auto".into(),
            severity: Severity::Medium,
        }
    }
}

impl AlarmKpis {
    pub(crate) fn validate(&self) -> Result<()> {
        if !self.active_above.is_finite() {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "active_above must be a finite number".into(),
            });
        }
        if self.flood_count == 0 {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "flood_count must be at least 1".into(),
            });
        }
        if self.chatter_repeats < 2 {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "chatter_repeats must be at least 2".into(),
            });
        }
        for (param, value) in [
            ("flood_window", &self.flood_window),
            ("chatter_interval", &self.chatter_interval),
            ("stale_after", &self.stale_after),
        ] {
            if duration_param(ID, param, value)? <= 0 {
                return Err(Error::InvalidParams {
                    check: ID.into(),
                    reason: format!("{param} must be positive"),
                });
            }
        }
        if self.grid != "auto" && duration_param(ID, "grid", &self.grid)? <= 0 {
            return Err(Error::InvalidParams { check: ID.into(), reason: "grid must be positive".into() });
        }
        Ok(())
    }
}

/// One member's state on the aligned grid: `Some(true)` active, `Some(false)` inactive,
/// `None` unknown (no usable sample in the bin).
type State = Vec<Option<bool>>;

impl CrossCheck for AlarmKpis {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Plausibility
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Alarm]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        p.validate().map_err(in_group(group))?;
        let flood_window = duration_param(ID, "flood_window", &p.flood_window)?;
        let chatter_interval = duration_param(ID, "chatter_interval", &p.chatter_interval)?;
        let stale_after = duration_param(ID, "stale_after", &p.stale_after)?;
        let grid = if p.grid == "auto" { None } else { Some(duration_param(ID, "grid", &p.grid)?) };

        let mut out = CheckOutput::default();
        let aligned = align(frames, grid);
        let m = frames.len();
        if m < 2 || group.members.len() != m {
            return Ok(out);
        }
        if aligned.is_empty() {
            // No bins: either no grid can be chosen (no expected interval and fewer than
            // three timestamps) or the cap of `align` was hit for a grid that was chosen.
            if aligned.grid_ns == 0 {
                out.skipped.push((ID.into(), "expected_interval_ns".into()));
            } else if frames.iter().any(|f| !f.ts.is_empty()) {
                out.skipped.push((ID.into(), TOO_MANY_CELLS.into()));
            }
            return Ok(out);
        }
        let grid_ns = aligned.grid_ns;
        let n = aligned.len();
        let target = |j: usize| frames[j].meta.id.as_str();

        let states: Vec<State> = aligned
            .columns
            .iter()
            .map(|col| {
                col.iter().map(|&v| if v.is_finite() { Some(v > p.active_above) } else { None }).collect()
            })
            .collect();

        // Activations per member, as (bin index, timestamp); across all members sorted by
        // time for the flood rule.
        let mut events: Vec<(i64, usize)> = Vec::new();
        for (j, state) in states.iter().enumerate() {
            for i in 0..n {
                if state[i] == Some(true) && (i == 0 || state[i - 1] != Some(true)) {
                    events.push((aligned.ts[i], j));
                }
            }
        }
        events.sort_by_key(|&(ts, j)| (ts, j));

        // Metrics: activations of the day across the group, on the first member.
        let mut days: BTreeMap<i64, f64> = BTreeMap::new();
        for &(ts, _) in &events {
            *days.entry(ts.div_euclid(NS_PER_DAY).saturating_mul(NS_PER_DAY)).or_insert(0.0) += 1.0;
        }
        for (start, count) in days {
            out.metrics.push(Metric {
                check_id: ID.into(),
                series_id: target(0).to_string(),
                name: format!("alarm_count:{}", group.id),
                ts: start,
                value: count,
            });
        }

        // --- flood: mark every activation that lies in a window with too many of them.
        // The right boundary only moves forward: the events are sorted, so the window end
        // grows with `a` and each activation is visited O(1) times overall. Qualifying
        // windows are recorded as ranges in a difference array so the marking itself stays
        // O(events): writing the whole window per qualifying `a` would be O(events × window)
        // on a chattering flood.
        let mut diff = vec![0i64; events.len() + 1];
        let mut b = 0;
        for a in 0..events.len() {
            let end = events[a].0.saturating_add(flood_window);
            if b < a {
                b = a;
            }
            while b < events.len() && events[b].0 < end {
                b += 1;
            }
            if b - a > p.flood_count {
                diff[a] += 1;
                diff[b] -= 1;
            }
        }
        let mut marked = vec![false; events.len()];
        let mut open = 0i64;
        for (i, m) in marked.iter_mut().enumerate() {
            open += diff[i];
            *m = open > 0;
        }
        let mut a = 0;
        while a < events.len() {
            if !marked[a] {
                a += 1;
                continue;
            }
            let s = a;
            while a + 1 < events.len()
                && marked[a + 1]
                && events[a + 1].0.saturating_sub(events[a].0) < flood_window
            {
                a += 1;
            }
            let ep = &events[s..=a];
            let window = crate::finding::Window::new(ep[0].0, ep[ep.len() - 1].0.saturating_add(grid_ns));
            let mut per_member: BTreeMap<usize, usize> = BTreeMap::new();
            for &(_, j) in ep {
                *per_member.entry(j).or_insert(0) += 1;
            }
            let (lead, _) = per_member
                .iter()
                .max_by_key(|(&j, &c)| (c, std::cmp::Reverse(j)))
                .map(|(&j, &c)| (j, c))
                .unwrap_or((0, 0));
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "rule": "flood",
                    "alarms": ep.len(),
                    "series": per_member.len(),
                    "flood_count": p.flood_count,
                    "flood_window_ns": flood_window,
                    "duration_ns": window.duration(),
                    "lead": target(lead),
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            let summary = format!(
                "Alarm flood: {} alarms of {} series within {} (limit {} in {})",
                ep.len(),
                per_member.len(),
                format_duration(window.duration()),
                p.flood_count,
                format_duration(flood_window),
            );
            out.findings.push(Finding::new(
                ID,
                target(lead),
                Dimension::Plausibility,
                p.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::Value::Object(evidence),
            ));
            a += 1;
        }

        // --- chattering and stale: per member.
        for (j, state) in states.iter().enumerate() {
            // Activations with their segment: an unknown bin breaks the sequence of chatter
            // gaps, so two activations on either side of one are never joined.
            let mut acts: Vec<(i64, usize)> = Vec::new();
            let mut seg = 0usize;
            for i in 0..n {
                if state[i].is_none() {
                    seg += 1;
                } else if state[i] == Some(true) && (i == 0 || state[i - 1] != Some(true)) {
                    acts.push((aligned.ts[i], seg));
                }
            }
            let mut k = 0;
            while k < acts.len() {
                let s = k;
                while k + 1 < acts.len()
                    && acts[k + 1].1 == acts[k].1
                    && acts[k + 1].0.saturating_sub(acts[k].0) <= chatter_interval
                {
                    k += 1;
                }
                let count = k - s + 1;
                if count >= p.chatter_repeats {
                    let window = crate::finding::Window::new(acts[s].0, acts[k].0.saturating_add(grid_ns));
                    let mut evidence = group.evidence_base();
                    evidence.extend(
                        serde_json::json!({
                            "rule": "chattering",
                            "activations": count,
                            "chatter_repeats": p.chatter_repeats,
                            "chatter_interval_ns": chatter_interval,
                            "duration_ns": window.duration(),
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    let summary = format!(
                        "Alarm {} chatters: {} activations within {} (limit: {} within {})",
                        name(frames[j]),
                        count,
                        format_duration(window.duration()),
                        p.chatter_repeats,
                        format_duration(chatter_interval),
                    );
                    out.findings.push(Finding::new(
                        ID,
                        target(j),
                        Dimension::Plausibility,
                        p.severity,
                        window,
                        ctx.window.overlap_fraction(&window),
                        summary,
                        serde_json::Value::Object(evidence),
                    ));
                }
                k += 1;
            }

            let mut i = 0;
            while i < n {
                if state[i] != Some(true) {
                    i += 1;
                    continue;
                }
                let s = i;
                while i + 1 < n && state[i + 1] == Some(true) {
                    i += 1;
                }
                let window =
                    crate::finding::Window::new(aligned.ts[s], aligned.ts[i].saturating_add(grid_ns));
                if window.duration() > stale_after {
                    let mut evidence = group.evidence_base();
                    evidence.extend(
                        serde_json::json!({
                            "rule": "stale",
                            "duration_ns": window.duration(),
                            "stale_after_ns": stale_after,
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    let summary = format!(
                        "Alarm {} stays active for {} (limit {})",
                        name(frames[j]),
                        format_duration(window.duration()),
                        format_duration(stale_after),
                    );
                    out.findings.push(Finding::new(
                        ID,
                        target(j),
                        Dimension::Plausibility,
                        p.severity,
                        window,
                        ctx.window.overlap_fraction(&window),
                        summary,
                        serde_json::Value::Object(evidence),
                    ));
                }
                i += 1;
            }
        }

        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::time::NS_PER_SEC;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const STEP: i64 = 10 * NS_PER_SEC;
    const N: usize = 2 * 24 * 360; // two days of 10 s

    fn state(id: &str, active: Vec<usize>) -> SeriesFrame {
        let mut values = vec![0.0; N];
        for b in active {
            values[b] = 1.0;
        }
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn group(frames: &[&SeriesFrame], params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "g-alarms".into(),
            name: "Area 1 alarms".into(),
            kind: GroupKind::Alarm,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: crate::cross::MemberRole::Member })
                .collect(),
            params,
        }
    }

    fn run(frames: &[&SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let ctx = CheckContext::from_frame(frames[0]);
        AlarmKpis::default().run(frames, &group(frames, params), &ctx).unwrap()
    }

    /// Bin index of minute `min` after T0 on the 10 s grid.
    fn minute(min: usize) -> usize {
        min * 6
    }

    #[test]
    fn alarm_flood_of_eleven_in_ten_minutes_is_flagged_and_ten_is_not() {
        // a: 5 activations, b: 4, c: 2, d: none; all between minute 100 and 109.
        let mut a = vec![minute(100), minute(102), minute(104), minute(106), minute(108)];
        let b = vec![minute(101), minute(103), minute(105), minute(107)];
        let c = vec![minute(100), minute(109)];
        let frames = [state("a", a.clone()), state("b", b.clone()), state("c", c), state("d", vec![])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        let floods: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "flood").collect();
        assert_eq!(floods.len(), 1, "{:?}", out.findings);
        let f = floods[0];
        assert_eq!(f.evidence["alarms"], 11);
        assert_eq!(f.evidence["series"], 3);
        assert_eq!(f.evidence["lead"], "a");
        assert_eq!(f.series_id, "a");
        assert!(f.summary.contains("Alarm flood: 11 alarms of 3 series"), "{}", f.summary);
        assert!(f.summary.contains("(limit 10 in 10m)"), "{}", f.summary);
        // The same area with one alarm fewer (ten in the window, the exact boundary) stays
        // below the flood limit: a.truncate(4) + b's four + c's two = 10 within [100m, 110m).
        a.truncate(4);
        let quiet = [
            state("a", a),
            state("b", b.clone()),
            state("c", vec![minute(100), minute(109)]),
            state("d", vec![]),
        ];
        let refs: Vec<&SeriesFrame> = quiet.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // A higher limit lets the eleven pass.
        let frames = [
            state("a", vec![minute(100), minute(102), minute(104), minute(106), minute(108)]),
            state("b", b),
            state("c", vec![minute(100), minute(109)]),
            state("d", vec![]),
        ];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        assert!(run(&refs, serde_json::json!({"flood_count": 20})).findings.is_empty());
    }

    #[test]
    fn chattering_alarm_is_three_activations_within_a_minute() {
        // Three activations 20 s apart (bins 100, 102, 104) on a 10 s grid.
        let frames = [state("a", vec![100, 102, 104]), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        let chatter: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "chattering").collect();
        assert_eq!(chatter.len(), 1, "{:?}", out.findings);
        assert_eq!(chatter[0].series_id, "a");
        assert_eq!(chatter[0].evidence["activations"], 3);
        assert!(chatter[0].summary.contains("chatters: 3 activations"), "{}", chatter[0].summary);
        // Two minutes between the activations: not chattering.
        let slow = [state("a", vec![100, 112, 124]), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = slow.iter().collect();
        assert!(run(&refs, serde_json::json!({})).findings.is_empty());
        // Two activations 20 s apart: with a limit of 2 they already chatter.
        let pair = [state("a", vec![100, 102]), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = pair.iter().collect();
        let out = run(&refs, serde_json::json!({"chatter_repeats": 2}));
        assert_eq!(out.findings.iter().filter(|f| f.evidence["rule"] == "chattering").count(), 1);
    }

    #[test]
    fn flood_episodes_join_within_the_window_and_split_across_a_longer_gap() {
        // Eleven series, each activating at minute 100 and again at minute `second`.
        let ids: Vec<String> = (0..11).map(|k| format!("alarm-{k:02}")).collect();
        let build = |second: usize| -> Vec<SeriesFrame> {
            ids.iter().map(|id| state(id, vec![minute(100), minute(second)])).collect()
        };
        // 8 minutes apart (< the 10m window): both floods are one episode of 22 alarms.
        let frames = build(108);
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        let floods: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "flood").collect();
        assert_eq!(floods.len(), 1, "{:?}", out.findings);
        assert_eq!(floods[0].evidence["alarms"], 22);
        // 12 minutes apart (>= the 10m window): two separate floods of eleven.
        let frames = build(112);
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        let floods: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "flood").collect();
        assert_eq!(floods.len(), 2, "{:?}", out.findings);
        assert!(floods.iter().all(|f| f.evidence["alarms"] == 11), "{:?}", out.findings);
    }

    #[test]
    fn chatter_is_not_joined_across_an_unknown_bin() {
        // a is active at 100, 102 and 104 with unknown bins at both 101 and 103: three
        // activations, but each in its own segment, so no chatter.
        let mut a = state("a", vec![100, 102, 104]);
        a.values[101] = f64::NAN;
        a.values[103] = f64::NAN;
        let b = state("b", vec![]);
        let refs = [&a, &b];
        let out = run(&refs, serde_json::json!({}));
        assert!(!out.findings.iter().any(|f| f.evidence["rule"] == "chattering"), "{:?}", out.findings);
        // One unknown bin at 101 splits the activations at 100 and 102-104: the known
        // inactive bin 103 still lets 102 and 104 chatter, but that is only two.
        let mut a = state("a", vec![100, 102, 104]);
        a.values[101] = f64::NAN;
        let refs = [&a, &b];
        let out = run(&refs, serde_json::json!({}));
        assert!(!out.findings.iter().any(|f| f.evidence["rule"] == "chattering"), "{:?}", out.findings);
        // With bin 101 inactive the same three activations are one chattering run.
        let a = state("a", vec![100, 102, 104]);
        let refs = [&a, &b];
        let out = run(&refs, serde_json::json!({}));
        assert_eq!(out.findings.iter().filter(|f| f.evidence["rule"] == "chattering").count(), 1);
    }

    #[test]
    fn stale_alarm_active_for_longer_than_the_limit() {
        // a active without a break for 25 hours (9000 bins of 10 s), b never.
        let frames = [state("a", (200..9200).collect()), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        let stale: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "stale").collect();
        assert_eq!(stale.len(), 1, "{:?}", out.findings);
        assert_eq!(stale[0].series_id, "a");
        assert!(stale[0].summary.contains("stays active for 1d1h (limit 1d)"), "{}", stale[0].summary);
        assert_eq!(stale[0].evidence["duration_ns"].as_i64().unwrap(), 25 * 3600 * NS_PER_SEC);
        // A 30 h limit lets it pass; a missing sample in the middle breaks the run.
        assert!(run(&refs, serde_json::json!({"stale_after": "30h"})).findings.is_empty());
        let mut broken: Vec<usize> = (200..9200).collect();
        broken.retain(|&b| b != 5000);
        let frames = [state("a", broken), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        assert!(run(&refs, serde_json::json!({})).findings.is_empty());
    }

    #[test]
    fn a_healthy_alarm_area_is_silent_and_the_metric_counts_the_days_activations() {
        let frames = [state("a", vec![minute(10), minute(500)]), state("b", vec![minute(1500)])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let metric: Vec<_> = out.metrics.iter().filter(|m| m.name == "alarm_count:g-alarms").collect();
        assert_eq!(metric.len(), 2);
        assert_eq!(metric[0].value, 2.0);
        assert_eq!(metric[1].value, 1.0);
        assert_eq!(metric[0].series_id, "a");
    }

    #[test]
    fn without_a_grid_the_check_reports_itself_skipped() {
        // One sample per member, no expected interval: no grid can be chosen, so the check
        // says it could not run instead of returning an empty, clean-looking result.
        let lone = |id: &str, v: f64| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(id.to_uppercase());
            SeriesFrame::with_default_quality(meta, vec![T0], vec![v]).unwrap()
        };
        let frames = [lone("a", 1.0), lone("b", 0.0)];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.skipped, vec![(ID.to_string(), "expected_interval_ns".to_string())]);
        // A fixed grid judges the same data: one alarm is not a flood.
        let out = run(&refs, serde_json::json!({"grid": "10s"}));
        assert!(out.skipped.is_empty() && out.findings.is_empty());
    }

    #[test]
    fn a_grid_over_the_cell_cap_reports_itself_skipped() {
        // Two members 200 days apart on a 1 s grid need more cells than `align` builds.
        let far = 200 * 86_400 * NS_PER_SEC;
        let pair = |id: &str, v: f64| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(id.to_uppercase());
            SeriesFrame::with_default_quality(meta, vec![T0, T0 + far], vec![v, v]).unwrap()
        };
        let frames = [pair("a", 1.0), pair("b", 0.0)];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = run(&refs, serde_json::json!({"grid": "1s"}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.skipped, vec![(ID.to_string(), TOO_MANY_CELLS.to_string())]);
    }

    #[test]
    fn bad_params_are_invalid() {
        let frames = [state("a", vec![]), state("b", vec![])];
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let ctx = CheckContext::from_frame(&frames[0]);
        for (params, message) in [
            (serde_json::json!({"flood_count": 0}), "flood_count must be at least 1"),
            (serde_json::json!({"chatter_repeats": 1}), "chatter_repeats must be at least 2"),
            (serde_json::json!({"flood_window": "soon"}), "cannot parse duration"),
            (serde_json::json!({"stale_after": "0s"}), "stale_after must be positive"),
            (serde_json::json!({"grid": "0s"}), "grid must be positive"),
            (serde_json::json!({"active_above": "high"}), "invalid type"),
        ] {
            let err = AlarmKpis::default().run(&refs, &group(&refs, params), &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_it_on_alarm_groups_only() {
        use crate::cross::MemberRole;
        use crate::registry::{CheckConfig, Registry};
        let frames = vec![state("a", vec![100, 102, 104]), state("b", vec![])];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs = vec![CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let make = |kind| SeriesGroup {
            id: "g".into(),
            name: "Area 1".into(),
            kind,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: MemberRole::Member })
                .collect(),
            params: serde_json::Value::Null,
        };
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Alarm)], &ctx)
            .unwrap();
        assert_eq!(out.per_series["a"].findings.len(), 1);
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Related)], &ctx)
            .unwrap();
        assert!(out.per_series["a"].findings.is_empty());
        assert!(Registry::default_multi_configs().iter().any(|c| c.id == ID));
    }
}
