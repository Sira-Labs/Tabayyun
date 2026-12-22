//! Normalised sample quality. Sources (OPC UA StatusCode, PI, Canary, meter A/E flags, AEMO
//! substitution types, PMU STAT words) are mapped to this four-state model at ingest.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Quality {
    #[default]
    Good,
    Uncertain,
    Bad,
    /// Value was estimated/substituted by the source (metering VEE, historian fill).
    Estimated,
}

impl Quality {
    /// Map an OPC UA / OPC DA style status code. OPC UA: top two bits 00 = Good,
    /// 01 = Uncertain, 10 = Bad. OPC DA classic uses bits 7-6 of an 8-bit byte with the same
    /// meaning; callers pass the DA byte shifted into the UA position or use `from_opc_da`.
    pub fn from_opc_ua(status: u32) -> Self {
        match status >> 30 {
            0 => Quality::Good,
            1 => Quality::Uncertain,
            _ => Quality::Bad,
        }
    }

    pub fn from_opc_da(quality_byte: u8) -> Self {
        match (quality_byte >> 6) & 0b11 {
            0b11 => Quality::Good,
            0b01 => Quality::Uncertain,
            _ => Quality::Bad,
        }
    }

    /// Parse common textual flags: `good`, `bad`, `uncertain`, `estimated`, metering `A`
    /// (actual) / `E` (estimated), `substituted`.
    pub fn parse(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "good" | "g" | "a" | "actual" | "ok" | "0" | "" => Some(Quality::Good),
            "uncertain" | "u" | "questionable" | "1" => Some(Quality::Uncertain),
            "bad" | "b" | "invalid" | "2" => Some(Quality::Bad),
            "estimated" | "e" | "substituted" | "s" | "3" => Some(Quality::Estimated),
            _ => None,
        }
    }

    pub fn as_u8(self) -> u8 {
        match self {
            Quality::Good => 0,
            Quality::Uncertain => 1,
            Quality::Bad => 2,
            Quality::Estimated => 3,
        }
    }

    pub fn from_u8(v: u8) -> Self {
        match v {
            1 => Quality::Uncertain,
            2 => Quality::Bad,
            3 => Quality::Estimated,
            _ => Quality::Good,
        }
    }

    pub fn is_usable(self) -> bool {
        matches!(self, Quality::Good | Quality::Estimated)
    }
}

/// What a raw OPC UA status code says beyond the four-state quality (spec 076).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StatusFlag {
    /// `manual_override`, `clamped_at_limit` or `uncertain`.
    pub kind: &'static str,
    /// Plain-language label (`manual override`, `clamped at limit`, `Uncertain_*`).
    pub label: &'static str,
}

/// OPC UA `Good_LocalOverride` and `Good_Clamped`: Good values that are not measurements.
pub const OPC_GOOD_LOCAL_OVERRIDE: u32 = 0x0096_0000;
pub const OPC_GOOD_CLAMPED: u32 = 0x0030_0000;
/// OPC UA `Uncertain_SubstituteValue`: spec 023 maps it to `estimated`, not flagged.
pub const OPC_UNCERTAIN_SUBSTITUTE_VALUE: u32 = 0x4091_0000;

/// The flag a raw OPC UA status code carries beyond [`Quality`] (spec 076): `manual_override`
/// for `Good_LocalOverride`, `clamped_at_limit` for `Good_Clamped`, `uncertain` for an
/// `Uncertain_*` code other than `Uncertain_SubstituteValue`. Info bits are masked first;
/// plain Good, Bad and `Uncertain_SubstituteValue` have no flag.
pub fn opc_status_flag(code: u32) -> Option<StatusFlag> {
    let code = code & 0xFFFF_0000;
    match code {
        OPC_GOOD_LOCAL_OVERRIDE => Some(StatusFlag { kind: "manual_override", label: "manual override" }),
        OPC_GOOD_CLAMPED => Some(StatusFlag { kind: "clamped_at_limit", label: "clamped at limit" }),
        OPC_UNCERTAIN_SUBSTITUTE_VALUE => None,
        _ if code >> 30 == 0b01 => {
            let label = match code {
                0x408F_0000 => "Uncertain_NoCommunicationLastUsableValue",
                0x4090_0000 => "Uncertain_LastUsableValue",
                0x4092_0000 => "Uncertain_InitialValue",
                0x4093_0000 => "Uncertain_SensorNotAccurate",
                0x4094_0000 => "Uncertain_EngineeringUnitsExceeded",
                0x4095_0000 => "Uncertain_SubNormal",
                0x4096_0000 => "Uncertain_AboveNormal",
                0x4097_0000 => "Uncertain_BelowNormal",
                _ => "uncertain status",
            };
            Some(StatusFlag { kind: "uncertain", label })
        }
        _ => None,
    }
}

