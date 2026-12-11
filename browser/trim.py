#!/usr/bin/env python3
"""trim.py 裁剪 Camoufox 发行包（zip 或已解压目录）并重打包为 .tar.zst。

支持 Windows、Linux、macOS 五个平台产物，保留 Firefox 启动与 WebDriver BiDi 所需桩文件，
将双 omni.ja（含 Mozilla 优化布局）以未压缩 ZIP_STORED 重打包后交由外层 zstd -19 跨文件压缩。

用法：
  python3 trim.py <input.zip|input_dir> <output.tar.zst> [--keep-dxcompiler] [--level 19] [--report stats.json]
"""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib

# 与 AIStudio2API 内置 7 种界面语言对齐（macOS 日文包名为 ja-JP-mac；网页语言由 Accept-Language / navigator.languages 决定）
KEEP_LOCALES = frozenset({"en-US", "zh-CN", "zh-TW", "ja", "ja-JP-mac", "ko", "fr", "de"})

# 所有平台根目录（或 macOS Contents/MacOS、Contents/Resources）下可安全移除的非核心文件
DROP_BASENAMES_COMMON = frozenset({
    # 本地 ML 推理（browser.ml / translations），xul 不硬链接
    "onnxruntime.dll",
    "mozinference.dll",
    "libonnxruntime.so",
    "libmozinference.so",
    "libonnxruntime.dylib",
    "libmozinference.dylib",
    # WebExtension Native Messaging 代理与遥测发送器
    "nmhproxy.exe",
    "nmhproxy",
    "pingsender.exe",
    "pingsender",
    # 更新器与崩溃上报（上游若重新带入一并剔除）
    "updater.exe",
    "updater",
    "crashreporter.exe",
    "crashreporter",
    "minidump-analyzer.exe",
    "minidump-analyzer",
    "default-browser-agent.exe",
    "maintenanceservice.exe",
    "maintenanceservice_installer.exe",
    # Windows 通知与独立隐私浏览入口
    "notification-helper.exe",
    "notificationserver.dll",
    "private_browsing.exe",
    "private_browsing.VisualElementsManifest.xml",
    # WinAppSDK 运行时（xul / camoufox.exe 不静态导入，无头与登录窗口实机验证可去）
    "CoreMessagingXP.dll",
    "marshal.dll",
    # Windows 无障碍代理（--disable-accessibility 已编译关闭）
    "AccessibleMarshal.dll",
})

DROP_REL_EXACT = frozenset({
    "browser/components/shell/assets/kit.gif",
    "browser/confused_fox.pdf",
    "browser/blank.pdf",
})

DROP_REL_PREFIXES = (
    "addons/UBO/",
    "desktop-launcher/",
    "browser/VisualElements/",
    "uninstall/",
)


def strip_bundle_prefix(rel: str) -> str:
    """去掉 macOS .app 内层前缀，得到与 Windows/Linux 统一的相对路径。"""
    for prefix in ("Camoufox.app/Contents/Resources/", "Camoufox.app/Contents/MacOS/"):
        if rel.startswith(prefix):
            return rel[len(prefix):]
    return rel


def should_drop_package_entry(rel: str, keep_dxcompiler: bool = False) -> bool:
    rel = rel.replace("\\", "/").lstrip("./")
    if not rel:
        return False
    inner = strip_bundle_prefix(rel)
    if inner in ("addons/UBO", "desktop-launcher", "browser/VisualElements", "uninstall"):
        return True
    for pfx in DROP_REL_PREFIXES:
        if inner.startswith(pfx):
            return True
    if inner in DROP_REL_EXACT:
        return True
    base = inner.rsplit("/", 1)[-1]
    if base in DROP_BASENAMES_COMMON:
        return True
    if base.startswith("Microsoft.") and base.endswith(".dll"):
        return True
    if not keep_dxcompiler and base == "dxcompiler.dll":
        return True
    return False


def is_omni_ja(rel: str) -> bool:
    inner = strip_bundle_prefix(rel.replace("\\", "/").lstrip("./"))
    return inner in ("omni.ja", "browser/omni.ja")


