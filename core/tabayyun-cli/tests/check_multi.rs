//! `tabayyun check-multi` on a synthetic wide CSV (spec 008).

use std::path::PathBuf;
use std::process::Command;

const HOUR: i64 = 3600;

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("tabayyun-cli-{}-{name}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Three columns over two days of hourly data; `c` is frozen for the second day.
fn wide_csv(dir: &std::path::Path) -> PathBuf {
    let t0 = 1_700_000_000 / HOUR * HOUR;
    let mut rows = vec!["ts,a,b,c".to_string()];
    for i in 0..48 {
        let v = 20.0 + ((i % 24) as f64 / 24.0 * std::f64::consts::TAU).sin() * 5.0 + (i % 7) as f64 * 0.1;
        let c = if i >= 24 { 21.0 } else { v + 1.0 };
        rows.push(format!("{},{v:.3},{:.3},{c:.3}", t0 + i * HOUR, v + 0.5));
    }
    let path = dir.join("wide.csv");
    std::fs::write(&path, rows.join("\n") + "\n").unwrap();
    path
}

#[test]
fn check_multi_prints_per_series_reports_and_skipped_groups() {
    let dir = scratch("reports");
    let csv = wide_csv(&dir);
    let groups = dir.join("groups.json");
    std::fs::write(
        &groups,
        r#"[{"id": "g-ab", "name": "A/B", "kind": "redundant", "members": [{"series_id": "a"}, {"series_id": "b"}]},
            {"id": "g-cx", "name": "C/X", "kind": "related", "members": [{"series_id": "c"}, {"series_id": "x"}]}]"#,
    )
    .unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_tabayyun"))
        .args([
            "check-multi",
            csv.to_str().unwrap(),
            "--value-cols",
            "a,b,c",
            "--groups",
            groups.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    let reports = json["reports"].as_object().unwrap();
    assert_eq!(reports.keys().collect::<Vec<_>>(), vec!["a", "b", "c"]);
    assert_eq!(reports["a"]["n_samples"], 48);
    let checks = |id: &str| -> Vec<String> {
        reports[id]["findings"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f["check_id"].as_str().unwrap().to_string())
            .collect()
    };
    assert!(checks("c").contains(&"tby.flatline".to_string()), "c: {:?}", checks("c"));
    assert!(!checks("a").contains(&"tby.flatline".to_string()));
    assert_eq!(
        json["groups_skipped"],
        serde_json::json!([{"group_id": "g-cx", "reason": "members without data", "missing": ["x"]}])
    );
    std::fs::remove_dir_all(dir).ok();
}

/// A meter from files (spec 042): half-hourly kWh and a register read once a day, in one wide
/// CSV whose `reg` column is empty between reads. The intervals of the second day are 10 % low.
#[test]
fn check_multi_runs_the_metering_checks_on_a_metering_group() {
    let dir = scratch("metering");
    let t0 = 1_704_067_200_i64;
    let mut rows = vec!["ts,kwh,reg".to_string()];
    let mut register = 5000.0;
    rows.push(format!("{t0},,{register}"));
    for i in 1..=4 * 48 {
        let v = 2.0 + (i % 5) as f64;
        register += v;
        let day = (i - 1) / 48;
        let kwh = if day == 1 { v * 0.9 } else { v };
        let reg = if i % 48 == 0 { format!("{register}") } else { String::new() };
        rows.push(format!("{},{kwh},{reg}", t0 + i * 1800));
    }
    let csv = dir.join("meter.csv");
    std::fs::write(&csv, rows.join("\n") + "\n").unwrap();
    let groups = dir.join("groups.json");
    std::fs::write(
        &groups,
        r#"[{"id": "g-m7", "name": "Meter 7", "kind": "metering",
             "members": [{"series_id": "kwh", "role": "interval"}, {"series_id": "reg", "role": "register"}]}]"#,
    )
    .unwrap();
    let metas = dir.join("metas.json");
    std::fs::write(&metas, r#"{"kwh": {"id": "kwh", "unit": "kWh"}}"#).unwrap();
    let config = dir.join("checks.json");
    std::fs::write(
        &config,
        r#"[{"id": "energy.metering.register_reconciliation"}, {"id": "energy.metering.usage_plausibility"}]"#,
    )
    .unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_tabayyun"))
        .args(["check-multi", csv.to_str().unwrap(), "--value-cols", "kwh,reg"])
        .args(["--groups", groups.to_str().unwrap(), "--metas", metas.to_str().unwrap()])
        .args(["--config", config.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(json["groups_skipped"], serde_json::json!([]));
    let findings = json["reports"]["kwh"]["findings"].as_array().unwrap();
    assert_eq!(findings.len(), 1, "{findings:?}");
    let f = &findings[0];
    assert_eq!(f["check_id"], "energy.metering.register_reconciliation");
    let day = 86_400_000_000_000_i64;
    assert_eq!(
        f["window"],
        serde_json::json!({"start": t0 * 1_000_000_000 + day, "end": t0 * 1_000_000_000 + 2 * day})
    );
    assert_eq!(f["evidence"]["group_id"], "g-m7");
    assert_eq!(f["evidence"]["period_count"], 1);
    assert!(f["summary"].as_str().unwrap().contains("does not reconcile with its register"), "{f}");
    assert!(json["reports"]["reg"]["findings"].as_array().unwrap().is_empty());
    assert_eq!(
        json["reports"]["reg"]["skipped"],
        serde_json::json!([{"check_id": "energy.metering.usage_plausibility", "missing": "not a metering series"}])
    );
    std::fs::remove_dir_all(dir).ok();
}

/// A site from files (spec 043): ten-minute GHI and DHI of two June days at 48°N, 11.6°E in
/// one wide CSV, the location in the metas file. GHI reads 3000 W/m² for half an hour of the
/// second morning, and DHI is twice GHI for the two hours before that.
#[test]
fn check_multi_runs_the_pv_checks_on_an_irradiance_group() {
    let dir = scratch("irradiance");
    let t0 = 1_718_841_600_i64; // 2024-06-20T00:00Z
    let mut rows = vec!["ts,ghi,dhi".to_string()];
    for i in 0..2 * 144_i64 {
        // A sine between 04:00 and 19:00 UTC, 800 W/m² at its top; a third of it diffuse.
        let minute = (i % 144) * 10;
        let up = ((minute - 240) as f64 / 900.0 * std::f64::consts::PI).sin().max(0.0);
        let (mut ghi, mut dhi) = (800.0 * up, 800.0 * up / 3.0);
        match i - 144 {
            48..=59 => dhi = 2.0 * ghi,
            60..=62 => ghi = 3000.0,
            _ => {}
        }
        rows.push(format!("{},{ghi},{dhi}", t0 + i * 600));
    }
    let csv = dir.join("site.csv");
    std::fs::write(&csv, rows.join("\n") + "\n").unwrap();
    let groups = dir.join("groups.json");
    std::fs::write(
        &groups,
        r#"[{"id": "g-s3", "name": "Site 3", "kind": "irradiance",
             "members": [{"series_id": "ghi", "role": "ghi"}, {"series_id": "dhi", "role": "dhi"}]}]"#,
    )
    .unwrap();
    let metas = dir.join("metas.json");
    std::fs::write(
        &metas,
        r#"{"ghi": {"id": "ghi", "unit": "W/m2", "latitude": 48.137, "longitude": 11.575},
            "dhi": {"id": "dhi", "unit": "W/m2"}}"#,
    )
    .unwrap();
    let config = dir.join("checks.json");
    std::fs::write(
        &config,
        r#"[{"id": "energy.pv.irradiance_limits"}, {"id": "energy.pv.irradiance_consistency"},
            {"id": "energy.pv.time_shift"}]"#,
    )
    .unwrap();
    let run = |metas: &std::path::Path| {
        Command::new(env!("CARGO_BIN_EXE_tabayyun"))
            .args(["check-multi", csv.to_str().unwrap(), "--value-cols", "ghi,dhi"])
            .args(["--groups", groups.to_str().unwrap(), "--metas", metas.to_str().unwrap()])
            .args(["--config", config.to_str().unwrap()])
            .output()
            .unwrap()
    };
    let out = run(&metas);
    assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(json["groups_skipped"], serde_json::json!([]));
    let findings = json["reports"]["ghi"]["findings"].as_array().unwrap();
    let found: Vec<(&str, &str)> = findings
        .iter()
        .map(|f| (f["check_id"].as_str().unwrap(), f["evidence"]["rule"].as_str().unwrap()))
        .collect();
    assert_eq!(
        found,
        vec![
            ("energy.pv.irradiance_limits", "possible_max"),
            ("energy.pv.irradiance_consistency", "diffuse_ratio")
        ],
        "{findings:?}"
    );
    let ns = 1_000_000_000_i64;
    let at = |i: i64| (t0 + (144 + i) * 600) * ns;
    assert_eq!(findings[0]["window"], serde_json::json!({"start": at(60), "end": at(63)}));
    assert_eq!(findings[0]["evidence"]["worst_value"], 3000.0);
    assert_eq!(findings[0]["evidence"]["latitude"], 48.137);
    assert_eq!(findings[1]["window"], serde_json::json!({"start": at(48), "end": at(60)}));
    assert_eq!(findings[1]["evidence"]["group_id"], "g-s3");
    assert_eq!(findings[1]["evidence"]["worst_ratio"], 2.0);
    assert!(findings[1]["summary"].as_str().unwrap().contains("times the global irradiance"));
    // The diffuse series has no location: the checks of one series are skipped on it by name.
    assert!(json["reports"]["dhi"]["findings"].as_array().unwrap().is_empty());
    assert_eq!(
        json["reports"]["dhi"]["skipped"],
        serde_json::json!([
            {"check_id": "energy.pv.irradiance_limits", "missing": "latitude"},
            {"check_id": "energy.pv.time_shift", "missing": "latitude"}
        ])
    );
    // Two days are too few for the time shift: no output, and no skip, on the GHI series.
    assert_eq!(json["reports"]["ghi"]["skipped"], serde_json::json!([]));

    // Half a location is refused.
    let half = dir.join("half.json");
    std::fs::write(&half, r#"{"ghi": {"id": "ghi", "unit": "W/m2", "latitude": 48.137}}"#).unwrap();
    let out = run(&half);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("latitude without longitude"));
    std::fs::remove_dir_all(dir).ok();
}

