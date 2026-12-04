import json
import pymysql
from datetime import datetime
from decimal import Decimal
from apscheduler.schedulers.background import BackgroundScheduler
from app.infra.redis_client import redis_client
from app.infra.mariadb_sync_connection import get_raw_connection

SYMBOLS = [
    "005930",
    "000660",
    "035420",
    "005380",
    "051910",
    "006400",
    "035720",
    "000270",
    "068270",
    "207940",
    "005490",
    "066570",
    "012330",
    "000810",
    "015760",
    "259960",
    "086520",
    "247540",
    "034730",
    "018260",
]
TIMEFRAMES = ["1m", "5m", "15m", "1h", "4h"]


def get_last_db_time(cursor, symbol, timeframe):
    cursor.execute(
        "SELECT MAX(t) FROM candle WHERE symbol=%s AND timeframe=%s",
        (symbol, timeframe),
    )
    result = cursor.fetchone()[0]
    return result


def parse_candle_time(t_str):
    if not t_str:
        return None
    try:
        return datetime.fromisoformat(t_str)
    except ValueError:
        pass
    try:
        return datetime.strptime(t_str, "%Y%m%d%H%M")
    except ValueError:
        return None


def insert_candles(conn, symbol, timeframe, candles):
    if not candles:
        return

    values = []
    for c in candles:
        t = parse_candle_time(c.get("t"))
        if t is None:
            print(f"[WARN] 시간 파싱 실패 ({c.get('t')})")
            continue

        values.append(
            (
                t,
                symbol,
                timeframe,
                c["o"],
                c["h"],
                c["l"],
                c["c"],
                c["v"],
                c.get("tick_strength"),
                c.get("cumulative_volume"),
                c.get("cumulative_value"),
                c.get("change_rate"),
            )
        )

    if not values:
        return

    sql = """
    INSERT INTO candle (
        t, symbol, timeframe, open, high, low, close, volume,
        tick_strength, cumulative_volume, cumulative_value, change_rate
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON DUPLICATE KEY UPDATE
        close=VALUES(close),
        high=GREATEST(high, VALUES(high)),
        low=LEAST(low, VALUES(low)),
        volume=VALUES(volume)
    """

    with conn.cursor() as cursor:
        cursor.executemany(sql, values)
        conn.commit()
        print(f"[DB] {symbol}-{timeframe}: {cursor.rowcount} rows bulk inserted ✅")


def flush_redis_to_db():
    print(f"\n[Scheduler] flush_redis_to_db 실행 ({datetime.now().isoformat()})")

    with get_raw_connection() as conn:
        for symbol in SYMBOLS:
            for tf in TIMEFRAMES:
                key = f"C:{symbol}:{tf}"
                offset_key = f"{key}:last_flushed"

                try:
                    candles_raw = redis_client.lrange(key, 0, -1)
                    if not candles_raw:
                        continue

                    candles = []
                    for raw in candles_raw:
                        c = json.loads(raw)
                        c_time = parse_candle_time(c.get("t"))
                        if c_time is None:
                            print(f"[WARN] {key} 시간 파싱 실패 ({c.get('t')})")
                            continue
                        candles.append((c_time, c))

                    offset_str = redis_client.get(offset_key)

                    if isinstance(offset_str, bytes):
                        offset_str = offset_str.decode()
                    offset_time = (
                        datetime.fromisoformat(offset_str) if offset_str else None
                    )

                    if offset_time:
                        new_candles = [
                            (t, c) for t, c in candles if t > offset_time
                        ]
                    else:
                        with conn.cursor() as cursor:
                            db_last = get_last_db_time(cursor, symbol, tf)
                        new_candles = [
                            (t, c) for t, c in candles if not db_last or t > db_last
                        ]

                    if not new_candles:
                        continue

                    insert_candles(conn, symbol, tf, [c for _, c in new_candles])

                    latest_time = max(t for t, _ in new_candles)
                    redis_client.set(offset_key, latest_time.isoformat())
                    print(f"[Offset 갱신] {offset_key} → {latest_time}")

                except Exception as e:
                    print(f"[ERROR] {symbol}-{tf} flush 실패: {e}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    continue

    print("[Scheduler] Redis → DB Flush 완료")


def preload_from_db(symbol, timeframe, limit=200):
    with get_raw_connection() as conn:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute(
                """
                SELECT t, open AS o, high AS h, low AS l, close AS c, volume AS v,
                       tick_strength, cumulative_volume, cumulative_value, change_rate
                FROM candle
                WHERE symbol=%s AND timeframe=%s
                ORDER BY t DESC
                LIMIT %s
                """,
                (symbol, timeframe, limit),
            )
            rows = cursor.fetchall()

    if not rows:
        print(f"[Preload] No data found for {symbol}:{timeframe}")
        return

    key = f"C:{symbol}:{timeframe}"
    pipe = redis_client.pipeline()
    for row in rows:
        if isinstance(row["t"], datetime):
            row["t"] = row["t"].isoformat()
        for k, v in row.items():
            if isinstance(v, Decimal):
                row[k] = float(v)
        pipe.lpush(key, json.dumps(row))
    pipe.ltrim(key, 0, limit - 1)
    pipe.execute()
    print(f"[Preload] {symbol}:{timeframe} {len(rows)} candles loaded to Redis ✅")


def start_scheduler():
    scheduler = BackgroundScheduler()
    scheduler.add_job(flush_redis_to_db, "interval", minutes=5)
    scheduler.start()
    print("[Scheduler] Redis → DB Flush 스케줄러 시작됨 (5분 간격)")


if __name__ == "__main__":
    for s in SYMBOLS:
        for tf in TIMEFRAMES:
            preload_from_db(s, tf)
    print("[Init] Redis Warm-up 완료 (모든 심볼 + 모든 타임프레임 로드)")

    start_scheduler()

    import time

    while True:
        time.sleep(60)
