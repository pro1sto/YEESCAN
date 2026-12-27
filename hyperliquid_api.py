import aiohttp


class HyperliquidAPI:
    URL = "https://api.hyperliquid.xyz/info"

    def __init__(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"Content-Type": "application/json", "User-Agent": "WhaleAI/2.0"}
        )

    async def clearinghouse_state(self, address):
        async with self.session.post(self.URL, json={
            "type": "clearinghouseState",
            "user": address
        }) as response:
            if response.status != 200:
                body = await response.text()
                raise RuntimeError(f"Hyperliquid HTTP {response.status}: {body[:200]}")
            data = await response.json()
            if not isinstance(data, dict) or "assetPositions" not in data:
                raise RuntimeError("Неожиданный ответ clearinghouseState")
            return data

    @staticmethod
    def parse_positions(state):
        positions = []
        for item in state.get("assetPositions", []):
            p = item.get("position", item)
            try:
                szi = float(p.get("szi", 0) or 0)
                if abs(szi) < 1e-12:
                    continue
                notional = abs(float(p.get("positionValue", 0) or 0))
                entry = float(p.get("entryPx", 0) or 0)
                pnl = float(p.get("unrealizedPnl", 0) or 0)
                positions.append({
                    "coin": str(p.get("coin", "UNKNOWN")),
                    "szi": szi,
                    "notional": notional,
                    "entry": entry,
                    "pnl": pnl
                })
            except (TypeError, ValueError):
                continue
        return positions

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