/// Spec 044 through the CLI: a turbine's power and wind speed and a PV plant's power in one
/// wide CSV, twelve days every ten minutes. The turbine gives no power for an hour at 8 m/s;
/// the plant of 100 kW (the capacity is in the metas file) is cut at 80 kW.
#[test]
fn check_multi_runs_the_plant_checks_on_a_turbine_group_and_a_capacity() {
    let dir = scratch("turbine");
    let t0 = 1_704_067_200_i64; // 2024-01-01T00:00Z
    let mut rows = vec!["ts,power,wind,pv".to_string()];
    for i in 0..12 * 144_i64 {
        let stopped = (300..306).contains(&i);
        let wind = if stopped { 8.0 } else { 8.5 + 5.5 * (std::f64::consts::TAU * i as f64 / 97.0).sin() };
        let power = if stopped { 0.0 } else { 2000.0 * ((wind - 3.0) / 9.0).clamp(0.0, 1.0).powi(3) };
        // A sine between 06:00 and 18:00 UTC with 100 kW at its top, cut at 80 kW.
        let minute = (i % 144) * 10;
        let pv = (100.0 * ((minute - 360) as f64 / 720.0 * std::f64::consts::PI).sin().max(0.0)).min(80.0);
        rows.push(format!("{},{power},{wind},{pv}", t0 + i * 600));
    }
    let csv = dir.join("plant.csv");
    std::fs::write(&csv, rows.join("\n") + "\n").unwrap();
    let groups = dir.join("groups.json");
    std::fs::write(
        &groups,
        r#"[{"id": "g-wt1", "name": "WT 1", "kind": "turbine",
             "members": [{"series_id": "power", "role": "power"}, {"series_id": "wind", "role": "wind_speed"}]}]"#,
    )
    .unwrap();
    let metas = dir.join("metas.json");
    std::fs::write(
        &metas,
        r#"{"power": {"id": "power", "unit": "kW"}, "wind": {"id": "wind", "unit": "m/s"},
            "pv": {"id": "pv", "unit": "kW", "ac_capacity": 100}}"#,
    )
    .unwrap();
    let config = dir.join("checks.json");
    std::fs::write(&config, r#"[{"id": "energy.pv.clipping"}, {"id": "energy.wind.power_curve_outlier"}]"#)
        .unwrap();
    let run = |metas: &std::path::Path, groups: &std::path::Path| {
        Command::new(env!("CARGO_BIN_EXE_tabayyun"))
            .args(["check-multi", csv.to_str().unwrap(), "--value-cols", "power,wind,pv"])
            .args(["--groups", groups.to_str().unwrap(), "--metas", metas.to_str().unwrap()])
            .args(["--config", config.to_str().unwrap()])
            .output()
            .unwrap()
    };
    let out = run(&metas, &groups);
    assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(json["groups_skipped"], serde_json::json!([]));
    let ns = 1_000_000_000_i64;
    let at = |i: i64| (t0 + i * 600) * ns;
    // The turbine: one stop, on the power series.
    let findings = json["reports"]["power"]["findings"].as_array().unwrap();
    assert_eq!(findings.len(), 1, "{findings:?}");
    assert_eq!(findings[0]["check_id"], "energy.wind.power_curve_outlier");
    assert_eq!(findings[0]["window"], serde_json::json!({"start": at(300), "end": at(306)}));
    let evidence = &findings[0]["evidence"];
    assert_eq!((&evidence["rule"], &evidence["samples"]), (&"stopped".into(), &6.into()));
    assert_eq!((&evidence["group_id"], &evidence["rated_power"]), (&"g-wt1".into(), &2000.0.into()));
    assert_eq!(evidence["wind_speed_mean"], 8.0);
    assert!(findings[0]["summary"].as_str().unwrap().contains("gives no power for 1h"));
    assert!(json["reports"]["wind"]["findings"].as_array().unwrap().is_empty());
    // The plant: one finding over its twelve days, with the level.
    let findings = json["reports"]["pv"]["findings"].as_array().unwrap();
    assert_eq!(findings.len(), 1, "{findings:?}");
    assert_eq!(findings[0]["check_id"], "energy.pv.clipping");
    assert_eq!(findings[0]["window"], serde_json::json!({"start": at(0), "end": at(12 * 144)}));
    let evidence = &findings[0]["evidence"];
    assert!((evidence["level"].as_f64().unwrap() - 80.0).abs() < 1e-6, "{evidence}");
    assert_eq!((&evidence["days"], &evidence["ac_capacity"]), (&12.into(), &100.0.into()));
    assert!(findings[0]["summary"].as_str().unwrap().starts_with("Power is cut off at 80 kW (80 % of"));
    // The clipping check is skipped by name on the series that are no PV plant's.
    assert_eq!(
        json["reports"]["power"]["skipped"],
        serde_json::json!([{"check_id": "energy.pv.clipping", "missing": "ac_capacity"}])
    );
    assert_eq!(
        json["reports"]["wind"]["skipped"],
        serde_json::json!([{"check_id": "energy.pv.clipping", "missing": "not a power series"}])
    );
    assert_eq!(json["reports"]["pv"]["skipped"], serde_json::json!([]));

    // Wind speed in km/h: the check is skipped for the group, naming the member and its unit.
    let other = dir.join("kmh.json");
    std::fs::write(
        &other,
        r#"{"power": {"id": "power", "unit": "kW"}, "wind": {"id": "wind", "name": "Mast", "unit": "km/h"}}"#,
    )
    .unwrap();
    let out = run(&other, &groups);
    assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert!(json["reports"]["power"]["findings"].as_array().unwrap().is_empty());
    let skipped = json["reports"]["power"]["skipped"].as_array().unwrap();
    let reason = serde_json::json!({
        "check_id": "energy.wind.power_curve_outlier", "missing": "Mast is in km/h, not m/s"
    });
    assert!(skipped.contains(&reason), "{skipped:?}");

    // A capacity of 0 and a turbine group with two power series are refused.
    let zero = dir.join("zero.json");
    std::fs::write(&zero, r#"{"pv": {"id": "pv", "unit": "kW", "ac_capacity": 0}}"#).unwrap();
    let out = run(&zero, &groups);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("ac_capacity must be a number above 0"));
    let twins = dir.join("twins.json");
    std::fs::write(
        &twins,
        r#"[{"id": "g", "name": "G", "kind": "turbine",
             "members": [{"series_id": "power", "role": "power"}, {"series_id": "pv", "role": "power"}]}]"#,
    )
    .unwrap();
    let out = run(&metas, &twins);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("exactly one power and one wind_speed"));
    std::fs::remove_dir_all(dir).ok();
}

