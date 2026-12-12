"""Launch one of the local FENDI profiles from the workspace MCP config."""

import argparse
import json
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("profile", choices=["fendi-prod", "fendi-dev"])
    args = parser.parse_args()
    with args.config.open(encoding="utf-8-sig") as file:
        profiles = json.load(file)["mcpServers"]
    profile_env = profiles[args.profile]["env"]
    if not profile_env.get("PBI_XMLA_SERVER", "").strip():
        parser.error(f"{args.profile} requires PBI_XMLA_SERVER in its env configuration")
    if args.profile == "fendi-prod" and not profile_env.get("PBI_XMLA_DATABASE", "").strip():
        parser.error("fendi-prod requires PBI_XMLA_DATABASE in its env configuration")
    credentials = profiles["fendi-prod"]["env"]
    os.environ.update(profile_env)
    for key in ("PBI_USERNAME", "PBI_PASSWORD"):
        os.environ[key] = profile_env.get(key, credentials.get(key, ""))
    os.environ["PBI_BIM_PATH"] = profile_env.get("PBI_BIM_PATH", "")
    os.environ["PBI_REMOTE_ONLY"] = "1"
    os.environ["PBI_SELECT_MODEL"] = "1" if args.profile == "fendi-dev" else "0"
    if args.profile == "fendi-dev":
        os.environ.pop("PBI_XMLA_DATABASE", None)

    import server
    server.main()


if __name__ == "__main__":
    main()
