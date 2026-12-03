import argparse
import hashlib
import io
import json
import posixpath
import re
import struct
import tarfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


PREFIX = "data/data/com.termux/files/usr/"
ABI = "arm64-v8a"
MIN_SDK = 26
PLATFORM_LIBRARIES = {"libc.so", "libdl.so", "liblog.so", "libm.so", "libz.so", "libandroid.so"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def download(source, cache):
    url, expected = source
    if not url.startswith("https://") or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(f"Invalid package pin: {source}")
    cached = cache / expected
    if cached.is_file():
        data = cached.read_bytes()
        if digest(data) == expected:
            return data
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=45) as response:
                data = response.read()
            break
        except OSError as error:
            if attempt == 2:
                raise RuntimeError(f"Cannot fetch locked Android runtime package: {url}") from error
    if digest(data) != expected:
        raise ValueError(f"SHA-256 mismatch: {url}")
    temporary = cached.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(cached)
    return data


def deb_payload(data):
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("Not a Debian ar archive")
    offset = 8
    while offset + 60 <= len(data):
        header = data[offset:offset + 60]
        name = header[:16].decode("ascii").strip().rstrip("/")
        length = int(header[48:58])
        start = offset + 60
        end = start + length
        if header[58:] != b"`\n" or end > len(data):
            raise ValueError("Invalid Debian ar entry")
        if name.startswith("data.tar"):
            return tarfile.open(fileobj=io.BytesIO(data[start:end]), mode="r:*")
        offset = end + length % 2
    raise ValueError("Missing Debian data archive")


def put(files, name, data):
    if name != str(PurePosixPath(name)) or name.startswith("/") or ".." in name.split("/"):
        raise ValueError(f"Unsafe archive path: {name}")
    if name in files and files[name] != data:
        raise ValueError(f"Conflicting package contents: {name}")
    files[name] = data


def collect_deb(data, stdlib, files, libraries):
    with deb_payload(data) as archive:
        for member in archive:
            path = member.name.removeprefix("./")
            if not path.startswith(PREFIX) or member.isdir():
                continue
            name = path[len(PREFIX):]
            if name.startswith(stdlib + "/config-") or "__pycache__" in name.split("/") or name.endswith((".pyc", ".pyo")):
                continue
            library = re.fullmatch(r"lib/[^/]+\.so(?:\.[^/]+)?", name)
            bundled = name.startswith((stdlib + "/", "lib/ossl-modules/", "share/doc/", "share/LICENSES/", "share/terminfo/"))
            executable = name == "bin/" + stdlib.rsplit("/", 1)[-1]
            if not (library or bundled or executable):
                continue
            if member.issym() or member.islnk():
                target = member.linkname.removeprefix("./") if member.islnk() else member.linkname
                if target.startswith("/" + PREFIX) or target.startswith(PREFIX):
                    target = target.lstrip("/")[len(PREFIX):]
                else:
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                content = target
            elif member.isfile():
                content = archive.extractfile(member).read()
            else:
                raise ValueError(f"Unsupported package member: {path}")
            put(libraries if library else files, "python" if executable else name, content)


