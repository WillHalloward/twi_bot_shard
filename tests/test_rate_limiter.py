"""RateLimiter.acquire must never wait forever."""

import asyncio


async def test_every_waiter_gets_a_token() -> None:
    from utils.http_client import RateLimiter

    limiter = RateLimiter(requests_per_second=200, burst_size=2)

    async with asyncio.timeout(5):
        await asyncio.gather(*(limiter.acquire("example.com") for _ in range(40)))


async def test_requests_beyond_the_burst_are_slowed_down() -> None:
    from utils.http_client import RateLimiter

    limiter = RateLimiter(requests_per_second=50, burst_size=1)
    loop = asyncio.get_running_loop()

    start = loop.time()
    async with asyncio.timeout(5):
        for _ in range(6):
            await limiter.acquire("example.com")

    # 1 from the burst, then 5 more at 50 per second.
    assert loop.time() - start >= 0.08