# omni.ja 与 browser/omni.ja 中经实测可安全移除的非启动静态资源与未用界面前缀（保留 ETP、证书、network-observer 与 7 语种语言包）
DROP_OMNI_PREFIXES = (
    "chrome/toolkit/content/global/certviewer/",
    "chrome/toolkit/content/global/third_party/d3/",
    "chrome/toolkit/content/global/ml/ort.",
    "chrome/toolkit/content/global/ml/transformers",
    "chrome/toolkit/content/global/ml/backends/",
    "dictionaries/",
    "chrome/devtools/modules/devtools/shared/compatibility/",
    "chrome/devtools/modules/devtools/shared/jsbeautify/",
    "chrome/devtools/modules/devtools/shared/commands/",
    "chrome/devtools/modules/devtools/shared/specs/",
    "chrome/devtools/modules/devtools/shared/storage/",
    "chrome/devtools/modules/devtools/shared/protocol/",
    "chrome/devtools/modules/devtools/shared/heapsnapshot/",
    "chrome/devtools/modules/devtools/shared/css/",
    "chrome/devtools/modules/devtools/shared/webconsole/",
    "chrome/devtools/modules/devtools/shared/layout/",
    "chrome/devtools/modules/devtools/shared/inspector/",
    "chrome/toolkit/content/global/aboutwebrtc/",
    "chrome/toolkit/content/global/aboutLogging/",
    "chrome/browser/content/activity-stream/data/content/",
    "chrome/browser/skin/classic/browser/weather/",
    "chrome/browser/builtin-addons/newtab/data/",
    "chrome/browser/builtin-addons/newtab/prerendered/",
    "chrome/browser/content/browser/aboutwelcome/",
    "chrome/browser/content/browser/asrouter/assets/",
    "chrome/browser/content/browser/firefoxview/",
    "chrome/browser/content/browser/shopping/",
    "chrome/browser/content/browser/pocket/",
    "chrome/browser/content/browser/migration/",
    "chrome/browser/content/browser/aiwindow/components/",
    "chrome/browser/content/browser/aiwindow/assets/",
    "chrome/browser/content/browser/preferences/",
    "chrome/browser/content/browser/syncedtabs/",
    "chrome/browser/content/browser/aboutlogins/",
    "chrome/browser/content/browser/profiles/assets/",
    "chrome/browser/content/browser/illustrations/",
    "chrome/browser/content/browser/logos/",
    "chrome/browser/skin/classic/browser/illustrations/",
    "chrome/browser/skin/classic/browser/welcome/",
    "chrome/browser/skin/classic/browser/fxa/",
    "chrome/browser/skin/classic/browser/preferences/",
    "defaults/settings/main/search-config-icons/",
    # 未启用消费级 UI 组件（保留启动期静态引用的 aiwindow/backup/taskbartabs/ipprotection/genai/migration/screenshots/Juggler）
    "moz-src/browser/components/uitour/",
    "chrome/browser/builtin-addons/formautofill/",
    "chrome/browser/builtin-addons/pictureinpicture/",
    "chrome/toolkit/content/global/megalist/",
    "chrome/toolkit/content/global/pictureinpicture/",
    "chrome/toolkit/content/global/usercharacteristics/",
    "chrome/toolkit/content/global/aboutconfig/",
)

DROP_OMNI_EXACT = frozenset({
    "chrome/toolkit/content/global/license.html",
    "chrome/toolkit/content/global/aboutTelemetry.js",
    "chrome/toolkit/content/global/aboutSupport.js",
    "chrome/toolkit/content/global/aboutProcesses.js",
    "chrome/toolkit/content/global/aboutMemory.js",
    "chrome/toolkit/content/global/aboutGlean.js",
    "chrome/toolkit/content/global/aboutNetworking.js",
    "chrome/toolkit/content/global/aboutUrlClassifier.js",
    "chrome/browser/content/browser/license.html",
    "chrome/browser/content/browser/multilineeditor/prosemirror.bundle.mjs",
    "defaults/settings/main/ai-window-prompts.json",
    "defaults/settings/main/translations-models.json",
    "defaults/settings/main/newtab-wallpapers-v2.json",
    "defaults/settings/main/newtab-section-layouts.json",
    "defaults/settings/main/search-config-icons.json",
    "defaults/settings/main/devtools-devices.json",
    "defaults/settings/main/devtools-compatibility-browsers.json",
    "defaults/settings/main/top-sites.json",
    "defaults/settings/main/translations-wasm.json",
    "defaults/settings/main/language-dictionaries.json",
    "defaults/settings/blocklists/addons-bloomfilters.json",
})


