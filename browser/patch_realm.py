#!/usr/bin/env python3
"""patch_realm.py 在 Camoufox 发行包 zip 中修补 omni.ja 的 Realm.sys.mjs（对齐 patches/zzz-bidi-debugger-stealth.patch）、校验无 policies.json，并更新 application.ini 版本。"""
from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

OLD_DBG = "  return new Debugger();\n"
NEW_DBG = (
    "  const dbg = new Debugger();\n"
    "  dbg.invisibleToContent = true;\n"
    "  return dbg;\n"
)
OLD_ENABLE = (
    "  #enableRealmAutomationFeatures() {\n"
    "    if (!this.#realmAutomationFeaturesEnabled) {\n"
    "      lazy.dbg.enableAsyncStack(this.#globalObject);\n"
    "      lazy.dbg.enableUnlimitedStacksCapturing(this.#globalObject);\n"
    "      this.#realmAutomationFeaturesEnabled = true;\n"
    "    }\n"
    "  }\n"
)
NEW_ENABLE = (
    "  #enableRealmAutomationFeatures() {\n"
    "    if (\n"
    "      !this.#realmAutomationFeaturesEnabled &&\n"
    "      (this.#isSandbox || this.#window.isChromeWindow)\n"
    "    ) {\n"
    "      lazy.dbg.enableAsyncStack(this.#globalObject);\n"
    "      lazy.dbg.enableUnlimitedStacksCapturing(this.#globalObject);\n"
    "      this.#realmAutomationFeaturesEnabled = true;\n"
    "    }\n"
    "  }\n"
)


def patch_realm_source(text: str) -> str:
    for old, new, label in ((OLD_DBG, NEW_DBG, "lazy.dbg"), (OLD_ENABLE, NEW_ENABLE, "#enableRealmAutomationFeatures")):
        count = text.count(old)
        assert count == 1, f"Realm.sys.mjs patch mismatch for {label}: count={count}"
        text = text.replace(old, new, 1)
    return text


def iter_omni_entries(data: bytes):
    eocd = data.rfind(b"PK\x05\x06")
    assert eocd >= 0, "omni.ja missing EOCD"
    total_entries, cd_size, cd_off = struct.unpack_from("<HII", data, eocd + 10)
    if data[cd_off:cd_off + 4] != b"PK\x01\x02":
        cd_off = data.find(b"PK\x01\x02")
        assert cd_off >= 0, "omni.ja missing central directory"
    p = cd_off
    end = cd_off + cd_size
    count = 0
    while p < end and data[p:p + 4] == b"PK\x01\x02":
        (_cver, _vext, _flag, comp, _mt, _md, crc, csize, usize,
         nlen, elen, clen, _disk, _iattr, _eattr, loff) = struct.unpack_from("<HHHHHHIIIHHHHHII", data, p + 4)
        fn = data[p + 46:p + 46 + nlen].decode("utf-8")
        p += 46 + nlen + elen + clen
        assert data[loff:loff + 4] == b"PK\x03\x04", f"bad local header for {fn}"
        lnlen, lelen = struct.unpack_from("<HH", data, loff + 26)
        ds = loff + 30 + lnlen + lelen
        yield fn, comp, crc, usize, data[ds:ds + csize]
        count += 1
    assert total_entries == 0xFFFF or count == total_entries, f"omni.ja entry count {count} != {total_entries}"


def patch_omni_bytes(data: bytes) -> bytes:
    target = "chrome/remote/content/shared/Realm.sys.mjs"
    out = io.BytesIO()
    patched = False
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zout:
        for fn, comp, crc, usize, payload in iter_omni_entries(data):
            raw = payload if comp == 0 else zlib.decompress(payload, -15)
            assert len(raw) == usize and (zlib.crc32(raw) & 0xFFFFFFFF) == crc, f"omni.ja crc mismatch: {fn}"
            if fn == target:
                raw = patch_realm_source(raw.decode("utf-8")).encode("utf-8")
                patched = True
            zi = zipfile.ZipInfo(fn, date_time=(2010, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_STORED
            zout.writestr(zi, raw)
    assert patched, f"{target} not found in omni.ja"
    return out.getvalue()


def main() -> int:
    zip_path, target, base_version, version = sys.argv[1:5]
    prefix = "Camoufox.app/Contents/Resources/" if target.startswith("mac.") else ""
    ini_name = f"{prefix}application.ini"
    omni_name = f"{prefix}omni.ja"
    with zipfile.ZipFile(zip_path) as z:
        policies = [n for n in z.namelist() if n.lower().endswith("policies.json")]
        assert not policies, f"{zip_path}: unexpected policies.json: {policies}"
        old_ini = z.read(ini_name).decode("utf-8")
        old_omni = z.read(omni_name)
    assert f"Version={base_version}" in old_ini.splitlines(), f"{zip_path}: unexpected application.ini:\n{old_ini}"
    new_ini = old_ini.replace(f"Version={base_version}", f"Version={version}", 1).encode("utf-8")
    new_omni = patch_omni_bytes(old_omni)
    with tempfile.TemporaryDirectory() as td:
        ini_fp = os.path.join(td, ini_name)
        omni_fp = os.path.join(td, omni_name)
        os.makedirs(os.path.dirname(ini_fp) or td, exist_ok=True)
        with open(ini_fp, "wb") as f:
            f.write(new_ini)
        with open(omni_fp, "wb") as f:
            f.write(new_omni)
        os.chmod(ini_fp, 0o644)
        os.chmod(omni_fp, 0o644)
        # 用 -0 快速写入（后续由 trim.py 统一重打包并交 zstd -19 压缩）
        subprocess.run(["zip", "-q", "-0", os.path.abspath(zip_path), ini_name, omni_name], cwd=td, check=True)
    print(f"PATCHED {zip_path}: {base_version} -> {version}, omni={len(old_omni)}->{len(new_omni)} B, policies=0", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
