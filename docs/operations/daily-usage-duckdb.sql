-- Daily usage analysis over Thunder Forge JSONL logs.
-- Required parameter: period (YYYY-MM-DD), set via:
--   set variable period = '2026-06-02';
-- Read it as getvariable('period'); the quotes matter, or DuckDB binds 2026-06-02 as an integer.
-- The node id is the part of `olla_endpoint` before the first `-omlx-`, the rule the code uses.
-- The per-node recipes leave out every row without an endpoint, and that is routine: a catalogue
-- listing, a rejection before routing, or a request the edge answered itself is written with an empty
-- `olla_endpoint` and bucketed as `unknown` by `usage report`. So recipes 2 and 4 sum below an
-- unfiltered `requests.by_node` on any day with such traffic. An endpoint that carries no `-omlx-` marker is its
-- own node in the code and no node here; only that shape needs a hand-written log.
-- The recipes also count every client and every model, while `usage report` drops
-- `operations.usage.exclude_models` and, when `exclude_unauthenticated` is set, the
-- `unauthenticated` client, so a scanner hit or a MarkItDown call shows up here and not there.

-- 1) requests by user
with request_rows as (
    select
        cast(timestamp as timestamp) as ts,
        client_id,
        trim(regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)) as node_id,
        model,
        cast(latency_ms as bigint) as latency_ms
    from read_json_auto('logs/tf-edge-access.jsonl', ignore_errors=true)
    where cast(timestamp as date) = cast(getvariable('period') as date)
)
select
    client_id,
    count(*) as requests,
    sum(latency_ms) as consumed_ms
from request_rows
group by client_id
order by requests desc, client_id;

-- 2) requests by node
with request_rows as (
    select
        cast(timestamp as timestamp) as ts,
        client_id,
        trim(regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)) as node_id,
        model,
        cast(latency_ms as bigint) as latency_ms
    from read_json_auto('logs/tf-edge-access.jsonl', ignore_errors=true)
    where cast(timestamp as date) = cast(getvariable('period') as date)
)
select
    node_id,
    count(*) as requests,
    sum(latency_ms) as consumed_ms
from request_rows
where node_id <> ''
group by node_id
order by requests desc, node_id;

-- 3) requests by hour with model and user split
with request_rows as (
    select
        cast(timestamp as timestamp) as ts,
        client_id,
        trim(regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)) as node_id,
        model,
        cast(latency_ms as bigint) as latency_ms
    from read_json_auto('logs/tf-edge-access.jsonl', ignore_errors=true)
    where cast(timestamp as date) = cast(getvariable('period') as date)
),
hour_counts as (
    select
        strftime(ts, '%H') as hour,
        count(*) as requests,
        sum(latency_ms) as consumed_ms
    from request_rows
    group by strftime(ts, '%H')
),
model_agg as (
    select
        hour,
        string_agg(model || ':' || cardinality, ', ' order by cardinality desc, model) as by_model
    from (
        select strftime(ts, '%H') as hour, model, count(*) as cardinality
        from request_rows
        where model <> ''
        group by strftime(ts, '%H'), model
    )
    group by hour
),
user_agg as (
    select
        hour,
        string_agg(client_id || ':' || cardinality, ', ' order by cardinality desc, client_id) as by_user
    from (
        select strftime(ts, '%H') as hour, client_id, count(*) as cardinality
        from request_rows
        group by strftime(ts, '%H'), client_id
    )
    group by hour
)
select
    h.hour,
    h.requests,
    h.consumed_ms,
    m.by_model,
    u.by_user
from hour_counts h
left join model_agg m using (hour)
left join user_agg u using (hour)
order by h.hour;

-- 4) requests by node and hour bucket
with request_rows as (
    select
        cast(timestamp as timestamp) as ts,
        client_id,
        trim(regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)) as node_id,
        model,
        cast(latency_ms as bigint) as latency_ms
    from read_json_auto('logs/tf-edge-access.jsonl', ignore_errors=true)
    where cast(timestamp as date) = cast(getvariable('period') as date)
)
select
    node_id,
    strftime(ts, '%H') as hour,
    count(*) as requests
from request_rows
where node_id <> ''
group by node_id, strftime(ts, '%H')
order by node_id, hour;

-- 5) requests by model
with request_rows as (
    select
        cast(timestamp as timestamp) as ts,
        client_id,
        trim(regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)) as node_id,
        model,
        cast(latency_ms as bigint) as latency_ms
    from read_json_auto('logs/tf-edge-access.jsonl', ignore_errors=true)
    where cast(timestamp as date) = cast(getvariable('period') as date)
)
select
    model,
    count(*) as requests,
    sum(latency_ms) as consumed_ms
from request_rows
where model <> ''
group by model
order by requests desc, model;

-- 6) node hot-loaded model summary from snapshots
select
    node_id,
        count(*) as samples,
        round(avg(cast(hot_loaded_count as double)), 2) as hot_loaded_avg,
        max(cast(hot_loaded_count as bigint)) as hot_loaded_max
from read_json_auto('logs/tf-node-metrics.jsonl', ignore_errors=true)
where cast(timestamp as date) = cast(getvariable('period') as date)
group by node_id
order by node_id;