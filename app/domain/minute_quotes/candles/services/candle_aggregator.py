from datetime import datetime, timedelta
from collections import defaultdict
from app.domain.minute_quotes.candles.services.candle_storage import push_candle
from app.domain.minute_quotes.candles.services.indicator_calculator import (
    calculate_and_save_indicators,
)
from app.infra.kafka_producer import producer, delivery_report
import json

AGG_RULES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}
aggregate_cache = defaultdict(list)
last_bucket_time = {}


def parse_time_flexible(t_str: str):
    """'2025-10-13T13:22:00' 또는 '202510131322' 둘 다 처리"""
    try:
        if "T" in t_str:
            return datetime.fromisoformat(t_str)
        return datetime.strptime(t_str, "%Y%m%d%H%M")
    except Exception as e:
        print(f"[TIME PARSE ERROR] {e} / t={t_str}", flush=True)
        return None


def bucket_start(dt: datetime, minutes: int) -> datetime:
    minute_of_day = dt.hour * 60 + dt.minute
    start = minute_of_day - (minute_of_day % minutes)
    return dt.replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)


def build_aggregate(bucket_time: datetime, candles: list) -> dict:
    agg = {
        "t": bucket_time.isoformat(),
        "o": candles[0]["o"],
        "h": max(c["h"] for c in candles),
        "l": min(c["l"] for c in candles),
        "c": candles[-1]["c"],
        "v": sum(c["v"] for c in candles),
    }

    last = candles[-1]
    for k in ("cumulative_volume", "cumulative_value", "change_rate"):
        if last.get(k) is not None:
            agg[k] = last[k]

    strengths = [
        c["tick_strength"] for c in candles if c.get("tick_strength") is not None
    ]
    if strengths:
        agg["tick_strength"] = sum(strengths) / len(strengths)

    return agg


def emit_aggregate(symbol: str, tf: str, bucket_time: datetime, candles: list):
    agg = build_aggregate(bucket_time, candles)

    push_candle(symbol, tf, agg)

    topic = f"candles.{symbol}.{tf}"
    producer.produce(
        topic,
        value=json.dumps(agg, ensure_ascii=False),
        callback=delivery_report,
    )
    producer.poll(0)
    print(f"[Kafka →] {topic}: {agg}", flush=True)

    try:
        calculate_and_save_indicators(symbol, tf)
    except Exception as e:
        print(f"⚠️  지표 계산 에러 [{symbol}:{tf}]: {e}", flush=True)


def aggregate_to_higher_timeframes(symbol: str, candle_1m: dict):
    candle_dt = parse_time_flexible(candle_1m["t"])
    if not candle_dt:
        return

    for tf, minutes in AGG_RULES.items():
        cache_key = (symbol, tf)
        bucket_time = bucket_start(candle_dt, minutes)
        prev_bucket = last_bucket_time.get(cache_key)

        if prev_bucket is not None and bucket_time < prev_bucket:
            continue

        if prev_bucket != bucket_time:
            pending = aggregate_cache[cache_key]
            if pending and prev_bucket is not None:
                emit_aggregate(symbol, tf, prev_bucket, list(pending))
            pending.clear()
            last_bucket_time[cache_key] = bucket_time

        aggregate_cache[cache_key].append(candle_1m)

        is_last_minute = candle_dt + timedelta(minutes=1) >= bucket_time + timedelta(
            minutes=minutes
        )
        if is_last_minute:
            emit_aggregate(symbol, tf, bucket_time, list(aggregate_cache[cache_key]))
            aggregate_cache[cache_key].clear()