#[test]
fn check_multi_rejects_invalid_groups_and_unknown_columns() {
    let dir = scratch("errors");
    let csv = wide_csv(&dir);
    let groups = dir.join("groups.json");
    std::fs::write(&groups, r#"[{"id": "g", "name": "G", "kind": "balance", "members": [{"series_id": "a", "role": "input"}, {"series_id": "b", "role": "input"}]}]"#).unwrap();
    let run = |cols: &str| {
        Command::new(env!("CARGO_BIN_EXE_tabayyun"))
            .args([
                "check-multi",
                csv.to_str().unwrap(),
                "--value-cols",
                cols,
                "--groups",
                groups.to_str().unwrap(),
            ])
            .output()
            .unwrap()
    };
    let out = run("a,b");
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("need at least one input and one output"));
    let out = run("a,nope");
    assert!(String::from_utf8_lossy(&out.stderr).contains("column `nope` not found"));
    std::fs::remove_dir_all(dir).ok();
}

#[test]
fn profile_can_be_turned_off() {
    let dir = scratch("profile");
    let csv = wide_csv(&dir);
    let run = |extra: &[&str]| -> serde_json::Value {
        let out = Command::new(env!("CARGO_BIN_EXE_tabayyun"))
            .args(["check-multi", csv.to_str().unwrap(), "--value-cols", "a"])
            .args(extra)
            .output()
            .unwrap();
        assert!(out.status.success(), "stderr: {}", String::from_utf8_lossy(&out.stderr));
        serde_json::from_slice(&out.stdout).unwrap()
    };
    assert!(run(&[])["reports"]["a"]["profile"].is_object());
    assert!(run(&["--profile", "false"])["reports"]["a"]["profile"].is_null());
    std::fs::remove_dir_all(dir).ok();
}
