"""Installs what the server needs, checks it on the real feeds, and prints the Claude Desktop settings.

Windows: double-click setup_windows.bat.   Mac or Linux: python3 setup_claude.py
It changes nothing outside this folder, except copying the settings to your clipboard.
"""
import json
import subprocess
import sys
import venv
from pathlib import Path

HERE = Path(__file__).resolve().parent
WINDOWS = sys.platform == "win32"
PYTHON = HERE / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")


def install():
    if sys.version_info < (3, 10):
        sys.exit("This needs Python 3.10 or newer. Get it from python.org, then run this again.")
    if not PYTHON.exists():
        print("Creating a private Python environment...")
        venv.create(HERE / ".venv", with_pip=True)
    print("Installing packages...")
    subprocess.run([PYTHON, "-m", "pip", "install", "-q", "-r", HERE / "requirements.txt"], check=True)


async def check():
    """Start the server the way Claude Desktop does, and call its tools."""
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def call(name, **values):
        result = await client.call_tool(name, values)
        if result.is_error:
            return {"error": result.content[0].text}
        return result.structured_content or json.loads(result.content[0].text)

    server = StdioServerParameters(command=sys.executable, args=[str(HERE / "server.py")])
    async with Client(stdio_client(server)) as client:
        print(f"  Server starts: yes, {len((await client.list_tools()).tools)} tools")
        print("  Loading the New York schedule and live trains (up to a minute)...")
        found = await call("live_arrivals", station="42 St", limit=50)
        trains = found.get("result") or []
        matched = sum(t["delay_min"] is not None for t in trains)
        print(f"  New York: {len(trains)} arrivals at 42 St, {matched} matched to the schedule"
              if "error" not in found else f"  New York: failed. {found['error']}")
        city = await call("open_commute", place="Boston")
        print(f"  City search for Boston: {len(city.get('matches', []))} found")


def show_settings():
    settings = json.dumps({"mcpServers": {"mta-transit": {
        "command": str(PYTHON), "args": [str(HERE / "server.py")]}}}, indent=2)
    print("\nSettings for Claude Desktop:\n\n" + settings)
    try:
        subprocess.run(["clip"] if WINDOWS else ["pbcopy"], input=settings, text=True, check=True)
        print("\nCopied to your clipboard.")
    except (OSError, subprocess.CalledProcessError):
        print("\nCopy the text above.")
    print("In Claude Desktop: Settings > Developer > Edit Config. Paste it into that file and save.\n"
          "If the file already has settings, keep them and add only the mta-transit part.\n"
          "Then quit Claude Desktop fully and open it again.")


if __name__ == "__main__":
    if "--check" in sys.argv:
        import asyncio
        asyncio.run(check())
    else:
        install()
        print("Checking the server...")
        if subprocess.run([PYTHON, HERE / "setup_claude.py", "--check"]).returncode:
            print("\nThe check failed. Send the text above to Claude.")
        else:
            show_settings()
