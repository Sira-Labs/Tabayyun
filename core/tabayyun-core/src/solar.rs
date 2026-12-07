//! Solar position for the PV checks (spec 043, ADR-0022). Pure arithmetic, no dependency.
//!
//! The algorithm is the one of the NOAA solar calculator (Meeus, *Astronomical Algorithms*,
//! chapter 25, low-accuracy series): geometric mean longitude and anomaly, equation of
//! centre, apparent longitude, obliquity with nutation, declination and equation of time.
//! It gives the geometric zenith (no atmospheric refraction: the irradiance limits are
//! written for it) to a few thousandths of a degree for 1950–2050, which is what the limits
//! need, not what an almanac needs.

use crate::time::{NS_PER_DAY, NS_PER_SEC};

/// Solar constant in W/m² (Kopp & Lean 2011), before the earth–sun distance correction.
pub const SOLAR_CONSTANT: f64 = 1361.0;

/// Where the sun is for one instant and place.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SolarPosition {
    /// Cosine of the zenith angle; negative below the horizon.
    pub cos_zenith: f64,
    /// Geometric zenith angle in degrees (0 overhead, 90 at the horizon).
    pub zenith_deg: f64,
    /// Sa: the solar constant corrected for the earth–sun distance, W/m².
    pub extraterrestrial: f64,
}

/// What the position needs of the sun itself, for one instant.
struct Sun {
    /// Declination, radians.
    declination: f64,
    /// Equation of time, minutes (true minus mean solar time).
    equation_of_time: f64,
    /// Earth–sun distance, astronomical units.
    radius: f64,
}

fn sun(ts_ns: i64) -> Sun {
    // Julian centuries since J2000.0. Days and the rest apart, so that the float keeps its
    // precision for any `i64` instant.
    let days = ts_ns.div_euclid(NS_PER_DAY) as f64;
    let fraction = ts_ns.rem_euclid(NS_PER_DAY) as f64 / NS_PER_DAY as f64;
    let t = (days + fraction - 10_957.5) / 36_525.0;

    let mean_longitude = (280.466_46 + t * (36_000.769_83 + 0.000_303_2 * t)).rem_euclid(360.0).to_radians();
    let mean_anomaly = (357.529_11 + t * (35_999.050_29 - 0.000_153_7 * t)).to_radians();
    let eccentricity = 0.016_708_634 - t * (0.000_042_037 + 0.000_000_126_7 * t);
    let centre = mean_anomaly.sin() * (1.914_602 - t * (0.004_817 + 0.000_014 * t))
        + (2.0 * mean_anomaly).sin() * (0.019_993 - 0.000_101 * t)
        + (3.0 * mean_anomaly).sin() * 0.000_289;
    let true_longitude = mean_longitude.to_degrees() + centre;
    let true_anomaly = mean_anomaly + centre.to_radians();
    let radius =
        1.000_001_018 * (1.0 - eccentricity * eccentricity) / (1.0 + eccentricity * true_anomaly.cos());
    let node = (125.04 - 1_934.136 * t).to_radians();
    let apparent_longitude = (true_longitude - 0.005_69 - 0.004_78 * node.sin()).to_radians();
    let mean_obliquity =
        23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.000_59 - t * 0.001_813))) / 60.0) / 60.0;
    let obliquity = (mean_obliquity + 0.002_56 * node.cos()).to_radians();
    let declination = (obliquity.sin() * apparent_longitude.sin()).asin();
    let y = (obliquity / 2.0).tan().powi(2);
    let equation_of_time = 4.0
        * (y * (2.0 * mean_longitude).sin() - 2.0 * eccentricity * mean_anomaly.sin()
            + 4.0 * eccentricity * y * mean_anomaly.sin() * (2.0 * mean_longitude).cos()
            - 0.5 * y * y * (4.0 * mean_longitude).sin()
            - 1.25 * eccentricity * eccentricity * (2.0 * mean_anomaly).sin())
        .to_degrees();
    Sun { declination, equation_of_time, radius }
}

