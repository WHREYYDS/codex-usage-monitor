#!/usr/bin/python3
"""Build the DEB from this exact source tree using dpkg-deb. No network/install."""
import hashlib,os,subprocess,shutil,tempfile,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
NAME="codex-usage-monitor-desktop"
VERSION="0.2.4-1"
DEPENDENCIES="python3 (>= 3.14), python3-pyside6.qtqml, qt6-qpa-plugins, qt6-wayland, qml6-module-qtqml, qml6-module-qtqml-workerscript, qml6-module-qtquick, qml6-module-qtquick-window, qml6-module-qtquick-controls, qml6-module-qtwebengine, qml6-module-qtwebchannel, tzdata"
def main():
    output=Path(sys.argv[1]).resolve()
    if output.exists():raise SystemExit("Will not overwrite: "+str(output))
    manifest=ROOT/"SOURCE-MANIFEST.sha256"
    for line in manifest.read_text().splitlines():
        digest,name=line.split("  ",1)
        f=ROOT/name
        if not f.resolve().is_relative_to(ROOT) or f.is_symlink() or hashlib.sha256(f.read_bytes()).hexdigest()!=digest:raise SystemExit("Source mismatch: "+name)
    with tempfile.TemporaryDirectory() as tmp:
        stage=Path(tmp)/"root"
        lib=stage/"usr/lib"/NAME
        shutil.copytree(ROOT/"app",lib,ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
        def put(name,data,mode=0o644):
            dst=stage/name;dst.parent.mkdir(parents=True,exist_ok=True);dst.write_bytes(data);dst.chmod(mode);return dst
        put("usr/bin/"+NAME,('#!/bin/sh\nexec /usr/bin/python3 -BEs "$(dirname -- "$0")/../lib/'+NAME+'/desktop_app.py" "$@"\n').encode(),0o755)
        for src,dst in [(f"packaging/{NAME}.desktop",f"usr/share/applications/{NAME}.desktop"),(f"packaging/{NAME}.svg",f"usr/share/icons/hicolor/scalable/apps/{NAME}.svg")]+[(name,f"usr/share/doc/{NAME}/{name}") for name in ["LICENSE","README.md","THIRD_PARTY_NOTICES.md","COMPOSER-COMPATIBILITY.md"]]:
            put(dst,(ROOT/src).read_bytes())
        put(f"usr/share/doc/{NAME}/copyright",(ROOT/"THIRD_PARTY_NOTICES.md").read_bytes())
        size=(sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())+1023)//1024
        put("DEBIAN/control",f"Package: {NAME}\nVersion: {VERSION}\nArchitecture: all\nSection: utils\nPriority: optional\nMaintainer: Codex Usage Monitor contributors\nInstalled-Size: {size}\nDepends: {DEPENDENCIES}\nRecommends: fonts-noto-cjk\nDescription: Offline Codex usage dashboard for Linux\n View usage and recorded quota from this computer in a standalone dashboard.\n Does not modify the Codex client.\n".encode())
        for path in [stage,*stage.rglob("*")]:
            path.chmod(0o755 if path.is_dir() or path==stage/("usr/bin/"+NAME) else 0o644)
            os.utime(path,(1797868800,1797868800))
        subprocess.run(["dpkg-deb","--root-owner-group","-Zxz","-b",str(stage),str(output)],env={**os.environ,"SOURCE_DATE_EPOCH":"1797868800"},check=True)
if __name__=="__main__":main()

