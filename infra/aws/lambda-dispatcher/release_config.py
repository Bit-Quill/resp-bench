"""Release version formats and benchmark presets shared by Lambda and EC2."""

import argparse
import json
import re
from pathlib import Path


DRIVERS = {
    "ruby": "valkey-glide-ruby",
    "go": "valkey-glide-go",
    "java": "valkey-glide",
    "node": "valkey-glide-node",
    "python": "valkey-glide-python",
    "csharp": "valkey-glide-csharp",
    "php": "valkey-glide-php",
}

RUN_MODES = {
    "smoke": ("ruby-glide-version-smoke", "m5.large", 60),
    "performance": ("perf-ruby", "c5.metal", 180),
    "stability": ("soak-ruby", "m5.2xlarge", 780),
}

BASE_VERSION = r"(\d+\.\d+\.\d+)"
VERSION_PATTERNS = {
    "ruby": rf"{BASE_VERSION}(?:\.pre\.rc(\d+))?",
    "python": rf"{BASE_VERSION}(?:rc(\d+))?",
    "go": rf"v{BASE_VERSION}(?:-rc(\d+))?",
}


def split_version(client, version):
    """Return the numeric release and optional RC number for a package version."""
    if client not in DRIVERS:
        raise ValueError(f"client must be one of {', '.join(DRIVERS)}")
    pattern = VERSION_PATTERNS.get(client, rf"{BASE_VERSION}(?:-rc(\d+))?")
    match = re.fullmatch(pattern, version, flags=re.ASCII)
    if not match or len(version) > 64:
        raise ValueError(f"client_version must be a published {client} release or RC version")
    return match.groups()


def metadata_key(client):
    return f"valkey_glide_{client}"


def release_matrix(repo, client, mode):
    """Reuse the existing workload dimensions with the selected GLIDE driver."""
    preset, _, _ = RUN_MODES[mode]
    matrix = json.loads((repo / f"configs/matrices/{preset}.json").read_text())
    if client != "ruby":
        profile = "default" if mode == "smoke" else "high-throughput"
        matrix["description"] = f"{client} GLIDE release {mode}"
        matrix["dimensions"]["driver_config"] = [f"configs/drivers/{profile}/{DRIVERS[client]}.json"]
    return matrix


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("client", choices=DRIVERS)
    parser.add_argument("mode", choices=RUN_MODES)
    args = parser.parse_args()
    print(json.dumps(release_matrix(args.repo, args.client, args.mode)))


if __name__ == "__main__":
    main()
