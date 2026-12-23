"""Feeds over HTTPS (docs/NEWS.md).

The addresses are the owner's, from his file. A feed may send the reader on to another
address of the same site, over HTTPS, a few times; anywhere else it is not followed, so an
outlet cannot point this machine at an address the owner did not name. A document is read
up to a size and no further, counted after it is unpacked.
"""

from urllib.parse import urljoin

import httpx

from core.facts.sources import site_of
from core.news.feeds import Fetched
from core.news.models import MAX_URL_CHARS

TIMEOUT_S = 15.0
MAX_BYTES = 3_000_000
MAX_HOPS = 3
OK = 200
# Said plainly: this is one person's reader, and an outlet may refuse it.
USER_AGENT = "agent-factory/1.0 (personal feed reader)"
ACCEPT = "application/rss+xml, application/atom+xml, application/xml, text/xml"


class HttpFeeds:
    """What the markets are read with as well, which are other documents of the same web
    (integrations/markets/sources.py)."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        user_agent: str = USER_AGENT,
        accept: str = ACCEPT,
        max_bytes: int = MAX_BYTES,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self._http = http
        self._headers = {"User-Agent": user_agent, "Accept": accept}
        self._max_bytes = max_bytes
        self._timeout_s = timeout_s

    async def read(self, url: str) -> Fetched:
        site = site_of(url)
        try:
            for _ in range(MAX_HOPS + 1):
                async with self._http.stream(
                    "GET",
                    url,
                    headers=self._headers,
                    follow_redirects=False,
                    timeout=self._timeout_s,
                ) as response:
                    if response.is_redirect:
                        onward = urljoin(url, response.headers.get("location", ""))
                        same_site = onward.startswith("https://") and site_of(onward) == site
                        if not same_site or len(onward) > MAX_URL_CHARS:
                            return Fetched(problem="moved_elsewhere")
                        url = onward
                        continue
                    if response.status_code != OK:
                        return Fetched(problem=f"http_{response.status_code}")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > self._max_bytes:
                            return Fetched(problem="too_large")
                    return Fetched(body=bytes(body))
        except httpx.TimeoutException:
            return Fetched(problem="timed_out")
        except (httpx.HTTPError, httpx.InvalidURL):
            return Fetched(problem="unreachable")
        return Fetched(problem="moved_too_often")
