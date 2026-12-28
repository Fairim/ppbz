"""Exercise shell paths and offline installation/rollback with a fake Docker CLI."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKER = r'''
import json, os, shutil, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['FAKE_CONTAINER'])
with open(os.environ['FAKE_DOCKER_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\n')
def mapped(value):
    return root / value.removeprefix('backend:').lstrip('/')
if args[:4] == ['compose', 'ps', '-q', 'backend']:
    print('offline-backend')
elif args[:2] == ['compose', 'cp']:
    source, target = args[2:]
    live = target.startswith('backend:/app/')
    marker = root / 'failure-used'
    if live and os.environ.get('FAIL_UPDATE') and not marker.exists():
        marker.touch()
        sys.exit(17)
    source = mapped(source) if source.startswith('backend:') else Path(source)
    target = mapped(target) if target.startswith('backend:') else Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir(): shutil.copytree(source, target, dirs_exist_ok=True)
    else: shutil.copyfile(source, target)
elif args[:4] == ['compose', 'exec', '-T', 'backend']:
    cmd = args[4:]
    if cmd[:2] == ['mkdir', '-p']:
        mapped(cmd[2]).mkdir(parents=True, exist_ok=True)
    elif cmd[:2] == ['test', '-f']:
        sys.exit(0 if mapped(cmd[2]).is_file() else 1)
    elif cmd[0] == 'rm':
        path = mapped(cmd[-1])
        if path.is_dir(): shutil.rmtree(path)
        else: path.unlink(missing_ok=True)
    elif cmd[0] == 'python':
        if os.environ.get('FAIL_PREFLIGHT'):
            sys.exit('simulated incompatible backend dependency')
        env = {**os.environ, 'PYTHONPATH': str(root / 'app/backend')}
        tail = [str(mapped(x)) if x.startswith(('/tmp/', '/app/')) else x for x in cmd[1:]]
        result = subprocess.run([sys.executable, *tail], input=sys.stdin.buffer.read(), env=env)
        sys.exit(result.returncode)
    else:
        sys.exit('unexpected exec: ' + repr(cmd))
elif args[:2] not in (['compose', 'run'], ['compose', 'restart']):
    sys.exit('unexpected docker: ' + repr(args))
'''


@pytest.fixture
def offline(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text(f"#!{sys.executable}\n" + DOCKER)
    docker.chmod(0o755)
    curl = binary / "curl"
    curl.write_text('#!/bin/sh\n[ "${FAIL_HEALTH:-0}" != 1 ]\n')
    curl.chmod(0o755)
    sleep = binary / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    container = tmp_path / "container"
    env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"],
           "FAKE_CONTAINER": str(container), "FAKE_DOCKER_LOG": str(tmp_path / "docker.jsonl")}
    return tmp_path, container, env


@pytest.mark.parametrize("source_kind", ["project", "storage", "verified", "file"])
def test_from_ocr_preserves_verified_path_and_mounts_current_modules(offline, source_kind):
    tmp_path, _, env = offline
    project = tmp_path / "OCR with spaces"
    verified = project / "storage/verified"
    verified.mkdir(parents=True)
    document = verified / "a.json"
    document.write_text("{}")
    source = {"project": project, "storage": verified.parent, "verified": verified, "file": document}[source_kind]
    result = subprocess.run(["bash", str(ROOT / "rag.sh"), "from-ocr", str(source), "--no-llm"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in Path(env["FAKE_DOCKER_LOG"]).read_text().splitlines()]
    run, = [c for c in calls if c[:2] == ["compose", "run"]]
    assert "--no-deps" in run and run[run.index("--pull") + 1] == "never"
    assert str(project / "storage") + ":/import/0/storage:ro" in run
    assert "/import/0/storage/verified" + ("/a.json" if source_kind == "file" else "") in run
    assert any(c.endswith(":/app/backend/app/ocr_import.py:ro") for c in run)
    assert any(c.endswith(":/app/backend/app/ocr_verified.py:ro") for c in run)
    assert any(c.endswith(":/app/backend/app/rag/index.py:ro") for c in run)
    assert any(c.endswith(":/app/backend/app/config.py:ro") for c in run)
    assert any(c.endswith(":/app/backend/app/ingest.py:ro") for c in run)


def test_from_ocr_rejects_rag_folder_before_docker(offline):
    tmp_path, _, env = offline
    folder = tmp_path / "OCR/storage/rag"
    folder.mkdir(parents=True)
    result = subprocess.run(["bash", str(ROOT / "rag.sh"), "from-ocr", str(folder)], env=env,
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert not Path(env["FAKE_DOCKER_LOG"]).exists()


@pytest.mark.parametrize("installer,failure", [
    ("verified_import", ""), ("verified_import", "copy"),
    ("directory", ""), ("directory", "copy"), ("directory", "preflight"), ("directory", "health"),
])
def test_installer_updates_live_and_source_or_rolls_back(offline, failure, installer):
    tmp_path, container, env = offline
    project = tmp_path / "rag"
    (project / "backend/app").mkdir(parents=True)
    (project / "docker-compose.yml").write_text("services: {}\n")
    (project / "rag.sh").write_text("# old shell\n")
    (project / "backend/app/ocr_import.py").write_text("# old source\n")
    shutil.copytree(ROOT / "backend/app", container / "app/backend/app", ignore=shutil.ignore_patterns('__pycache__'))
    (container / "app/backend/app/ocr_verified.py").unlink()
    old_live = b"# old container module\n"
    (container / "app/backend/app/ocr_import.py").write_bytes(old_live)
    bundle = tmp_path / "bundle"
    files = ["rag.sh", "backend/app/ocr_import.py", "backend/app/ocr_verified.py"]
    if installer == "directory":
        files += ["backend/app/" + name for name in (
            'config.py', 'ingest.py', 'b1_core/models.py', 'b5_chunking/table_parser.py', 'b5_chunking/directory_parser.py',
            'b5_chunking/linearizer.py', 'b5_chunking/chunker.py', 'rag/index.py')]
    files.append(f"scripts/install_{installer}_offline.sh")
    for rel in files:
        target = bundle / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, target)
    import hashlib
    (bundle / "SHA256SUMS").write_text("".join(
        hashlib.sha256((bundle / rel).read_bytes()).hexdigest() + "  " + rel + "\n" for rel in files))
    if failure == "copy":
        env["FAIL_UPDATE"] = "1"
    elif failure == "preflight":
        env["FAIL_PREFLIGHT"] = "1"
    elif failure == "health":
        env["FAIL_HEALTH"] = "1"
    result = subprocess.run(["bash", str(bundle / files[-1]), str(project)], env=env,
                            capture_output=True, text=True)
    assert (result.returncode != 0) == bool(failure), result.stdout + result.stderr
    if failure:
        assert (project / "rag.sh").read_text() == "# old shell\n"
        assert (project / "backend/app/ocr_import.py").read_text() == "# old source\n"
        assert not (project / "backend/app/ocr_verified.py").exists()
        assert (container / "app/backend/app/ocr_import.py").read_bytes() == old_live
        assert not (container / "app/backend/app/ocr_verified.py").exists()
    else:
        for rel in files[:-1]:
            assert (project / rel).read_bytes() == (ROOT / rel).read_bytes()
        for rel in files[1:-1]:
            assert (container / "app" / rel).read_bytes() == (ROOT / rel).read_bytes()
    calls = [json.loads(line) for line in Path(env["FAKE_DOCKER_LOG"]).read_text().splitlines()]
    assert not any(c[:2] in (["compose", "up"], ["compose", "build"]) for c in calls)
    assert not any(c[:2] == ["compose", "run"] for c in calls)
    if failure == "preflight":
        assert not any(c[:2] == ["compose", "restart"] for c in calls)
        assert not list(project.glob("directory-backups/*"))
    if installer == 'verified_import':
        assert not any(c[:2] == ["compose", "restart"] for c in calls)
