"""Fetch fundamentals for every requested listing using Yahoo's public quote session."""
import http.cookiejar
import json
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener


BATCH_SIZE = 200
HEADERS = {"User-Agent": "Mozilla/5.0"}


class YahooQuotes:
    def __init__(self):
        # Anonymous public cookies, held only in memory. No personal login is used.
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        try:
            with self.opener.open(Request("https://fc.yahoo.com", headers=HEADERS), timeout=15):
                pass
        except HTTPError as exc:
            exc.close()
            if exc.code != 404:
                raise OSError(f"Yahoo public session returned HTTP {exc.code}") from None
        try:
            with self.opener.open(Request("https://query1.finance.yahoo.com/v1/test/getcrumb",
                                          headers=HEADERS), timeout=15) as response:
                self.crumb = response.read().decode().strip()
        except HTTPError as exc:
            exc.close()
            raise OSError(f"Yahoo public session returned HTTP {exc.code}") from None
        if not self.crumb or len(self.crumb) > 256 or any(c.isspace() for c in self.crumb) or '<' in self.crumb:
            raise ValueError("Yahoo returned an invalid public session token")

    def quotes(self, symbols):
        params = dict(symbols=','.join(symbols), crumb=self.crumb, formatted="false")
        url = "https://query1.finance.yahoo.com/v7/finance/quote?" + urlencode(params)
        try:
            with self.opener.open(Request(url, headers=HEADERS), timeout=15) as response:
                data = json.load(response)["quoteResponse"]
        except HTTPError as exc:
            exc.close()
            # Never include the session token or request URL in a saved error.
            raise OSError(f"Yahoo quote batch returned HTTP {exc.code}") from None
        if data.get("error") or not isinstance(data.get("result"), list):
            raise ValueError("Yahoo quote batch returned an invalid result")
        return data["result"]


def yahoo_fundamentals(symbols, progress=None):
    from market_scan import positive_amount
    symbols = sorted(symbols)
    if not symbols:
        return {}
    session = YahooQuotes()
    fundamentals = {}
    for offset in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[offset:offset+BATCH_SIZE]
        requested = set(batch)
        for quote in session.quotes(batch):
            symbol = quote["symbol"].replace(".", "-")
            if symbol not in requested:
                raise ValueError("Yahoo returned an unrequested stock identity")
            cap = positive_amount(quote.get("marketCap"))
            price = positive_amount(quote.get("regularMarketPrice"))
            if quote.get("quoteType") == "EQUITY" and quote.get("currency") == "USD" and cap and price:
                fundamentals[symbol] = (cap, price)
        if progress:
            progress(min(offset+BATCH_SIZE, len(symbols)), len(symbols))
    if not fundamentals:
        raise ValueError("Yahoo returned no usable equity fundamentals")
    return fundamentals
