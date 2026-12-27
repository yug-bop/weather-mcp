"""Asks the server for real weather.

On your computer:  uv run test_server.py
Online:            uv run test_server.py https://YOUR-ADDRESS/mcp
"""

import asyncio
import shutil
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

FOLDER = Path(__file__).resolve().parent
CASES = [
    {"city": "Mumbai"},
    {"city": "London"},
    {"city": "Zzqxville"},
    {"city": "London", "country": "Canada"},
    {"city": "London", "country": "UK"},
    {"city": "Mumbai", "country": "Narnia"},
    {"city": "Singapore"},
    {"city": "Indianapoli"},
    {"city": "India"},
    {"city": "Bombay"},
    {"city": "Frankfurt"},
    {"city": "sao paulo"},
]


async def main() -> None:
    server = StdioServerParameters(
        command=shutil.which("uv") or "uv",
        args=["--directory", str(FOLDER), "run", "server.py"],
    )
    # With an address, test the online server; otherwise start one like Claude Desktop does.
    async with Client(sys.argv[1] if len(sys.argv) > 1 else server) as client:
        tools = await client.list_tools()
        print("Tools:", [tool.name for tool in tools.tools])
        results = await asyncio.gather(*(client.call_tool("get_weather", c) for c in CASES))
        for case, result in zip(CASES, results):
            print(f"\n=== {case} -> {'ERROR' if result.is_error else 'OK'}")
            for block in result.content:
                print(block.text)


asyncio.run(main())