def should_drop_omni_entry(name: str) -> bool:
    """裁剪 omni.ja / browser/omni.ja 条目，保留启动桩、7 语种语言包、ETP 与证书数据。"""
    parts = name.split("/")
    if name.startswith("localization/") and len(parts) > 1 and parts[1] not in KEEP_LOCALES:
        return True
    if name.startswith("chrome/") and len(parts) > 2 and parts[2] == "locale" and parts[1] not in KEEP_LOCALES:
        return True
    if name.startswith("hyphenation/"):
        return True
    if name.startswith("modules/translations/") and not name.endswith(".sys.mjs"):
        return True
    if name.startswith("chrome/toolkit/content/global/translations/") and not name.endswith(".sys.mjs"):
        return True
    if name in DROP_OMNI_EXACT or name.endswith("splash-screen.webm"):
        return True
    if name.startswith("defaults/settings/blocklists/addons-bloomfilters/"):
        return True
    for pfx in DROP_OMNI_PREFIXES:
        if name.startswith(pfx):
            return True
    if name.startswith("chrome/devtools/"):
        # 保留 shared/（已排除 compatibility/ 与 jsbeautify/）、启动桩与 manifest
        if name.startswith("chrome/devtools/modules/devtools/shared/"):
            return False
        if name.startswith("chrome/devtools/modules/devtools/client/performance-new/shared/"):
            return False
        if name in (
            "chrome/devtools/modules/devtools/client/jsonview/Sniffer.sys.mjs",
            "chrome/devtools/modules/devtools/client/shared/jsonl-mime-types.mjs",
            "chrome/devtools/modules/devtools/client/shared/key-shortcuts.js",
            "chrome/devtools/modules/devtools/client/performance-new/popup/menu-button.sys.mjs",
            "chrome/devtools/modules/devtools/client/framework/browser-toolbox/Launcher.sys.mjs",
        ):
            return False
        if name.endswith(".manifest"):
            return False
        return True
    if name.startswith("chrome/pdfjs/"):
        # 保留 PdfJs*.sys.mjs 等启动桩，仅删 build/ 与 web/ 渲染器资源
        if "/build/" in name or "/web/" in name:
            return True
    return False


def iter_omni_entries(data: bytes):
    """解析标准 ZIP 以及 Mozilla 优化布局（中央目录位于文件开头）的 omni.ja。"""
    eocd = data.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise ValueError("omni.ja 缺少 EOCD")
    total_entries, cd_size, cd_off = struct.unpack_from("<HII", data, eocd + 10)
    if data[cd_off:cd_off + 4] != b"PK\x01\x02":
        alt = data.find(b"PK\x01\x02")
        if alt < 0:
            raise ValueError(f"omni.ja 缺少中央目录（eocd cd_off={cd_off}）")
        cd_off = alt
    p = cd_off
    end = cd_off + cd_size
    count = 0
    while p < end and data[p:p + 4] == b"PK\x01\x02":
        (
            _cver, _vext, _flag, comp, _mt, _md, crc, csize, usize,
            nlen, elen, clen, _disk, _iattr, _eattr, loff,
        ) = struct.unpack_from("<HHHHHHIIIHHHHHII", data, p + 4)
        fn = data[p + 46:p + 46 + nlen].decode("utf-8")
        p += 46 + nlen + elen + clen
        if data[loff:loff + 4] != b"PK\x03\x04":
            raise ValueError(f"omni.ja 条目 {fn} 本地头无效（offset={loff}）")
        lnlen, lelen = struct.unpack_from("<HH", data, loff + 26)
        data_start = loff + 30 + lnlen + lelen
        payload = data[data_start:data_start + csize]
        yield fn, comp, crc, usize, payload
        count += 1
    if total_entries != 0xFFFF and count != total_entries:
        raise ValueError(f"omni.ja 条目数不匹配: parsed={count} eocd={total_entries}")