/// The IEEE C37.118.2 STAT word (spec 084): a 16-bit field in every data frame of a PMU.
///
/// Bits 15-14 are the data-error field: `00` good measurement data, `01` PMU error (no
/// information about the data), `10` PMU in test mode / absent data tags inserted, `11` PMU
/// error (do not use the values). Bit 13 is the sync flag (1 = not in sync with a UTC-traceable
/// time source), bit 12 data sorting (1 = by arrival, the timestamp was replaced), bit 11 a
/// trigger (an event, not a quality problem), bit 10 a pending configuration change, bit 9
/// data modified downstream (PDC), bits 5-4 the unlocked time (00 locked or < 10 s, 01 up to
/// 100 s, 10 up to 1000 s, 11 above), bits 3-0 the trigger reason.
pub const PMU_STAT_DATA_ERROR_MASK: u16 = 0xC000;
pub const PMU_STAT_SYNC: u16 = 0x2000;
pub const PMU_STAT_SORTED_BY_ARRIVAL: u16 = 0x1000;
pub const PMU_STAT_TRIGGER: u16 = 0x0800;
pub const PMU_STAT_CONFIG_CHANGE: u16 = 0x0400;
pub const PMU_STAT_DATA_MODIFIED: u16 = 0x0200;
pub const PMU_STAT_UNLOCKED_TIME_MASK: u16 = 0x0030;

/// The four-state quality an IEEE C37.118.2 STAT word stands for (spec 084).
///
/// `bad` for the data-error field `01` (PMU error, no information about the data) and `11`
/// (PMU error, do not use the values); `uncertain` for `10` (test mode / absent data tags),
/// the sync flag, an unlocked time other than `00` and data sorted by arrival (the timestamp is
/// artificial). A configuration change (bit 10) and data modified downstream (bit 9) leave the
/// quality alone: they are flags, as are the trigger bits, which are events and not flagged.
pub fn pmu_stat_quality(stat: u16) -> Quality {
    match stat & PMU_STAT_DATA_ERROR_MASK {
        0x4000 | 0xC000 => return Quality::Bad,
        0x8000 => return Quality::Uncertain,
        _ => {}
    }
    if stat & (PMU_STAT_SYNC | PMU_STAT_SORTED_BY_ARRIVAL | PMU_STAT_UNLOCKED_TIME_MASK) != 0 {
        return Quality::Uncertain;
    }
    Quality::Good
}

/// Every flag a PMU STAT word carries (spec 084), most severe first: one per set condition.
/// The kinds are, in this order, `pmu_error`, `test_mode`, `sync_error`, `unlocked_time`,
/// `sorted_by_arrival`, `config_change` and `data_modified`; a word can hold several (e.g. a
/// sync error while the configuration changes). The trigger bits (11 and 3-0) are events, not
/// flags.
pub fn pmu_stat_flags(stat: u16) -> Vec<StatusFlag> {
    let mut flags = Vec::new();
    match stat & PMU_STAT_DATA_ERROR_MASK {
        0x4000 | 0xC000 => flags.push(StatusFlag { kind: "pmu_error", label: "PMU error" }),
        0x8000 => flags.push(StatusFlag { kind: "test_mode", label: "test mode" }),
        _ => {}
    }
    if stat & PMU_STAT_SYNC != 0 {
        flags.push(StatusFlag { kind: "sync_error", label: "no time sync" });
    }
    match stat & PMU_STAT_UNLOCKED_TIME_MASK {
        0x0010 => flags.push(StatusFlag { kind: "unlocked_time", label: "time unlocked 10–100 s" }),
        0x0020 => flags.push(StatusFlag { kind: "unlocked_time", label: "time unlocked 100–1000 s" }),
        0x0030 => flags.push(StatusFlag { kind: "unlocked_time", label: "time unlocked over 1000 s" }),
        _ => {}
    }
    if stat & PMU_STAT_SORTED_BY_ARRIVAL != 0 {
        flags.push(StatusFlag { kind: "sorted_by_arrival", label: "sorted by arrival" });
    }
    if stat & PMU_STAT_CONFIG_CHANGE != 0 {
        flags.push(StatusFlag { kind: "config_change", label: "configuration change" });
    }
    if stat & PMU_STAT_DATA_MODIFIED != 0 {
        flags.push(StatusFlag { kind: "data_modified", label: "data modified" });
    }
    flags
}