/// The sun's position at `ts_ns` (ns since the epoch, UTC) seen from latitude `lat` and
/// longitude `lon` (degrees, north and east positive).
pub fn position(ts_ns: i64, lat: f64, lon: f64) -> SolarPosition {
    let sun = sun(ts_ns);
    let minutes = ts_ns.rem_euclid(NS_PER_DAY) as f64 / (60.0 * NS_PER_SEC as f64);
    let true_solar_minutes = (minutes + sun.equation_of_time + 4.0 * lon).rem_euclid(1440.0);
    let hour_angle = (true_solar_minutes / 4.0 - 180.0).to_radians();
    let lat = lat.to_radians();
    let cos_zenith = (lat.sin() * sun.declination.sin()
        + lat.cos() * sun.declination.cos() * hour_angle.cos())
    .clamp(-1.0, 1.0);
    SolarPosition {
        cos_zenith,
        zenith_deg: cos_zenith.acos().to_degrees(),
        extraterrestrial: SOLAR_CONSTANT / (sun.radius * sun.radius),
    }
}

/// Clear-sky global horizontal irradiance after Haurwitz (1945), W/m²: the simplest model
/// that needs the zenith only. 0 with the sun at or below the horizon.
pub fn haurwitz_ghi(cos_zenith: f64) -> f64 {
    if cos_zenith <= 0.0 {
        return 0.0;
    }
    1098.0 * cos_zenith * (-0.059 / cos_zenith).exp()
}

/// The offset of local mean solar time from UTC at longitude `lon`, in ns (four minutes per
/// degree, east positive).
pub fn longitude_offset_ns(lon: f64) -> i64 {
    (lon * 240.0 * NS_PER_SEC as f64).round() as i64
}

/// The solar day of `ts_ns` at longitude `lon`: the number of the day in local mean solar
/// time (UTC shifted by `lon / 15` hours), counted from the epoch. In `i128`, so that no
/// instant saturates.
pub fn solar_day(ts_ns: i64, lon: f64) -> i64 {
    let local = i128::from(ts_ns) + i128::from(longitude_offset_ns(lon));
    local.div_euclid(i128::from(NS_PER_DAY)) as i64
}

/// The instant (UTC) at which solar day `day` of longitude `lon` starts, clamped to `i64`.
pub fn solar_day_start(day: i64, lon: f64) -> i64 {
    let start = i128::from(day) * i128::from(NS_PER_DAY) - i128::from(longitude_offset_ns(lon));
    start.clamp(i128::from(i64::MIN), i128::from(i64::MAX)) as i64
}

/// Solar noon (the sun crosses the meridian) of the solar day that holds `day_ts_ns`, at
/// longitude `lon`: mean noon corrected by the equation of time.
pub fn solar_noon(day_ts_ns: i64, lon: f64) -> i64 {
    let mean_noon = solar_day_start(solar_day(day_ts_ns, lon), lon).saturating_add(NS_PER_DAY / 2);
    // The equation of time moves by less than a second in the minutes it shifts noon by: one
    // step from mean noon is enough, a second one is for good measure.
    let correct = |at: i64| {
        let shift = (sun(at).equation_of_time * 60.0 * NS_PER_SEC as f64).round() as i64;
        mean_noon.saturating_sub(shift)
    };
    correct(correct(mean_noon))
}

/// Synthetic skies for the tests of the PV checks.
#[cfg(test)]
pub(crate) mod testutil {
    use super::*;

