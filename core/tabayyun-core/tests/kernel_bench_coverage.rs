//! Every built-in check has a criterion benchmark or is listed with the reason (spec 050).

// The fixtures and the list are the benchmark's own: this test reads them, it has no copy.
#[path = "../benches/support/fixture.rs"]
mod fixture;

use fixture::{all_check_ids, case, not_benchmarked, Prepared, NOT_BENCHMARKED};

#[test]
fn every_check_is_benchmarked_or_listed() {
    for id in all_check_ids() {
        let fixture = case(id).map(|c| {
            let prepared = Prepared::new(id, c)?;
            assert!(prepared.samples() > 0, "{id} has an empty fixture");
            prepared.run()
        });
        match (not_benchmarked(id), fixture) {
            (Some(reason), None) => assert!(!reason.trim().is_empty(), "{id} is listed without a reason"),
            (Some(_), Some(_)) => panic!("{id} is listed as not benchmarked but has a fixture"),
            (None, None) => panic!(
                "{id} has no benchmark: give it a fixture in benches/support/fixture.rs or list it in \
                 NOT_BENCHMARKED with the reason"
            ),
            (None, Some(Err(e))) => panic!("{id} cannot run on its benchmark fixture: {e}"),
            (None, Some(Ok(out))) => {
                // A check that skips itself measures nothing.
                assert!(out.skipped.is_empty(), "{id} skips its benchmark fixture: {:?}", out.skipped);
            }
        }
    }
    // No stale entry: every listed name is a built-in check, once.
    for (k, (id, _)) in NOT_BENCHMARKED.iter().enumerate() {
        assert!(all_check_ids().contains(id), "{id} is listed but is not a built-in check");
        assert!(!NOT_BENCHMARKED[..k].iter().any(|(other, _)| other == id), "{id} is listed twice");
    }
}
