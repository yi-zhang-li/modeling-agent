"""Compare team files against a downloaded project bundle."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

MANIFEST_NAME = "output-manifest.json"


def checksum(stream):
    digest = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def verify(bundle, role_files=()):
    from .questions import ROLES

    try:
        with ZipFile(bundle) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError("项目包有重名文件，请重新导出。")
            if MANIFEST_NAME not in names:
                raise ValueError("此项目包没有输出清单，请用 v0.9 或更新版本重新导出。")
            manifest = json.loads(archive.read(MANIFEST_NAME))
            files, questions = manifest["files"], manifest["questions"]
            if manifest["schema"] != 1 or set(files) != set(names) - {MANIFEST_NAME}:
                raise ValueError("输出清单与项目包中的文件不一致。")
            for name, expected in files.items():
                with archive.open(name) as stream:
                    if checksum(stream) != expected:
                        raise ValueError(f"{name} 与导出时的内容不同。")
            role_hashes = {}
            for q, value in questions.items():
                if not re.fullmatch(r"[a-f0-9]{64}", value):
                    raise ValueError(f"{q} 的输出指纹格式无效。")
                for role in ROLES:
                    name = f"questions/{q}/{role}.md"
                    fingerprint = "本问输出指纹　" + value
                    if fingerprint not in archive.read(name).decode().splitlines():
                        raise ValueError(f"{name} 的输出指纹与项目包不一致。")
                    role_hashes[files[name]] = name
    except (BadZipFile, KeyError, json.JSONDecodeError, UnicodeError, AttributeError, TypeError) as exc:
        raise ValueError("项目包或输出清单损坏，请重新导出。") from exc

    matched = {}
    for path in role_files:
        with Path(path).open("rb") as stream:
            name = role_hashes.get(checksum(stream))
        if not name:
            raise ValueError(f"{Path(path).name} 与该包中的三角色交接文件不同，请核对版本。")
        matched[str(path)] = name
    return len(files), questions, matched


def main():
    parser = argparse.ArgumentParser(description="核对项目包及各队员下载的角色交接是否来自同一次输出。")
    parser.add_argument("bundle", type=Path, help="导出的项目包 ZIP")
    parser.add_argument("role_files", nargs="*", type=Path, help="可附上独立下载的三角色 Markdown")
    args = parser.parse_args()
    try:
        count, versions, matched = verify(args.bundle, args.role_files)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"校验未通过　{exc}\n")
    print(f"校验通过　{count} 份包内文件，{len(versions)} 问逐问交接。")
    for path, name in matched.items():
        print(f"{path} 对应 {name}")


if __name__ == "__main__":
    main()
