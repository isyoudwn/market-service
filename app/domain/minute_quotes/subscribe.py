import asyncio
import websockets
import json
from app.infra.redis_client import redis_client
from app.domain.minute_quotes.tick_to_candle import on_tick

WS_URL = "ws://ops.koreainvestment.com:21000"

IDX_SYMBOL = 0
IDX_TIME = 1
IDX_PRICE = 2
IDX_CHANGE_RATE = 5
IDX_CNTG_VOL = 12
IDX_ACML_VOL = 13
IDX_ACML_TR_PBMN = 14
IDX_CTTR = 18


def _to_int(v):
    return int(v) if v else 0


def _to_float(v):
    return float(v) if v else None


def parse_ccnl_message(raw: str) -> list[dict]:
    _, tr_id, count, payload = raw.split("|", 3)
    if tr_id != "H0STCNT0":
        return []

    fields = payload.split("^")
    n = int(count) if count.isdigit() and int(count) > 0 else 1
    per_record = len(fields) // n

    ticks = []
    for i in range(n):
        f = fields[i * per_record : (i + 1) * per_record]
        ticks.append(
            {
                "symbol": f[IDX_SYMBOL],
                "tick_time": f[IDX_TIME],
                "price": float(f[IDX_PRICE]),
                "volume": _to_int(f[IDX_CNTG_VOL]),
                "cumulative_volume": _to_int(f[IDX_ACML_VOL]),
                "cumulative_value": _to_int(f[IDX_ACML_TR_PBMN]),
                "tick_strength": _to_float(f[IDX_CTTR]),
                "change_rate": _to_float(f[IDX_CHANGE_RATE]),
            }
        )
    return ticks


async def start_multi_subscribe(symbols):
    approval_key = redis_client.get("kis:admin:approval-key")
    if not approval_key:
        raise RuntimeError("approval_key가 Redis에 없습니다 (실서버 키 필요)")

    print("실서버 WebSocket 실시간 구독 시작", flush=True)

    while True:
        try:
            async with websockets.connect(
                WS_URL, ping_interval=25, ping_timeout=15
            ) as ws:
                print("실서버 연결 성공", flush=True)

                # 구독 요청
                for symbol in symbols:
                    msg = {
                        "header": {
                            "approval_key": approval_key,
                            "custtype": "P",
                            "tr_type": "1",
                            "content-type": "utf-8",
                        },
                        "body": {"input": {"tr_id": "H0STCNT0", "tr_key": symbol}},
                    }
                    await ws.send(json.dumps(msg))
                    print(f"[{symbol}] 구독 요청 전송 완료", flush=True)
                    await asyncio.sleep(0.25)

                print("모든 종목 구독 완료 — tick 대기 중...", flush=True)

                # 수신 루프
                while True:
                    raw = await ws.recv()

                    if raw.startswith("{"):
                        print(f"서버 응답: {raw}", flush=True)
                        continue

                    try:
                        ticks = parse_ccnl_message(raw)
                    except Exception as e:
                        print(f"[PARSE ERROR] {e} / raw={raw[:120]!r}", flush=True)
                        continue

                    for tick in ticks:
                        print(
                            f"[{tick['symbol']}] {tick['tick_time']} | 가격={tick['price']:,.0f} | 체결강도={tick['tick_strength']} | 등락률={tick['change_rate']}",
                            flush=True,
                        )
                        try:
                            on_tick(**tick)
                        except Exception as e:
                            print(f"[TICK ERROR] {tick['symbol']}: {e}", flush=True)

        except Exception as e:
            print(f"WebSocket 연결 끊김 ({e}) → 5초 후 재시도", flush=True)
            await asyncio.sleep(5)
