"""Convert Google Borg 2019 cluster trace shards into rcwa canonical Parquet."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from rcwa.model import POLARS_CANONICAL_SCHEMA

# Borg 2019 trace epoch (May 1, 2019 UTC) and sentinel bound
BORG_EPOCH_MS = int(datetime(2019, 5, 1, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)
MAX_VALID_US = 2**62

# Scale normalized [0, 1] Borg cell units to physical core / MiB units
DEFAULT_SCALE_CPUS = 128.0
DEFAULT_SCALE_MEM_MB = 524288.0  # 512 GiB


def convert_borg2019(
    events_path: Path | str,
    usage_path: Path | str,
    output_path: Path | str,
    scale_cpus: float = DEFAULT_SCALE_CPUS,
    scale_mem_mb: float = DEFAULT_SCALE_MEM_MB,
    require_usage: bool = True,
) -> pl.DataFrame:
    """Join Borg 2019 instance_events and instance_usage into canonical Parquet."""
    ev = pl.read_parquet(events_path)
    us = pl.read_parquet(usage_path)

    # Filter out INT64_MAX sentinel timestamps
    ev_valid = ev.filter(pl.col("time") < MAX_VALID_US)

    # Aggregate lifecycle timestamps and resource requests per (collection_id, instance_index)
    ev_agg = (
        ev_valid.sort("time")
        .group_by(["collection_id", "instance_index"])
        .agg(
            [
                pl.col("time").filter(pl.col("type") == 0).min().alias("submit_us"),
                pl.col("time").filter(pl.col("type") == 3).min().alias("start_us"),
                pl.col("time").filter(pl.col("type").is_in([4, 5, 6, 7, 8])).max().alias("end_us"),
                pl.col("time").min().alias("first_us"),
                pl.col("time").max().alias("last_us"),
                pl.col("type")
                .filter(pl.col("type").is_in([4, 5, 6, 7, 8]))
                .last()
                .alias("term_type"),
                pl.col("type").last().alias("last_type"),
                pl.col("resource_request")
                .struct.field("cpus")
                .drop_nulls()
                .last()
                .alias("req_cpu_norm"),
                pl.col("resource_request")
                .struct.field("memory")
                .drop_nulls()
                .last()
                .alias("req_mem_norm"),
                pl.col("scheduling_class").last().alias("sched_class"),
                pl.col("priority").last().alias("priority"),
                pl.col("machine_id").drop_nulls().last().alias("machine_id"),
            ]
        )
    )

    # Aggregate CPU-seconds and peak memory from usage windows
    us_agg = (
        us.filter((pl.col("start_time") < MAX_VALID_US) & (pl.col("end_time") < MAX_VALID_US))
        .with_columns(
            ((pl.col("end_time") - pl.col("start_time")).clip(lower_bound=0) / 1_000_000.0).alias(
                "win_s"
            ),
            pl.col("average_usage").struct.field("cpus").fill_null(0.0).alias("avg_cpu_norm"),
            pl.col("maximum_usage").struct.field("memory").fill_null(0.0).alias("max_mem_norm"),
        )
        .group_by(["collection_id", "instance_index"])
        .agg(
            [
                (pl.col("avg_cpu_norm") * pl.col("win_s")).sum().alias("cpu_norm_s"),
                pl.col("max_mem_norm").max().alias("max_mem_norm"),
                pl.col("win_s").sum().alias("usage_win_s"),
            ]
        )
    )

    join_how = "inner" if require_usage else "left"
    joined = ev_agg.join(us_agg, on=["collection_id", "instance_index"], how=join_how)

    # Resolve effective submit/start/end in microseconds
    joined = joined.with_columns(
        pl.coalesce([pl.col("submit_us"), pl.col("first_us"), pl.lit(0)]).alias("eff_submit_us"),
        pl.coalesce([pl.col("start_us"), pl.col("submit_us"), pl.col("first_us")]).alias(
            "eff_start_us"
        ),
        pl.coalesce([pl.col("end_us"), pl.col("last_us")]).alias("eff_end_us"),
    )

    # Map Borg terminal event types to canonical 10-state JobState
    state_expr = (
        pl.when(pl.col("term_type") == 6)
        .then(pl.lit("COMPLETED"))
        .when(pl.col("term_type") == 5)
        .then(pl.lit("FAILED"))
        .when(pl.col("term_type") == 4)
        .then(pl.lit("PREEMPTED"))
        .when(pl.col("term_type") == 7)
        .then(pl.lit("CANCELLED"))
        .when(pl.col("term_type") == 8)
        .then(pl.lit("NODE_FAIL"))
        .when(pl.col("last_type").is_in([3, 10]))
        .then(pl.lit("RUNNING"))
        .when(pl.col("last_type").is_in([0, 1, 2, 9]))
        .then(pl.lit("PENDING"))
        .otherwise(pl.lit("COMPLETED"))
    )

    # Derive wait_s, run_s, scaled CPUs, and scaled memory
    df = joined.with_columns(
        (
            pl.col("collection_id").cast(pl.String)
            + pl.lit("_")
            + pl.col("instance_index").cast(pl.String)
        ).alias("job_id"),
        pl.col("collection_id").cast(pl.String).alias("parent_job_id"),
        pl.lit("borg2019").alias("source"),
        (pl.lit("sched_") + pl.col("sched_class").fill_null(0).cast(pl.String)).alias("user"),
        (pl.lit("prio_") + pl.col("priority").fill_null(0).cast(pl.String)).alias("account"),
        (pl.lit("class_") + pl.col("sched_class").fill_null(0).cast(pl.String)).alias("partition"),
        (pl.lit("col_") + pl.col("collection_id").cast(pl.String)).alias("job_name"),
        pl.col("collection_id").cast(pl.String).alias("command_hash"),
        pl.lit(None, dtype=pl.String).alias("input_hash"),
        (pl.lit(BORG_EPOCH_MS) + (pl.col("eff_submit_us") // 1000))
        .cast(pl.Datetime("ms", "UTC"))
        .alias("submit_time"),
        (pl.lit(BORG_EPOCH_MS) + (pl.col("eff_start_us") // 1000))
        .cast(pl.Datetime("ms", "UTC"))
        .alias("start_time"),
        (pl.lit(BORG_EPOCH_MS) + (pl.col("eff_end_us") // 1000))
        .cast(pl.Datetime("ms", "UTC"))
        .alias("end_time"),
        ((pl.col("eff_start_us") - pl.col("eff_submit_us")).clip(lower_bound=0) // 1_000_000)
        .cast(pl.Int64)
        .alias("wait_s"),
        pl.max_horizontal(
            ((pl.col("eff_end_us") - pl.col("eff_start_us")).clip(lower_bound=0) // 1_000_000),
            pl.col("usage_win_s").fill_null(0.0).round(0).cast(pl.Int64),
        )
        .cast(pl.Int64)
        .alias("run_s"),
        state_expr.alias("state"),
        pl.lit(None, dtype=pl.Int32).alias("exit_code"),
        (pl.col("req_cpu_norm").fill_null(0.0) * scale_cpus)
        .ceil()
        .clip(lower_bound=1)
        .cast(pl.Int32)
        .alias("req_cpus"),
        (pl.col("req_cpu_norm").fill_null(0.0) * scale_cpus)
        .ceil()
        .clip(lower_bound=1)
        .cast(pl.Int32)
        .alias("alloc_cpus"),
        (pl.col("cpu_norm_s") * scale_cpus).cast(pl.Float64).alias("cpu_time_used_s"),
        (pl.col("req_mem_norm") * scale_mem_mb)
        .round(0)
        .clip(lower_bound=1)
        .cast(pl.Int64)
        .alias("req_mem_mb"),
        (pl.col("max_mem_norm") * scale_mem_mb)
        .round(0)
        .clip(lower_bound=0)
        .cast(pl.Int64)
        .alias("max_rss_mb"),
        pl.lit(0, dtype=pl.Int32).alias("req_gpus"),
        pl.lit(0, dtype=pl.Int32).alias("alloc_gpus"),
        pl.lit(1, dtype=pl.Int32).alias("nodes"),
        pl.col("machine_id").cast(pl.String).alias("node_list"),
    ).with_columns(
        (pl.col("alloc_cpus").cast(pl.Int64) * pl.col("run_s"))
        .clip(lower_bound=0)
        .alias("reserved_core_s"),
        (pl.col("req_mem_mb") * pl.col("run_s")).clip(lower_bound=0).alias("reserved_mem_mb_s"),
    )

    canonical = df.select([pl.col(c).cast(dtype) for c, dtype in POLARS_CANONICAL_SCHEMA.items()])

    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_parquet(out_p)
    return canonical


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Borg 2019 shards to rcwa canonical Parquet."
    )
    parser.add_argument(
        "--events",
        default="data/raw/google_borg_2019/instance_events-000000000000.parquet.gz",
    )
    parser.add_argument(
        "--usage",
        default="data/raw/google_borg_2019/instance_usage-000000000000.parquet.gz",
    )
    parser.add_argument(
        "--output",
        default="data/out/borg2019/canonical.parquet",
    )
    args = parser.parse_args()
    df = convert_borg2019(args.events, args.usage, args.output)
    print(f"Wrote {df.height} canonical Borg 2019 records to {args.output}")


if __name__ == "__main__":
    main()
