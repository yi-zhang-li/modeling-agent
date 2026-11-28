"""Execute generated programs only inside a constrained Docker container."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
from uuid import uuid4

from .assistant import input_manifest, program_current
from .store import now

IMAGE = "modeling-agent-runner:0.2"


class ExecutionError(ValueError):
    pass


def readiness():
    binary = shutil.which("docker")
    if not binary:
        return {"ready": False, "message": "未检测到 Docker。可生成并下载程序；隔离执行需安装 Docker Desktop 并构建 runner 镜像。"}
    try:
        r = subprocess.run([binary, "image", "inspect", IMAGE], capture_output=True, timeout=12)
        ok = r.returncode == 0
        return {"ready": ok, "message": "隔离执行环境可用。" if ok else "请启动 Docker 并运行 build-runner-windows.bat 构建执行镜像。"}
    except (OSError, subprocess.TimeoutExpired):
        return {"ready": False, "message": "Docker 未就绪或响应超时。"}


def execute(store, p, program, timeout=120, cancelled=lambda: False):
    if not program_current(p, program):
        raise ExecutionError("实验程序已过期。请根据当前方案和任务重新生成。")
    status = readiness()
    if not status["ready"]:
        raise ExecutionError(status["message"])
    timeout = max(15, min(int(timeout), 600))
    run_id = "RUN-" + uuid4().hex[:12]
    root = (store.root / p["id"] / "runs" / run_id).resolve()
    inputs, outputs = root / "inputs", root / "outputs"
    inputs.mkdir(parents=True)
    outputs.mkdir()
    if os.name != "nt":
        outputs.chmod(0o777)
    for s in p["sources"]:
        src = store.blob(p["id"], s["id"])
        shutil.copyfile(src, inputs / (s["id"] + s["ext"]))
    manifest = input_manifest(p)
    (inputs / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    script = root / "run.py"
    script.write_text(program["code"], encoding="utf-8")
    name = "modeling-" + uuid4().hex
    command = ["docker", "run", "--rm", "--pull=never", "--name", name,
               "--network", "none", "--memory", "1g", "--memory-swap", "1g", "--cpus", "2",
               "--pids-limit", "96", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--user", "65534:65534", "--ulimit", "fsize=16777216:16777216",
               "--tmpfs", "/tmp:rw,noexec,nosuid,size=134217728", "--workdir", "/outputs",
               "--env", "MPLCONFIGDIR=/tmp/mpl", "--env", "HOME=/tmp", "--env", "OPENBLAS_NUM_THREADS=1",
               "--mount", f"type=bind,source={inputs},target=/inputs,readonly",
               "--mount", f"type=bind,source={script},target=/app/run.py,readonly",
               "--mount", f"type=bind,source={outputs},target=/outputs",
               IMAGE, "python", "-B", "/app/run.py"]
    started = time.monotonic()
    logpath = root / "console.txt"
    reason = ""
    proc = None
    try:
        with logpath.open("wb") as log:
            proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            while proc.poll() is None:
                if cancelled():
                    reason = "任务已取消。"
                elif time.monotonic() - started > timeout:
                    reason = f"程序超过 {timeout} 秒限制。"
                elif logpath.stat().st_size > 2_000_000:
                    reason = "运行日志超出 2 MB 限制。"
                else:
                    count = total = 0
                    for entry in outputs.rglob("*"):
                        count += 1
                        if entry.is_symlink():
                            reason = "输出中出现不允许的符号链接。"
                            break
                        if entry.is_file():
                            total += entry.stat().st_size
                        if count > 300 or total > 45_000_000:
                            reason = "输出文件数量或总大小超过限制。"
                            break
                if reason:
                    subprocess.run(["docker", "kill", name], capture_output=True, timeout=15)
                    break
                time.sleep(.2)
            proc.wait(timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        reason = "隔离执行进程异常，请检查 Docker 状态。"
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
    logtext = logpath.read_text(encoding="utf-8", errors="replace")[:20000] if logpath.exists() else ""
    record = {"id": run_id, "at": now(), "program_id": program["id"], "code_sha256": program["sha256"],
              "image": IMAGE, "inputs": manifest, "seconds": round(time.monotonic() - started, 2),
              "exit_code": proc.returncode if proc else None, "console": logtext,
              "plan_version": program["plan_version"], "task_artifact_id": program["task_artifact_id"]}
    p.setdefault("runs", []).append(record)
    if reason or not proc or proc.returncode != 0:
        record.update({"status": "failed", "error": reason or "程序退出码非零；请查看运行日志后修改代码。"})
        raise ExecutionError(record["error"])
    files = []
    total = 0
    for path in outputs.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or stat.S_ISREG(path.stat().st_mode)):
            record.update({"status": "failed", "error": "输出包含非普通文件。"})
            raise ExecutionError(record["error"])
        if not path.is_file():
            continue
        total += path.stat().st_size
        if path.stat().st_size > 16_777_216 or total > 45_000_000 or len(files) >= 200:
            record.update({"status": "failed", "error": "输出超出文件限制。"})
            raise ExecutionError(record["error"])
        files.append(path)
    resultfile = outputs / "result.json"
    try:
        if not resultfile.is_file() or resultfile.stat().st_size > 1_000_000:
            raise ValueError()
        result = json.loads(resultfile.read_text(encoding="utf-8-sig"))
        if not isinstance(result, dict) or not isinstance(result.get("summary"), str) or not result["summary"].strip():
            raise ValueError()
        if not isinstance(result.get("metrics"), list):
            raise ValueError()
        json.dumps(result, allow_nan=False)
    except (ValueError, OSError, TypeError):
        record.update({"status": "failed", "error": "程序未提供有效 result.json（必须含 summary、metrics，且不能有 NaN/Infinity）。"})
        raise ExecutionError(record["error"]) from None
    record.update({"status": "completed", "result": result})
    attachments = [(path.relative_to(outputs).as_posix(), path.suffix, path.read_bytes()) for path in files]
    attachments += [("source/run.py", ".py", program["code"].encode()),
                    ("source/run_manifest.json", ".json", json.dumps(record, ensure_ascii=False, indent=2).encode())]
    provenance = {"executed": True, "type": "docker_python", "run_id": run_id,
                  "code_sha256": program["sha256"], "image": IMAGE, "inputs": manifest}
    return result, attachments, provenance
