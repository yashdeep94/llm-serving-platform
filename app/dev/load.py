"""Local load generator. Development only -- the graded load test is Artillery.

    python dev/load.py <seconds> <requests_per_second>

Prints a tally of outcomes. What to look for is not the success count but the
SHAPE of the failures: `at_capacity` means admission control shed the request
by choice, `rate_limited` means the token bucket fired, and a 504 or a timeout
means something got away from us.
"""
import asyncio, httpx, sys, time
async def one(c, i):
    try:
        r = await c.post("http://localhost:8000/v1/chat",
                         json={"messages":[{"role":"user","content":f"question {i} about capacity"}],
                               "max_tokens":120}, timeout=120)
        return r.status_code, (r.json().get("error") if r.status_code!=200 else None)
    except Exception as e:
        return 0, type(e).__name__
async def main():
    dur = float(sys.argv[1]); rate = float(sys.argv[2])
    end = time.time()+dur
    tasks=[]; i=0
    async with httpx.AsyncClient() as c:
        while time.time()<end:
            tasks.append(asyncio.create_task(one(c,i))); i+=1
            await asyncio.sleep(1/rate)
        res = await asyncio.gather(*tasks)
    from collections import Counter
    print(Counter(res))
asyncio.run(main())
