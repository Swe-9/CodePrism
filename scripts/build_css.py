"""Compile checked-in Tailwind CSS with the pinned standalone binary, no Node."""

import hashlib
import platform
import ssl
import subprocess
import urllib.request

import certifi

from app.settings import PROJECT_ROOT

VERSION = "v4.3.5"
# SHA-256 digests from the official release assets, pinned with the compiler version.
ASSETS = {
    ("Darwin", "arm64"): ("tailwindcss-macos-arm64", "f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc"),
    ("Darwin", "x86_64"): ("tailwindcss-macos-x64", "a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf"),
    ("Linux", "x86_64"): ("tailwindcss-linux-x64", "e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc"),
    ("Linux", "aarch64"): ("tailwindcss-linux-arm64", "ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad"),
}


def digest_file(path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    asset = ASSETS.get((platform.system(), platform.machine().lower()))
    if asset is None:
        raise SystemExit("Unsupported compiler platform. The prebuilt app/static/app.css is ready to serve.")
    name, expected_hash = asset
    binary = PROJECT_ROOT / ".runtime" / "bin" / f"tailwindcss-{VERSION}"
    if not binary.is_file() or digest_file(binary) != expected_hash:
        url = f"https://github.com/tailwindlabs/tailwindcss/releases/download/{VERSION}/{name}"
        print(f"Downloading Tailwind {VERSION} standalone compiler (checksum verified)...", flush=True)
        binary.parent.mkdir(parents=True, exist_ok=True)
        partial = binary.with_suffix(".part")
        context = ssl.create_default_context(cafile=certifi.where())
        try:
            with urllib.request.urlopen(url, timeout=120, context=context) as response, partial.open("wb") as output:
                size = 0
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > 150_000_000:
                        raise RuntimeError("Unexpectedly large compiler download.")
                    output.write(chunk)
            if digest_file(partial) != expected_hash:
                raise RuntimeError("Tailwind checksum mismatch; refusing to execute the download.")
            partial.replace(binary)
            binary.chmod(0o755)
        finally:
            partial.unlink(missing_ok=True)
    output = PROJECT_ROOT / "app" / "static" / "app.css"
    subprocess.run([
        str(binary), "-i", str(PROJECT_ROOT / "assets" / "input.css"),
        "-o", str(output), "--minify",
    ], cwd=PROJECT_ROOT, check=True)
    print(f"Compiled {output.relative_to(PROJECT_ROOT)} ({output.stat().st_size:,} bytes).")


if __name__ == "__main__":
    main()
