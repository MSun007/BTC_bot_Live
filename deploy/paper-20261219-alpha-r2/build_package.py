"""Build a reproducible flat tarball of releases/paper-20261219-alpha-r2 and print its SHA-256."""
import gzip, hashlib, io, pathlib, sys, tarfile

root = pathlib.Path(__file__).resolve().parents[2] / "releases" / "paper-20261219-alpha-r2"
out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "paper-20261219-alpha-r2.tar.gz")
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
    for path in sorted(root.iterdir(), key=lambda p: p.name):
        if not path.is_file():
            continue
        data = path.read_bytes()
        info = tarfile.TarInfo(path.name)
        info.size, info.mtime, info.mode = len(data), 1797696000, 0o644
        tar.addfile(info, io.BytesIO(data))
packed = io.BytesIO()
with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as gz:
    gz.write(buf.getvalue())
out.write_bytes(packed.getvalue())
print(hashlib.sha256(packed.getvalue()).hexdigest(), out)