    /// `(GHI, DNI, DHI)` in W/m² at `ts_ns`: Haurwitz clear-sky GHI, of which the share
    /// `diffuse` is diffuse and the rest direct, so that GHI = DNI·cos Z + DHI holds exactly.
    pub fn sky(ts_ns: i64, lat: f64, lon: f64, diffuse: f64) -> (f64, f64, f64) {
        let mu0 = position(ts_ns, lat, lon).cos_zenith;
        let ghi = haurwitz_ghi(mu0);
        if ghi <= 0.0 {
            return (0.0, 0.0, 0.0);
        }
        let dhi = diffuse * ghi;
        (ghi, (ghi - dhi) / mu0, dhi)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::time::{NS_PER_HOUR, NS_PER_MIN};

    /// Reference values: `(unix seconds, latitude, longitude, zenith in degrees, Sa in W/m²)`.
    /// Not computed with this module's algorithm: they are the geometric (not refracted)
    /// zenith of NREL's Solar Position Algorithm as `pvlib` 0.16.1 gives it
    /// (`pvlib.solarposition.get_solarposition(...)["zenith"]`, pressure and temperature at
    /// their defaults, which do not enter the geometric zenith) and
    /// `pvlib.irradiance.get_extra_radiation(..., solar_constant=1361, method="nrel")`,
    /// for instants spread over 2000–2040, the seasons, the hours and both hemispheres.
    const REFERENCE: &[(i64, f64, f64, f64, f64)] = &[
        (946728000, 48.137, 11.575, 71.8235, 1407.54), // 2000-01-01 12:00Z
        (961565400, 48.137, 11.575, 70.4268, 1317.79), // 2000-06-21 05:30Z
        (1066419030, 39.742, -105.178, 50.1276, 1370.46), // 2003-10-17 19:30:30Z
        (1111334400, 39.742, -105.178, 58.3489, 1371.91), // 2005-03-20 16:00Z
        (1229825700, -33.868, 151.209, 11.4655, 1406.40), // 2008-12-21 02:15Z
        (1278283500, -33.868, 151.209, 73.1800, 1316.66), // 2010-07-04 22:45Z
        (1330506000, 0.0, 0.0, 48.5845, 1386.62),      // 2012-02-29 09:00Z
        (1348315200, 0.0, 0.0, 1.8593, 1351.35),       // 2012-09-22 12:00Z
        (1430820610, 69.649, 18.955, 53.6464, 1338.25), // 2015-05-05 10:10:10Z
        (1448967600, 69.649, 18.955, 91.5615, 1399.65), // 2015-12-01 11:00Z
        (1533967200, 24.453, 54.377, 35.8130, 1324.81), // 2018-08-11 06:00Z
        (1533978000, 24.453, 54.377, 11.9366, 1324.86), // 2018-08-11 09:00Z
        (1583000400, 37.774, -122.419, 53.5474, 1386.43), // 2020-02-29 18:20Z
        (1592683200, 37.774, -122.419, 14.5456, 1317.71), // 2020-06-20 20:00Z
        (1680318000, 35.676, 139.65, 31.4536, 1363.68), // 2023-04-01 03:00Z
        (1700034300, 35.676, 139.65, 92.7333, 1390.65), // 2023-11-15 07:45Z
        (1796565600, -23.55, -46.633, 13.2798, 1401.71), // 2026-12-06 14:00Z
        (1815665400, -23.55, -46.633, 45.2382, 1317.35), // 2027-07-15 15:30Z
        (1894694400, 52.52, 13.405, 84.9881, 1406.67), // 2030-01-15 08:00Z
        (1907773200, 52.52, 13.405, 70.6600, 1319.14), // 2030-06-15 17:00Z
        (1993503600, -41.286, 174.776, 40.5126, 1384.44), // 2033-03-03 23:00Z
        (2072910600, -41.286, 174.776, 46.8088, 1340.85), // 2035-09-09 00:30Z
        (2147483647, 28.613, 77.209, 73.5581, 1405.94), // 2038-01-19 03:14:07Z
        (2240546400, 28.613, 77.209, 53.2900, 1407.42), // 2040-12-31 06:00Z
        (1718928000, 48.137, 11.575, 107.7341, 1317.94), // 2024-06-21 00:00Z
        (1710072000, -77.85, 166.67, 97.8879, 1379.46), // 2024-03-10 12:00Z
    ];

    /// `(unix seconds of an instant in the day, longitude, unix seconds of solar transit)`
    /// from `pvlib.solarposition.sun_rise_set_transit_spa`.
    const NOONS: &[(i64, f64, i64)] = &[
        (950270400, 0.0, 950271255),        // 2000-02-11 12:00Z
        (1288785600, 11.575, 1288781836),   // 2010-11-03 12:00Z
        (1561147200, -105.178, 1561143751), // 2019-06-21 20:00Z
        (1704074400, 151.209, 1704074297),  // 2024-01-01 02:00Z
        (1713182400, 0.0, 1713182395),      // 2024-04-15 12:00Z
        (1946062800, -122.419, 1946059778), // 2031-09-01 21:00Z
        (2226884400, 139.65, 2226883678),   // 2040-07-26 03:00Z
        (1456729200, 77.209, 1456729418),   // 2016-02-29 07:00Z
        (1671969600, -46.633, 1671980797),  // 2022-12-25 12:00Z
        (1116072000, 54.377, 1116058729),   // 2005-05-14 12:00Z
    ];

    #[test]
    fn position_matches_the_reference_table_within_0_05_degrees() {
        assert!(REFERENCE.len() >= 20);
        let mut worst: f64 = 0.0;
        for &(secs, lat, lon, zenith, extra) in REFERENCE {
            let p = position(secs * NS_PER_SEC, lat, lon);
            worst = worst.max((p.zenith_deg - zenith).abs());
            assert!((p.zenith_deg - zenith).abs() < 0.05, "{secs} {lat} {lon}: {} vs {zenith}", p.zenith_deg);
            assert!((p.cos_zenith - zenith.to_radians().cos()).abs() < 1e-3);
            assert!((p.extraterrestrial - extra).abs() < 0.5, "{secs}: {} vs {extra}", p.extraterrestrial);
        }
        // Far inside the limit, in fact: the low-accuracy series is good to about 0.01°.
        assert!(worst < 0.02, "worst deviation {worst}");
    }

    #[test]
    fn solar_noon_matches_the_reference_within_30_seconds() {
        assert!(NOONS.len() >= 8);
        for &(secs, lon, transit) in NOONS {
            let noon = solar_noon(secs * NS_PER_SEC, lon);
            let diff = (noon - transit * NS_PER_SEC).abs();
            assert!(diff < 30 * NS_PER_SEC, "{secs} {lon}: off by {} s", diff / NS_PER_SEC);
        }
    }

    #[test]
    fn the_day_is_symmetric_about_solar_noon_and_highest_there() {
        let day = 1_718_928_000 * NS_PER_SEC; // 2024-06-21
        for (lat, lon) in [(48.1, 11.6), (-33.9, 151.2), (37.8, -122.4), (0.0, 0.0), (69.6, 18.9)] {
            let noon = solar_noon(day, lon);
            let at = |dt: i64| position(noon + dt, lat, lon).zenith_deg;
            for h in [1, 3, 5] {
                let (before, after) = (at(-h * NS_PER_HOUR), at(h * NS_PER_HOUR));
                assert!((before - after).abs() < 0.02, "{lat} {lon} ±{h}h: {before} vs {after}");
                assert!(at(0) < before);
            }
            assert!(at(0) <= at(-NS_PER_MIN) && at(0) <= at(NS_PER_MIN));
        }
        // At noon the zenith is the distance between latitude and declination: at the June
        // solstice the sun is overhead near 23.44° north.
        let noon = solar_noon(day, 0.0);
        assert!(position(noon, 23.44, 0.0).zenith_deg < 0.05);
        assert!((position(noon, 53.44, 0.0).zenith_deg - 30.0).abs() < 0.05);
    }

    #[test]
    fn solar_days_follow_the_longitude() {
        let midnight = 1_704_067_200 * NS_PER_SEC; // 2024-01-01T00:00Z
        assert_eq!(solar_day(midnight, 0.0), 19_723);
        // At 150°E local mean time is ten hours ahead: the day starts at 14:00Z the day before.
        assert_eq!(solar_day_start(19_723, 150.0), midnight - 10 * NS_PER_HOUR);
        assert_eq!(solar_day(midnight - 10 * NS_PER_HOUR, 150.0), 19_723);
        assert_eq!(solar_day(midnight - 10 * NS_PER_HOUR - 1, 150.0), 19_722);
        assert_eq!(solar_day_start(19_723, -120.0), midnight + 8 * NS_PER_HOUR);
        // Noon is inside its day, wherever the day is asked from.
        for lon in [-179.9, -120.0, 0.0, 150.0, 180.0] {
            let start = solar_day_start(19_723, lon);
            for at in [start, start + NS_PER_DAY - 1] {
                let noon = solar_noon(at, lon);
                assert!((noon - start - NS_PER_DAY / 2).abs() < 20 * NS_PER_MIN, "{lon}");
            }
        }
        // Extreme instants do not overflow.
        assert_eq!(solar_day(i64::MAX, 180.0), solar_day(i64::MAX, 0.0) + 1);
        let _ = (solar_noon(i64::MAX, 180.0), solar_noon(i64::MIN, -180.0), position(i64::MIN, 0.0, 0.0));
    }

    #[test]
    fn the_extraterrestrial_irradiance_follows_the_distance() {
        // Perihelion in early January, aphelion in early July: ±3.3 % around 1361.
        let january = position(1_704_326_400 * NS_PER_SEC, 0.0, 0.0).extraterrestrial;
        let july = position(1_720_137_600 * NS_PER_SEC, 0.0, 0.0).extraterrestrial;
        assert!((january - 1408.0).abs() < 3.0, "{january}");
        assert!((july - 1316.0).abs() < 3.0, "{july}");
    }
}
