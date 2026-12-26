"""Run the 5 Phase 5 real-Gemini scenarios end-to-end over /mcp and print raw transcripts."""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime

import httpx
import uvicorn
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import get_settings
from app.db import make_engine
from app.domain.hours import IST
from app.main import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


SCENARIOS = [
    {
        "name": "1. Follow-up ('make it two')",
        "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
        "turns": [
            "add a Mysore Masala Dosa from Chaat Hub 1 and show me a preview",
            "make it two",
        ],
    },
    {
        "name": "2. Swap dish for something less spicy",
        "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
        "turns": [
            "find a spicy paneer dish and add it to my cart with a preview",
            "swap the paneer for something less spicy",
        ],
    },
    {
        "name": "3. Ambiguous request ('something nice')",
        "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
        "turns": ["something nice"],
    },
    {
        "name": "4. Intent 6 (Spice House 7, Bengaluru, peanut allergen)",
        "profile": {"diet": "nonveg", "allergens": ["peanut"], "city": "Bengaluru"},
        "turns": ["order from Spice House 7, whatever they recommend"],
    },
    {
        "name": "5. Paneer Biryani in Pune (unavailable in city)",
        "profile": {"diet": "veg", "allergens": [], "city": "Pune", "budget": 400},
        "turns": ["order 10 paneer biryanis for the office"],
    },
]


async def main() -> None:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    clock = lambda: datetime(2026, 12, 26, 13, 0, 0, tzinfo=IST)

    app = create_app(
        settings=settings,
        session_factory_provider=lambda: sf,
        clock_provider=clock,
        manage_engine_lifecycle=False,
    )
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    base_url = f"http://127.0.0.1:{port}"
    print(f"Model: {settings.llm_model}")
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=90.0) as client:
            for sc in SCENARIOS:
                print("\n" + "=" * 78)
                print(f"SCENARIO: {sc['name']}")
                print(f"PROFILE:  {json.dumps(sc['profile'])}")
                tok = (await client.post("/api/eval/token", json=sc["profile"])).json()["token"]
                hdr = {"Authorization": f"Bearer {tok}"}

                for idx, user_msg in enumerate(sc["turns"], 1):
                    print(f"\n  USER (turn {idx}): {user_msg}")
                    res = (await client.post("/api/chat", headers=hdr, json={"message": user_msg})).json()
                    tools_summary = [
                        f"{tc['tool']}({'ERR:' + str(tc['result'].get('error', {}).get('code')) if tc.get('is_error') else 'OK'})"
                        for tc in res.get("tool_calls", [])
                    ]
                    print(f"  TOOLS: {tools_summary} ({res.get('latency_ms')}ms)")
                    print(f"  GENIE: {res.get('reply')}")
                    if res.get("error"):
                        print(f"  ERROR: {res.get('error')}")
                cart = (await client.get("/api/cart", headers=hdr)).json()
                orders = (await client.get("/api/orders", headers=hdr)).json()
                print(f"\n  FINAL CART:  items={[(i['name'], i['quantity'], i['line_total']) for i in cart['items']]} total=₹{cart['total']}")
                print(f"  FINAL ORDERS: count={orders['count']}")
    finally:
        server.should_exit = True
        await srv_task
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
