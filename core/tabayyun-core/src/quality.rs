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
}
