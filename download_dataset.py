import argparse
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen


def git_hash(path):
    digest = hashlib.sha1(f"blob {path.stat().st_size}\0".encode())
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def download(directory):
    manifest = json.loads(Path(__file__).with_name("dataset.json").read_text())
    directory.mkdir(parents=True, exist_ok=True)
    expected = {entry["name"] for entry in manifest["files"]}
    extra = {path.name for path in directory.glob("*.json")} - expected
    if extra:
        raise ValueError(f"Unexpected JSON files in dataset directory: {sorted(extra)}")

    def fetch(entry):
        path = directory / entry["name"]
        if path.exists() and git_hash(path) == entry["sha"]:
            return
        temporary = path.with_suffix(".json.part")
        with urlopen(entry["download_url"], timeout=120) as response, temporary.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
        if temporary.stat().st_size != entry["size"] or git_hash(temporary) != entry["sha"]:
            raise ValueError(f"Downloaded file does not match pinned Git blob: {entry['name']}")
        temporary.replace(path)
        print(f"Verified {path.name}", flush=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, manifest["files"]))
    digest = hashlib.sha256()
    for name in sorted(expected):
        digest.update(name.encode() + b"\0")
        with (directory / name).open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    if digest.hexdigest() != manifest["archive_sha256"]:
        raise ValueError("Dataset does not match the benchmark archive SHA-256")
    print(f"Verified {len(expected)} exports, SHA-256 {digest.hexdigest()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Download and verify the pinned public τ²-bench results (604 MB).")
    parser.add_argument("directory", type=Path)
    download(parser.parse_args().directory)
