//! Criterion benchmarks of the core's kernels (spec 050): `cargo bench -p tabayyun-core`.
//!
//! One benchmark per built-in check, taken from the registry, plus profile, score, the M4
//! downsample, the alignment of two series and the cache's encode and decode. Each runs on a
//! synthetic series of one year at 15 minutes (35 040 samples) with the typical faults,
//! except `tby.distribution_drift`, whose check skips a 15-minute day and runs on a
//! five-minute year (`dense` in `support/fixture.rs`); throughput is in samples per second.
//! The checks without a benchmark are listed, with the reason, in `NOT_BENCHMARKED` in
//! `support/fixture.rs`; `tests/kernel_bench_coverage.rs` fails when a check is neither
//! benchmarked nor listed there.
//!
//! CI compiles this file and does not run it: shared runners give no stable numbers. The
//! numbers of record are in `docs/performance.md`.

#[path = "support/fixture.rs"]
mod fixture;

use criterion::{criterion_group, criterion_main, Criterion, Throughput};
use fixture::{all_check_ids, case, context, not_benchmarked, series, Prepared};
use std::hint::black_box;
use std::time::Duration;
use tabayyun_core::{align, cache, downsample, Profile, Registry, Scorer};

fn checks(c: &mut Criterion) {
    let mut group = c.benchmark_group("check");
    for id in all_check_ids() {
        if let Some(reason) = not_benchmarked(id) {
            eprintln!("not benchmarked: {id}: {reason}");
            continue;
        }
        // The coverage test holds that every check not listed has a fixture it runs on.
        let prepared = case(id)
            .map(|case| Prepared::new(id, case))
            .unwrap_or_else(|| panic!("{id} has no benchmark fixture and is not listed"))
            .unwrap_or_else(|e| panic!("{id} cannot be built: {e}"));
        if let Err(e) = prepared.run() {
            panic!("{id} cannot run on its fixture: {e}");
        }
        group.throughput(Throughput::Elements(prepared.samples() as u64));
        group.bench_function(id, |b| b.iter(|| black_box(prepared.run())));
    }
    group.finish();
}

fn kernels(c: &mut Criterion) {
    let frame = series("bench", 42);
    let sorted = frame.normalized().0;
    let other = series("other", 43).normalized().0;
    let n = frame.len() as u64;

    let mut group = c.benchmark_group("kernel");
    group.throughput(Throughput::Elements(n));
    group.bench_function("profile", |b| b.iter(|| black_box(Profile::compute(&frame))));
    group.bench_function("normalize_unsorted", |b| b.iter(|| black_box(frame.normalized())));
    // The sorted frame has no duplicate any more: one sample fewer, and the kernels below
    // that run on it say so in their throughput.
    group.throughput(Throughput::Elements(sorted.len() as u64));
    group.bench_function("normalize_sorted", |b| b.iter(|| black_box(sorted.normalized())));

    // The score of what the default checks find on the fixture.
    let ctx = context(&frame);
    let findings = Registry::run(&Registry::default_configs(), &frame, &ctx)
        .unwrap_or_else(|e| panic!("the default checks cannot run on the fixture: {e}"))
        .findings;
    let scorer = Scorer::default();
    group.throughput(Throughput::Elements(n));
    group.bench_function("score", |b| {
        b.iter(|| black_box(scorer.score_window(&frame.meta.id, &findings, ctx.window)))
    });

    // A chart 1 000 pixels wide.
    group.throughput(Throughput::Elements(sorted.len() as u64));
    group.bench_function("downsample_m4", |b| b.iter(|| black_box(downsample::m4(&sorted, 1000))));

    // The one rewritten check on a series already in order: the path the cache run takes.
    let ctx_sorted = context(&sorted);
    let timestamp_check = Registry::build("tby.timestamp_integrity", &serde_json::Value::Null)
        .unwrap_or_else(|e| panic!("tby.timestamp_integrity cannot be built: {e}"));
    group.bench_function("timestamp_integrity_sorted", |b| {
        b.iter(|| black_box(timestamp_check.run(&sorted, &ctx_sorted)))
    });

    group.throughput(Throughput::Elements(sorted.len() as u64 + other.len() as u64));
    group
        .bench_function("align_two_series", |b| b.iter(|| black_box(align::align(&[&sorted, &other], None))));

    // What one cache write and one cache read cost apart from their I/O: twelve monthly
    // Parquet objects, zstd level 3.
    group.throughput(Throughput::Elements(sorted.len() as u64));
    let parts = cache::encode(&sorted).unwrap_or_else(|e| panic!("the fixture cannot be encoded: {e}"));
    group.bench_function("cache_encode", |b| b.iter(|| black_box(cache::encode(&sorted))));
    group.bench_function("cache_decode", |b| b.iter(|| black_box(cache::decode(&sorted.meta.id, &parts))));
    group.finish();
}

criterion_group! {
    name = benches;
    // Kernels of 0.1 to 5 ms: three seconds and fifty samples each keep the whole file to a
    // few minutes with intervals of a few percent.
    config = Criterion::default().measurement_time(Duration::from_secs(3)).sample_size(50);
    targets = checks, kernels
}
criterion_main!(benches);
