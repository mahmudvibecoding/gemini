"""Times one short Gemini question through each proxy given on stdin (one per line)"""
import asyncio
import json
import random
import sys
import time

import gemini
from curl_cffi import AsyncSession

QUESTION = "Answer with one word: what is the capital of France?"


async def one(proxy):
    async with AsyncSession(impersonate="chrome", timeout=120, proxy=proxy, verify=False) as session:
        start = time.monotonic()
        try:
            page = await session.get(gemini.APP, headers=gemini.LANGUAGE)
            values = json.loads(gemini.WIZ.search(page.text).group(1))
            inner = [[QUESTION, 0, None, None, None, None, 0], ["en-US"], ["", "", "", None, None, None, None, None, None, ""]]
            url = (f"{gemini.STREAM}?bl={values['cfb2h']}&f.sid={values['FdrFJe']}&hl=en-US"
                   f"&_reqid={random.randint(100000, 999999)}&rt=c")
            asked = time.monotonic()
            response = await session.post(url, data={"f.req": json.dumps([None, json.dumps(inner)])}, headers=gemini.HEADERS)
            return f"{proxy.rsplit('/', 1)[-1]}: page {asked - start:.1f} s, short answer {time.monotonic() - asked:.1f} s, HTTP {response.status_code}"
        except Exception as error:  # noqa: BLE001
            return f"{proxy.rsplit('/', 1)[-1]}: {type(error).__name__} after {time.monotonic() - start:.1f} s"


async def main():
    proxies = [line.strip() for line in sys.stdin if line.strip()]
    for line in await asyncio.gather(*(one(proxy) for proxy in proxies)):
        print(line, flush=True)


asyncio.run(main())