/// The most severe flag a PMU STAT word carries (spec 084): the first of [`pmu_stat_flags`],
/// `None` for a word whose only set bits are the trigger bits.
pub fn pmu_stat_flag(stat: u16) -> Option<StatusFlag> {
    pmu_stat_flags(stat).into_iter().next()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn opc_mapping() {
        assert_eq!(Quality::from_opc_ua(0), Quality::Good);
        assert_eq!(Quality::from_opc_ua(0x4000_0000), Quality::Uncertain);
        assert_eq!(Quality::from_opc_ua(0x8000_0000), Quality::Bad);
        assert_eq!(Quality::from_opc_da(0xC0), Quality::Good);
        assert_eq!(Quality::from_opc_da(0x40), Quality::Uncertain);
        assert_eq!(Quality::from_opc_da(0x00), Quality::Bad);
        assert_eq!(Quality::parse("E"), Some(Quality::Estimated));
    }

    #[test]
    fn opc_status_flags() {
        let f = |code| opc_status_flag(code).map(|s| (s.kind, s.label));
        assert_eq!(f(0x0096_0000), Some(("manual_override", "manual override")));
        assert_eq!(f(0x0096_0200), Some(("manual_override", "manual override"))); // LimitHigh bit
        assert_eq!(f(0x0030_0000), Some(("clamped_at_limit", "clamped at limit")));
        assert_eq!(f(0x0030_0200), Some(("clamped_at_limit", "clamped at limit")));
        assert_eq!(f(0x4090_0000), Some(("uncertain", "Uncertain_LastUsableValue")));
        assert_eq!(f(0x408F_0000), Some(("uncertain", "Uncertain_NoCommunicationLastUsableValue")));
        assert_eq!(f(0x4093_0000), Some(("uncertain", "Uncertain_SensorNotAccurate")));
        assert_eq!(f(0x4097_0000), Some(("uncertain", "Uncertain_BelowNormal")));
        assert_eq!(f(0x40A0_0000), Some(("uncertain", "uncertain status")));
        // No flag: SubstituteValue (estimated), plain Good, Bad and zero.
        assert_eq!(f(0x4091_0000), None);
        assert_eq!(f(0x4091_0200), None);
        assert_eq!(f(0x0000_0000), None);
        assert_eq!(f(0x0000_0200), None);
        assert_eq!(f(0x808B_0000), None);
        assert_eq!(f(0xC000_0000), None);
    }

    #[test]
    fn pmu_stat_quality_and_flags() {
        // Word 0x0000: every flag clear.
        assert_eq!(pmu_stat_quality(0x0000), Quality::Good);
        assert!(pmu_stat_flags(0x0000).is_empty());
        // Data-error field: 01 and 11 are bad, 10 (test mode) is uncertain.
        assert_eq!(pmu_stat_quality(0x4000), Quality::Bad);
        assert_eq!(pmu_stat_quality(0xC000), Quality::Bad);
        assert_eq!(pmu_stat_quality(0x8000), Quality::Uncertain);
        assert_eq!(pmu_stat_quality(0x080F), Quality::Good); // trigger bit and trigger reason
                                                             // Sync flag, unlocked time (any of the three ranges) and sorting by arrival: uncertain.
        assert_eq!(pmu_stat_quality(0x2000), Quality::Uncertain);
        assert_eq!(pmu_stat_quality(0x0010), Quality::Uncertain);
        assert_eq!(pmu_stat_quality(0x0020), Quality::Uncertain);
        assert_eq!(pmu_stat_quality(0x0030), Quality::Uncertain);
        assert_eq!(pmu_stat_quality(0x1000), Quality::Uncertain);
        // Configuration change and modified data leave the quality alone.
        assert_eq!(pmu_stat_quality(0x0400), Quality::Good);
        assert_eq!(pmu_stat_quality(0x0200), Quality::Good);
        let kinds = |stat: u16| pmu_stat_flags(stat).iter().map(|f| f.kind).collect::<Vec<_>>();
        assert_eq!(kinds(0x0000), Vec::<&str>::new());
        assert_eq!(kinds(0x080F), Vec::<&str>::new()); // trigger bit and trigger reason
        assert_eq!(kinds(0x4000), vec!["pmu_error"]);
        assert_eq!(kinds(0x8000), vec!["test_mode"]);
        assert_eq!(kinds(0x2000), vec!["sync_error"]);
        assert_eq!(kinds(0x0010), vec!["unlocked_time"]);
        assert_eq!(kinds(0x1000), vec!["sorted_by_arrival"]);
        assert_eq!(kinds(0x0400), vec!["config_change"]);
        assert_eq!(kinds(0x0200), vec!["data_modified"]);
        // Several at once: most severe first, every set condition reported.
        assert_eq!(kinds(0x2400), vec!["sync_error", "config_change"]);
        assert_eq!(kinds(0x1000 | 0x0200), vec!["sorted_by_arrival", "data_modified"]);
        // Labels: unlocked time names its range, the primary flag is the first flag.
        assert_eq!(pmu_stat_flags(0x0020)[0].label, "time unlocked 100–1000 s");
        assert_eq!(pmu_stat_flags(0x0030)[0].label, "time unlocked over 1000 s");
        assert_eq!(pmu_stat_flag(0x6000).map(|f| f.kind), Some("pmu_error"));
        assert_eq!(pmu_stat_flag(0x0801), None);
    }
}