def filter_omni_metadata(name: str, raw: bytes) -> bytes:
    """为已裁剪语言将 chrome/chrome.manifest 的 locale 条目重定向至 en-US，保留 res/multilocale.txt 完整语种表。

    这样所有 103 种 Firefox 语种均可通过 intl.locale.requested 正常协商并保持 Intl 默认区域与指纹一致，
    同时已移除语言包的 chrome://.../locale/ 资源回退到 en-US，避免 nsIStringBundle 缺失导致窗口挂死。
    """
    if name != "chrome/chrome.manifest":
        return raw
    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    en_us_paths: dict[tuple[str, tuple[str, ...]], str] = {}
    for line in lines:
        if line.startswith("locale "):
            parts = line.rstrip("\r\n").split()
            if len(parts) >= 4 and parts[2] == "en-US":
                en_us_paths[(parts[1], tuple(parts[4:]))] = parts[3]
    out_lines = []
    for line in lines:
        if line.startswith("locale "):
            stripped = line.rstrip("\r\n")
            parts = stripped.split()
            if len(parts) >= 4 and parts[2] not in KEEP_LOCALES:
                lang = parts[2]
                key = (parts[1], tuple(parts[4:]))
                if key in en_us_paths:
                    parts[3] = en_us_paths[key]
                elif parts[3].startswith(f"{lang}/locale/{lang}/"):
                    parts[3] = "en-US/locale/en-US/" + parts[3][len(f"{lang}/locale/{lang}/"):]
                elif parts[3].startswith(f"browser/locale/{lang}/"):
                    parts[3] = "browser/locale/en-US/" + parts[3][len(f"browser/locale/{lang}/"):]
                elif parts[3].startswith(f"{lang}/locale/"):
                    parts[3] = "en-US/locale/" + parts[3][len(f"{lang}/locale/"):]
                elif parts[3].startswith(("en-US/locale/", "browser/locale/en-US/")):
                    pass
                else:
                    raise ValueError(f"无法重定向 locale 清单行: {line!r}")
                eol = line[len(stripped):]
                line = " ".join(parts) + eol
        out_lines.append(line)
    return "".join(out_lines).encode("utf-8")


def repack_omni_ja(data: bytes) -> tuple[bytes, dict]:
    """裁剪 omni.ja 并以未压缩 ZIP_STORED 重打包，交外层 zstd 跨文件压缩。"""
    out = io.BytesIO()
    kept = dropped = raw_kept = raw_dropped = 0
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zout:
        for fn, comp, crc, usize, payload in iter_omni_entries(data):
            if should_drop_omni_entry(fn):
                dropped += 1
                raw_dropped += usize
                continue
            if comp == 0:
                raw = payload
            elif comp == 8:
                raw = zlib.decompress(payload, -15)
            else:
                raise ValueError(f"omni.ja 条目 {fn} 使用不支持的压缩方法 {comp}")
            if len(raw) != usize or (zlib.crc32(raw) & 0xFFFFFFFF) != crc:
                raise ValueError(f"omni.ja 条目 {fn} 校验失败")
            raw = filter_omni_metadata(fn, raw)
            zi = zipfile.ZipInfo(fn, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_STORED
            zout.writestr(zi, raw)
            kept += 1
            raw_kept += len(raw)
    result = out.getvalue()
    stats = {
        "old_bytes": len(data),
        "new_bytes": len(result),
        "kept": kept,
        "dropped": dropped,
        "raw_kept": raw_kept,
        "raw_dropped": raw_dropped,
    }
    return result, stats


def find_zstd() -> str:
    exe = shutil.which("zstd")
    if not exe:
        raise RuntimeError("未找到 zstd 可执行文件，请先安装 zstd")
    return exe


def write_tar_entry_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int) -> None:
    ti = tarfile.TarInfo(name=name)
    ti.size = len(data)
    ti.mode = mode
    ti.mtime = 1767225600  # 2026-01-01T00:00:00Z
    ti.uname = ""
    ti.gname = ""
    tf.addfile(ti, io.BytesIO(data))


def normalize_mode(mode: int, is_dir: bool) -> int:
    perm = stat.S_IMODE(mode)
    if perm == 0:
        return 0o755 if is_dir else 0o644
    if is_dir:
        return perm | 0o755
    return perm | 0o644 if (perm & 0o111) == 0 else perm | 0o755


def tar_entry_sort_key(rel: str) -> tuple[int, str]:
    """将 omni.ja 置于 tar 最前（便于客户端流式解压并行重压并与 zstd 跨文件匹配），其次为可执行文件与动态库，最后为其余资源。"""
    inner = strip_bundle_prefix(rel)
    if inner in ("omni.ja", "browser/omni.ja"):
        return (0, rel)
    base = inner.rsplit("/", 1)[-1].lower()
    if base.endswith((".dll", ".exe", ".so", ".dylib")) or base in ("xul", "camoufox", "camoufox-bin", "plugin-container"):
        return (1, rel)
    return (2, rel)


