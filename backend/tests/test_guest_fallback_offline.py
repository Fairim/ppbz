"""Проверка офлайн-установки обработчика без обращения к Docker или модели."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAT = "backend/app/api/chat.py"
INSTALLER = "scripts/install_guest_fallback_offline.sh"
DOCKER = r'''
import json, os, shutil, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['FAKE_CONTAINER'])
with open(os.environ['FAKE_DOCKER_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\n')
def mapped(value):
    return root / value.removeprefix('backend:').lstrip('/')
if args == ['compose', 'ps', '-q', 'backend']:
    print('backend')
elif args[:2] == ['compose', 'cp']:
    source, target = args[2:]
    source = mapped(source) if source.startswith('backend:') else Path(source)
    target = mapped(target) if target.startswith('backend:') else Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
elif args[:4] == ['compose', 'exec', '-T', 'backend']:
    cmd = args[4:]
    if cmd[:2] == ['mkdir', '-p']:
        mapped(cmd[2]).mkdir(parents=True, exist_ok=True)
    elif cmd[:2] == ['python', '-c']:
        sys.exit(1 if os.environ['FAIL_STAGE'] == 'health' else 0)
    elif cmd[:2] == ['python', '-']:
        if os.environ['FAIL_STAGE'] == 'probe': sys.exit(9)
        result = subprocess.run([sys.executable, '-', str(mapped(cmd[2]))],
                                input=sys.stdin.buffer.read())
        sys.exit(result.returncode)
    else:
        sys.exit('unexpected exec: ' + repr(cmd))
elif args != ['compose', 'restart', 'backend']:
    sys.exit('unexpected docker: ' + repr(args))
'''


@pytest.mark.parametrize("fail_stage", ["", "probe", "health"])
def test_installer_validates_updates_and_restores(tmp_path, fail_stage):
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text(f"#!{sys.executable}\n" + DOCKER)
    docker.chmod(0o755)
    sleep = binary / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    bundle = tmp_path / "bundle with spaces"
    for rel in (CHAT, INSTALLER):
        target = bundle / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, target)
    (bundle / "SHA256SUMS").write_text("".join(
        hashlib.sha256((bundle / rel).read_bytes()).hexdigest() + "  " + rel + "\n"
        for rel in (CHAT, INSTALLER)))
    project = tmp_path / "rag with spaces"
    source = project / CHAT
    source.parent.mkdir(parents=True)
    source.write_text("# old source\n")
    (project / "docker-compose.yml").write_text("services: {}\n")
    container = tmp_path / "container"
    live = container / "app" / CHAT
    live.parent.mkdir(parents=True)
    live.write_text("# old container\n")
    log = tmp_path / "docker.jsonl"
    env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"],
           "PYTHONPATH": str(ROOT / "backend"), "FAKE_CONTAINER": str(container),
           "FAKE_DOCKER_LOG": str(log), "FAIL_STAGE": fail_stage}
    result = subprocess.run(["bash", str(bundle / INSTALLER), str(project)], env=env,
                            capture_output=True, text=True, timeout=30)
    assert (result.returncode != 0) == bool(fail_stage), result.stdout + result.stderr
    if fail_stage:
        assert source.read_text() == "# old source\n"
        assert live.read_text() == "# old container\n"
    else:
        assert source.read_bytes() == live.read_bytes() == (ROOT / CHAT).read_bytes()
    backups = list(project.glob("guest-fallback-backups/*"))
    assert len(backups) == (0 if fail_stage == "probe" else 1)
    if backups:
        assert (backups[0] / "chat.source.py").read_text() == "# old source\n"
        assert (backups[0] / "chat.container.py").read_text() == "# old container\n"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert not any(call[:2] in (["compose", "up"], ["compose", "build"], ["compose", "run"])
                   for call in calls)
