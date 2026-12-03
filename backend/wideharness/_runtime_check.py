import io
import os
import sqlite3
import ssl
import sys
from pathlib import Path

import _sqlite3
import _ssl
import httpx
from PIL import Image, WebPImagePlugin

from . import termux_backend


def main() -> None:
    root = Path(sys.executable).resolve().parent
    if not sys.flags.isolated or not sys.flags.no_site or any(
        not Path(path).resolve().is_relative_to(root) for path in sys.path if path
    ) or "" in sys.path:
        raise RuntimeError("Python runtime is not isolated")

    for module in (httpx, termux_backend, Image, Image.core, WebPImagePlugin._webp, _sqlite3, _ssl):
        if not Path(module.__file__).resolve().is_relative_to(root):
            raise RuntimeError(f"Module is not bundled: {module.__name__}")

    database = sqlite3.connect(":memory:")
    try:
        database.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
    finally:
        database.close()
    if not ssl.create_default_context().get_ca_certs():
        raise RuntimeError("The bundled TLS trust store is empty")

    image = Image.new("RGB", (3, 2), "red")
    for encoding in ("PNG", "WEBP"):
        buffer = io.BytesIO()
        image.save(buffer, encoding)
        buffer.seek(0)
        with Image.open(buffer) as decoded:
            decoded.load()
            if decoded.size != image.size:
                raise RuntimeError(f"{encoding} codec is not usable")

    prefix = Path(os.environ["PREFIX"]).resolve()
    with open("/proc/self/maps", encoding="utf-8", errors="replace") as maps:
        libraries = {Path(fields[5]).resolve() for line in maps if len(fields := line.strip().split(maxsplit=5)) == 6
                     and fields[5].startswith("/") and ".so" in fields[5]}
    if any(path.is_relative_to(prefix) for path in libraries):
        raise RuntimeError("Backend loaded a native library from the public Termux prefix")
    private = {path.name for path in libraries if path.is_relative_to(root)}
    if not {"libssl.so.3", "libcrypto.so.3", "libsqlite3.so", "libwebp.so"} <= private:
        raise RuntimeError("The bundled native libraries were not used")


if __name__ == "__main__":
    main()