def trim_archive(
    src: pathlib.Path,
    dst: pathlib.Path,
    keep_dxcompiler: bool,
    level: int,
    long_log: int,
    extra_drops: frozenset[str] = frozenset(),
) -> dict:
    started = time.monotonic()
    zstd_exe = find_zstd()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_suffix(dst.suffix + ".tmp")

    zstd_cmd = [zstd_exe, f"-{level}", "-T0", "-f", "-o", str(tmp_dst)]
    if level >= 20:
        zstd_cmd.insert(1, "--ultra")
    if long_log > 0:
        zstd_cmd.insert(1, f"--long={long_log}")

    before_archive_bytes = src.stat().st_size if src.is_file() else 0
    before_raw_bytes = 0
    after_raw_bytes = 0
    kept_files = 0
    dropped_files = 0
    dropped_bytes = 0
    omni_stats: dict[str, dict] = {}
    app_ini_versions: list[str] = []

    proc = subprocess.Popen(zstd_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tf:
            if src.is_file():
                with zipfile.ZipFile(src, "r") as zin:
                    dir_entries: list[tuple[str, int]] = []
                    file_entries: list[tuple[zipfile.ZipInfo, str, int, bool]] = []
                    for info in zin.infolist():
                        name = info.filename.replace("\\", "/")
                        if not name or name.startswith("/") or ".." in name.split("/"):
                            raise ValueError(f"无效 zip 路径: {info.filename}")
                        is_dir = info.is_dir() or name.endswith("/")
                        ext_mode = info.external_attr >> 16
                        is_symlink = info.create_system == 3 and stat.S_ISLNK(ext_mode)
                        if not is_dir:
                            before_raw_bytes += info.file_size
                        norm_name = name.rstrip("/")
                        if norm_name in extra_drops or name in extra_drops or should_drop_package_entry(norm_name, keep_dxcompiler):
                            if not is_dir:
                                dropped_files += 1
                                dropped_bytes += info.file_size
                            continue
                        if is_dir:
                            dir_entries.append((norm_name, normalize_mode(ext_mode if info.create_system == 3 else 0, True)))
                        else:
                            file_entries.append((info, name, ext_mode, is_symlink))
                    for dname, dmode in sorted(set(dir_entries)):
                        ti = tarfile.TarInfo(name=dname)
                        ti.type = tarfile.DIRTYPE
                        ti.mode = dmode
                        ti.mtime = 1767225600
                        tf.addfile(ti)
                    file_entries.sort(key=lambda item: tar_entry_sort_key(item[1]))
                    for info, name, ext_mode, is_symlink in file_entries:
                        raw = zin.read(info.filename)
                        if is_symlink:
                            ti = tarfile.TarInfo(name=name)
                            ti.type = tarfile.SYMTYPE
                            ti.linkname = raw.decode("utf-8")
                            ti.mode = 0o777
                            ti.mtime = 1767225600
                            tf.addfile(ti)
                            kept_files += 1
                            continue
                        if is_omni_ja(name):
                            raw, st = repack_omni_ja(raw)
                            omni_stats[name] = st
                        if name in ("application.ini", "Camoufox.app/Contents/Resources/application.ini"):
                            for line in raw.decode("utf-8", "replace").splitlines():
                                if line.startswith("Version="):
                                    app_ini_versions.append(line.split("=", 1)[1].strip())
                        mode = normalize_mode(ext_mode if info.create_system == 3 else 0, False)
                        write_tar_entry_bytes(tf, name, raw, mode)
                        kept_files += 1
                        after_raw_bytes += len(raw)
            elif src.is_dir():
                dir_list: list[tuple[str, int]] = []
                file_list: list[tuple[str, str, os.stat_result]] = []
                for root, dirs, files in os.walk(src):
                    dirs.sort()
                    files.sort()
                    rel_root = os.path.relpath(root, src).replace("\\", "/")
                    if rel_root != ".":
                        if should_drop_package_entry(rel_root, keep_dxcompiler):
                            for fn in files:
                                fp = os.path.join(root, fn)
                                sz = os.path.getsize(fp)
                                before_raw_bytes += sz
                                dropped_files += 1
                                dropped_bytes += sz
                            continue
                        dir_list.append((rel_root, normalize_mode(os.stat(root).st_mode, True)))
                    for fn in files:
                        fp = os.path.join(root, fn)
                        rel = fn if rel_root == "." else f"{rel_root}/{fn}"
                        lst = os.lstat(fp)
                        if not stat.S_ISLNK(lst.st_mode):
                            before_raw_bytes += lst.st_size
                        if rel in extra_drops or should_drop_package_entry(rel, keep_dxcompiler):
                            dropped_files += 1
                            if not stat.S_ISLNK(lst.st_mode):
                                dropped_bytes += lst.st_size
                            continue
                        file_list.append((rel, fp, lst))
                for dname, dmode in sorted(set(dir_list)):
                    ti = tarfile.TarInfo(name=dname)
                    ti.type = tarfile.DIRTYPE
                    ti.mode = dmode
                    ti.mtime = 1767225600
                    tf.addfile(ti)
                file_list.sort(key=lambda item: tar_entry_sort_key(item[0]))
                for rel, fp, lst in file_list:
                    if stat.S_ISLNK(lst.st_mode):
                        ti = tarfile.TarInfo(name=rel)
                        ti.type = tarfile.SYMTYPE
                        ti.linkname = os.readlink(fp)
                        ti.mode = 0o777
                        ti.mtime = 1767225600
                        tf.addfile(ti)
                        kept_files += 1
                        continue
                    raw = pathlib.Path(fp).read_bytes()
                    if is_omni_ja(rel):
                        raw, st = repack_omni_ja(raw)
                        omni_stats[rel] = st
                    if rel in ("application.ini", "Camoufox.app/Contents/Resources/application.ini"):
                        for line in raw.decode("utf-8", "replace").splitlines():
                            if line.startswith("Version="):
                                app_ini_versions.append(line.split("=", 1)[1].strip())
                    mode = normalize_mode(lst.st_mode, False)
                    write_tar_entry_bytes(tf, rel, raw, mode)
                    kept_files += 1
                    after_raw_bytes += len(raw)
            else:
                raise FileNotFoundError(f"输入路径不存在: {src}")
    finally:
        proc.stdin.close()
    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(f"zstd 失败 (exit={rc}): {stderr.strip()}")
    if not app_ini_versions:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(f"{src}: 裁剪产物缺少 application.ini Version")
    if len(omni_stats) != 2:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(f"{src}: 期望重打包 2 个 omni.ja，实际 {sorted(omni_stats)}")

    # 校验 zstd 帧完整性
    subprocess.run([zstd_exe, "-tq", str(tmp_dst)], check=True)
    os.replace(tmp_dst, dst)
    after_archive_bytes = dst.stat().st_size
    elapsed = round(time.monotonic() - started, 2)
    return {
        "input": str(src),
        "output": str(dst),
        "version": app_ini_versions[0],
        "keep_dxcompiler": keep_dxcompiler,
        "zstd_level": level,
        "zstd_long": long_log,
        "before_archive_bytes": before_archive_bytes,
        "after_archive_bytes": after_archive_bytes,
        "before_raw_bytes": before_raw_bytes,
        "after_raw_bytes": after_raw_bytes,
        "raw_saved_bytes": before_raw_bytes - after_raw_bytes,
        "raw_saved_pct": round((before_raw_bytes - after_raw_bytes) / before_raw_bytes * 100, 2) if before_raw_bytes else 0.0,
        "archive_saved_bytes": (before_archive_bytes - after_archive_bytes) if before_archive_bytes else 0,
        "archive_saved_pct": round((before_archive_bytes - after_archive_bytes) / before_archive_bytes * 100, 2) if before_archive_bytes else 0.0,
        "kept_files": kept_files,
        "dropped_files": dropped_files,
        "dropped_top_bytes": dropped_bytes,
        "omni": omni_stats,
        "elapsed_sec": elapsed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="裁剪 Camoufox 发行包并输出 .tar.zst")
    parser.add_argument("input", type=pathlib.Path, help="输入 .zip 或已解压目录")
    parser.add_argument("output", type=pathlib.Path, help="输出 .tar.zst 路径")
    parser.add_argument("--keep-dxcompiler", action="store_true", help="保留 Windows dxcompiler.dll")
    parser.add_argument("--level", type=int, default=19, help="zstd 压缩级别（默认 19）")
    parser.add_argument("--long", type=int, default=0, dest="long_log", help="zstd --long 窗口对数（0 为禁用）")
    parser.add_argument("--drop-list", type=pathlib.Path, default=None, help="附加要排除的 zip 条目路径列表（每行一个）")
    parser.add_argument("--report", type=pathlib.Path, default=None, help="将统计结果写入 JSON 文件")
    args = parser.parse_args()

    extra_drops: frozenset[str] = frozenset()
    if args.drop_list:
        lines = [line.strip().replace("\\", "/") for line in args.drop_list.read_text(encoding="utf-8").splitlines()]
        extra_drops = frozenset(line for line in lines if line)

    stats = trim_archive(args.input, args.output, args.keep_dxcompiler, args.level, args.long_log, extra_drops)
    print(json.dumps(stats, ensure_ascii=False, indent=2), flush=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
