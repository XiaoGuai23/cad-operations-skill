"""Offline, source-pinned ACadSharp worker for Windows. No SDK is installed by this script."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
# ACadSharp 3.8.67 and the exact shared project revision recorded in that tree.
SOURCES = (
    ("ACadSharp", "66e5ca98e93ee7de7a68ef661d64d8acc01a16e7",
     "75c03c9bff27fe57beb9c162c8fa0e8f3f11fa106b97fbd406752dc9c757a182"),
    ("CSUtilities", "19ed548e34623a07cc440bb1dae080cd94e6b076",
     "d05d2776b335840c6b8a8a9e8aa8b4d78c5a0b817972449bd3988d6247c4a951"),
)
LIBRARIES = (
    ("System.Buffers", "4.6.1", "b00451e91d016fbec091ad1e361f3a7015e1d91d4047f7e48a74455b2a673d79"),
    ("System.Memory", "4.6.3", "26078aeb758c9ae985e8bf851f973026061da6a5eb4837204d0c2d2204c72955"),
    ("System.Numerics.Vectors", "4.6.1", "2bc500a86dcb02f2032d6d877f9e2d6e9e4a79080e57239b4198679d4031f2c7"),
    ("System.Runtime.CompilerServices.Unsafe", "6.1.2", "5f6a7f53af3465f92beb6da873ebe0e496206c313313b98badee4355a6b25937"),
)
LICENSE = ("dotnet-runtime-LICENSE.txt", "https://raw.githubusercontent.com/dotnet/runtime/v9.0.6/LICENSE.TXT",
           "cfc21f5e8bd655ae997eec916138b707b1d290b83272c02a95c9f821b8c87310")


def artifacts():
    for name, commit, digest in SOURCES:
        yield f"{name}-{commit}.zip", f"https://codeload.github.com/DomCR/{name}/zip/{commit}", digest
    for name, version, digest in LIBRARIES:
        file = f"{name.lower()}.{version}.nupkg"
        yield file, f"https://api.nuget.org/v3-flatcontainer/{name.lower()}/{version}/{file}", digest
    yield LICENSE


def replace_once(data, source, update):
    if data.count(source) != 1:
        raise RuntimeError("Review the pinned ACadSharp source before building")
    return data.replace(source, update)


def compatibility(filename, text):
    # .NET 8's compiler predates C# 14 null-conditional assignment.
    for field in ("Style", "StyleOverride", "CellStyle", "CellStyleOverride"):
        raw = f"this.{field}?.Owner = this._owner;"
        if raw in text:
            text = replace_once(text, raw, f"if (this.{field} != null) this.{field}.Owner = this._owner;")
    if filename == "DxfSectionReaderBase.cs":
        # Preserve group 75 instead of ignoring the island detection style.
        fragment = "//Information about the hatch pattern\n\t\t\tcase 75:\n"
        text = replace_once(text, fragment, fragment + "\t\t\t\thatch.Style = (HatchStyleType)this._reader.ValueAsInt;\n")
    if filename == "DwgObjectReader.cs":
        # LibreDWG 0.15 can emit zero for an unset DIMJOGANG. The table
        # setter accepts 5..90 degrees. Keep its default only in this case.
        text = replace_once(text,
            "dimStyle.JoggedRadiusDimensionTransverseSegmentAngle = this._objectReader.ReadBitDouble();",
            "var jogAngle = this._objectReader.ReadBitDouble();\n"
            "\t\t\t\tif (jogAngle != 0.0) dimStyle.JoggedRadiusDimensionTransverseSegmentAngle = jogAngle;\n"
            "\t\t\t\telse OfflineConverter.UnsetJogAngle();")
    return text


def build(cache, work, payload):
    cache, work, payload = map(Path, (cache, work, payload))
    dest = payload/"acadsharp"
    notes = payload/"licenses"/"ACadSharp"
    code = work/"sharp-src"
    for folder in (dest, notes, code):
        folder.mkdir(parents=True, exist_ok=True)
    for filename, _, expected in artifacts():
        if hashlib.sha256((cache/filename).read_bytes()).hexdigest() != expected:
            raise ValueError("Offline converter package mismatch: " + filename)
    inputs = []
    for name, commit, _ in SOURCES:
        root = f"{name}-{commit}/"
        with ZipFile(cache/(root[:-1]+".zip")) as z:
            (notes/(name+"-LICENSE.txt")).write_bytes(z.read(root+"LICENSE"))
            for entry in sorted(z.namelist()):
                if not entry.startswith(root) or not entry.endswith(".cs"):
                    continue
                rel = entry[len(root):]
                prefixes = ("src/ACadSharp/",) if name == "ACadSharp" else ("CSMath/", "CSUtilities/")
                if not rel.startswith(prefixes):
                    continue
                out = code/f"part{len(inputs):04}.cs"
                text = z.read(entry).decode("utf-8-sig").replace("\r\n", "\n")
                out.write_bytes(compatibility(Path(rel).name, text).encode("utf8"))
                inputs.append(out)
    if len(inputs) != 852:
        raise RuntimeError("Unexpected number of converter source files")
    libs = []
    for name, version, _ in LIBRARIES:
        with ZipFile(cache/f"{name.lower()}.{version}.nupkg") as z:
            dst = dest/(name+".dll")
            dst.write_bytes(z.read(f"lib/net462/{dst.name}"))
            libs.append(dst)
    (notes/LICENSE[0]).write_bytes((cache/LICENSE[0]).read_bytes())
    (notes/"NOTICE.txt").write_text(
        "CAD Skill offline converter, modified ACadSharp 3.8.67 (MIT), Copyright (c) 2026 Albert Domenech.\n"
        "Built from source with CSUtilities. Local changes preserve HATCH island detection (DXF 75) and "
        "handle unset DIMJOGANG from LibreDWG. Equivalent explicit null checks target the .NET 8 compiler. "
        "See scripts/windows_bundle/build_converter.py.\n"
        + "".join(f"{name} {version}\n" for name, version, _ in LIBRARIES)
        + "".join(f"{file}  {digest}  {url}\n" for file, url, digest in artifacts()), encoding="utf8")
    dotnet = Path(os.environ.get("ProgramW6432", r"C:\Program Files"))/"dotnet"
    versions = [p for p in (dotnet/"sdk").iterdir() if re.fullmatch(r"\d+\.\d+\.\d+",p.name)
                and int(p.name.split(".")[0])>=8 and (p/"Roslyn/bincore/csc.dll").is_file()]
    if not versions:
        raise RuntimeError("Building the second converter requires the .NET 8 SDK or newer")
    sdk = max(versions, key=lambda p: tuple(map(int, p.name.split("."))))
    framework = Path(os.environ["WINDIR"])/"Microsoft.NET/Framework64/v4.0.30319"
    refs = [framework/(name+".dll") for name in ("mscorlib","System","System.Core","System.Xml","System.Xml.Linq")]
    worker = dest/"cad-convert.exe"
    response = code/"build.rsp"
    lines = ["/nologo","/nostdlib+", "/target:exe", "/platform:x64", "/langversion:preview","/utf8output",
             "/optimize+", "/deterministic+", "/codepage:65001", "/warn:0", "/define:NETFRAMEWORK,NET48,NET48_OR_GREATER",
             "/main:OfflineConverter",'/out:"'+str(worker)+'"']
    lines.extend('/r:"'+str(p)+'"' for p in refs+libs)
    lines.extend('"'+str(p)+'"' for p in [*inputs,HERE/"OfflineConverter.cs"])
    response.write_text("\n".join(lines)+"\n", encoding="utf-8-sig")
    subprocess.run([str(dotnet/"dotnet.exe"),str(sdk/"Roslyn/bincore/csc.dll"),"/noconfig","@"+str(response)],
                   check=True, cwd=code, env={**os.environ,"DOTNET_CLI_TELEMETRY_OPTOUT":"1",
                                           "DOTNET_CLI_HOME":str(code),"DOTNET_SKIP_FIRST_TIME_EXPERIENCE":"1"})
    manifest = {f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in [worker,*libs]}
    record = payload/"py/pkgs/cad_skill_core/cad_drivers/_sharp_bundle.py"
    record.parent.mkdir(exist_ok=True, parents=True)
    record.write_text("# Generated only inside the verified Windows package.\nFILES = "+repr(manifest)+"\n",encoding="ascii")
    print("Built offline ACadSharp worker",manifest[worker.name],flush=True)