def relocate_elf(name, content):
    if content[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", content, 18)[0] != 183:
        raise ValueError(f"Not an AArch64 ELF: {name}")
    phoff = struct.unpack_from("<Q", content, 32)[0]
    phsize, phcount = struct.unpack_from("<HH", content, 54)
    segments = [struct.unpack_from("<IIQQQQQQ", content, phoff + i * phsize) for i in range(phcount)]
    load = [segment for segment in segments if segment[0] == 1]
    segment = next((segment for segment in segments if segment[0] == 2), None)
    if segment is None:
        raise ValueError(f"No ELF dynamic table: {name}")
    _, _, offset, _, _, size, _, _ = segment
    dynamic = list(struct.iter_unpack("<qQ", content[offset:offset + size]))
    values = dict(dynamic)
    string_address = values[5]
    _, _, load_offset, address, _, file_size, _, _ = next(
        segment for segment in load if segment[3] <= string_address < segment[3] + segment[5]
    )
    table = load_offset + string_address - address
    table_end = table + values[10]
    if table_end > load_offset + file_size:
        raise ValueError(f"Invalid ELF string table: {name}")
    needed = set()
    replacement = bytearray(content)
    origin = "$ORIGIN"
    relative = posixpath.relpath("lib", posixpath.dirname(name) or ".")
    runpath = origin if relative == "." else f"{origin}/{relative}"
    platform_only = True
    path_found = False
    for tag, index in dynamic:
        if tag == 0:
            break
        if tag not in {1, 15, 29}:
            continue
        start = table + index
        end = content.index(b"\0", start, table_end)
        entry = content[start:end].decode("ascii")
        if tag == 1:
            if "/" in entry:
                raise ValueError(f"Non-relocatable dependency in {name}: {entry}")
            needed.add(entry)
            platform_only = platform_only and entry in PLATFORM_LIBRARIES
        else:
            if tag != 29 or len(runpath) > len(entry):
                raise ValueError(f"Cannot relocate ELF search path in {name}: {entry}")
            replacement[start:end] = runpath.encode("ascii").ljust(end - start, b"\0")
            path_found = True
    if not path_found and not platform_only:
        raise ValueError(f"No private ELF search path in {name}: {sorted(needed)}")
    page_size = min(segment[7] for segment in load)
    if page_size < 4096:
        raise ValueError(f"Unsupported page alignment in {name}: {page_size}")
    for _, _, start, _, _, length, _, _ in (segment for segment in segments if segment[0] == 4):
        end = start + length
        while start + 12 <= end:
            name_size, desc_size, kind = struct.unpack_from("<III", content, start)
            start += 12
            note = content[start:start + name_size].rstrip(b"\0")
            description = start + ((name_size + 3) & ~3)
            start = description + ((desc_size + 3) & ~3)
            if kind == 1 and note == b"Android" and desc_size >= 4:
                api = struct.unpack_from("<I", content, description)[0]
                if api > MIN_SDK:
                    raise ValueError(f"{name} requires Android API {api}, not {MIN_SDK}")
    return bytes(replacement), needed - PLATFORM_LIBRARIES, page_size


def resolve(name, files):
    seen = set()
    while isinstance(files.get(name), str):
        if name in seen:
            raise ValueError(f"Recursive package link: {name}")
        seen.add(name)
        name = files[name]
    if name not in files:
        raise ValueError(f"Missing package file: {name}")
    return files[name]


def assemble(backend, cache):
    lock_path = backend / "android-runtime.lock.json"
    lock = json.loads(lock_path.read_bytes())
    stdlib = "lib/python" + lock["python"]
    site = stdlib + "/site-packages"
    files, libraries = {}, {}
    sources = list(lock["sources"].items())
    with ThreadPoolExecutor(max_workers=12) as pool:
        for (url, _), data in zip(sources, pool.map(lambda source: download(source, cache), sources)):
            if url.endswith(".deb"):
                collect_deb(data, stdlib, files, libraries)
            elif url.endswith("-none-any.whl"):
                with ZipFile(io.BytesIO(data)) as wheel:
                    for entry in wheel.infolist():
                        if not entry.is_dir():
                            if any(part.endswith(".data") for part in entry.filename.split("/")):
                                raise ValueError(f"Wheel requires installation: {url}")
                            put(files, f"{site}/{entry.filename}", wheel.read(entry))
            else:
                raise ValueError(f"Unexpected runtime package: {url}")
    files = {name: resolve(name, files) for name in files}
    pending = {name for name, data in files.items() if data.startswith(b"\x7fELF")}
    if "python" not in pending or f"{site}/PIL/Image.py" not in files or f"{site}/certifi/cacert.pem" not in files:
        raise ValueError("Missing Python, Pillow or TLS trust bundle")
    processed = set()
    max_page = 16384
    while pending:
        name = pending.pop()
        if name in processed:
            continue
        data = files[name] if name in files else resolve(name, libraries)
        files[name], dependencies, page_size = relocate_elf(name, data)
        processed.add(name)
        max_page = min(max_page, page_size)
        pending.update(f"lib/{dependency}" for dependency in dependencies)
    files["python._pth"] = f"{stdlib}\n{stdlib}/lib-dynload\n{site}\napp\n".encode("ascii")
    for path in sorted((backend / "wideharness").rglob("*.py")):
        put(files, f"app/{path.relative_to(backend).as_posix()}", path.read_bytes())
    put(files, "requirements.txt", (backend / "requirements.txt").read_bytes())
    put(files, "android-runtime.lock.json", lock_path.read_bytes())
    return files, max_page, site


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--variant", choices=("apt-android-7", "apt-android-5"), required=True)
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    files, max_page, site = assemble(Path(__file__).resolve().parent, args.cache)
    args.output.mkdir(parents=True, exist_ok=True)
    temp = args.output / "runtime.zip.tmp"
    with ZipFile(temp, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED, compresslevel=6)
    manifest = {
        "schema": 1,
        "abi": ABI,
        "variant": args.variant,
        "minSdk": MIN_SDK,
        "maxPageSize": max_page,
        "sha256": digest(temp.read_bytes()),
        "caBundle": f"{site}/certifi/cacert.pem",
        "files": {name: [len(data), digest(data)] for name, data in files.items()},
    }
    temp.replace(args.output / "runtime.zip")
    (args.output / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="ascii")
    print(f"Bundled {len(files)} files with {max_page}-byte ELF page alignment")


if __name__ == "__main__":
    main()
