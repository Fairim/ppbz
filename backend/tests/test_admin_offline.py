"""Комплект и установка проверяются без Docker daemon, сети и рабочей базы."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("build_admin_offline", ROOT / "scripts/build_admin_offline.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

DOCKER = r'''
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
folder = Path(os.environ['FAKE_STATE'])
failure = os.environ.get('FAIL_STAGE', '')
with (folder / 'docker.jsonl').open('a') as log:
    log.write(json.dumps(args) + '\n')
if args == ['compose', 'ps', '-q', 'backend']:
    print('offline-backend')
elif args[:2] == ['inspect', '--format']:
    print('/app/storage' if '.Mounts' in args[2] else 'rag_model-backend:latest')
elif args[0] == 'commit':
    print('sha256:snapshot')
elif args[0] == 'build':
    assert '--pull=false' in args and '--network=none' in args
    assert (Path(args[-1]) / 'frontend/src/model-names.js').read_text() == '// custom model names\n'
    if failure == 'build': sys.exit(12)
elif args[0] == 'run':
    assert '--network=none' in args
    if failure == 'probe': sys.exit(13)
elif args[0] == 'tag':
    if ':before-admin-' in args[1]: (folder / 'restored').touch()
elif args[:2] == ['compose', 'up']:
    assert '--no-deps' in args and '--no-build' in args and args[args.index('--pull') + 1] == 'never'
    if failure == 'start' and not (folder / 'restored').exists(): sys.exit(14)
elif args[:4] == ['compose', 'exec', '-T', 'backend']:
    cmd = args[4:]
    if cmd[:2] == ['python', '-c']:
        if 'storage_dir.resolve()' in cmd[2]:
            print('/unmounted' if failure == 'storage' else '/app/storage')
        elif failure == 'health' and not (folder / 'restored').exists():
            sys.exit(15)
    elif cmd == ['python', '-']:
        if failure == 'admin': sys.exit(16)
        env = {**os.environ, 'RAG_STORAGE_DIR': str(folder / 'storage'), 'PYTHONPATH': str(Path(os.environ['PROJECT_ROOT']) / 'backend')}
        result = subprocess.run([sys.executable, '-'], input=sys.stdin.buffer.read(), env=env)
        sys.exit(result.returncode)
    else: sys.exit('unexpected exec: ' + repr(cmd))
elif args[:2] == ['compose', 'logs'] or args[:2] == ['image', 'inspect']:
    pass
else: sys.exit('unexpected docker command: ' + repr(args))
'''


@pytest.fixture
def offline(tmp_path):
    bundle = tmp_path / "bundle with spaces"
    for name, data in builder.payload().items():
        target = bundle / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    project = tmp_path / "rag with spaces"
    for name, content in {
        "docker-compose.yml": "services: {}\n",
        ".env": "RAG_LLM_MODEL=custom-model\nRAG_AUTH_COOKIE_SECURE=true\n# keep this comment\n",
        "backend/app/main.py": "# previous server\n",
        "frontend/index.html": "previous frontend\n",
        "frontend/src/model-names.js": "// custom model names\n",
        "storage/verified/doc.json": "{\"keep\":true}\n",
    }.items():
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text(f"#!{sys.executable}\n" + DOCKER)
    docker.chmod(0o755)
    sleep = binary / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"],
           "PROJECT_ROOT": str(ROOT), "FAKE_STATE": str(state)}
    return bundle, project, state, env


def run(offline, mode="--http"):
    bundle, project, _, env = offline
    return subprocess.run(["bash", str(bundle / "activate.sh"), str(project), mode], env=env,
                          capture_output=True, text=True, timeout=45)


@pytest.mark.parametrize("failure", ["", "build", "probe", "start", "health", "admin", "storage"])
def test_offline_activation_or_rollback(offline, failure):
    _, project, state, env = offline
    env["FAIL_STAGE"] = failure
    old = {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    result = run(offline)
    assert (result.returncode != 0) == bool(failure), result.stdout + result.stderr
    if failure:
        for path, contents in old.items():
            assert (project / path).read_bytes() == contents, path
        assert not (project / "backend/app/user_auth.py").exists()
        assert not (project / "frontend/admin/index.html").exists()
    else:
        assert "Пароль администратора:" in result.stdout
        assert (project / "backend/app/user_auth.py").read_bytes() == (ROOT / "backend/app/user_auth.py").read_bytes()
        assert (project / "frontend/admin/index.html").exists()
        assert (project / ".env").read_text() == "RAG_LLM_MODEL=custom-model\n# keep this comment\n\nRAG_AUTH_COOKIE_SECURE=false\n"
        assert (project / "frontend/src/model-names.js").read_bytes() == old[Path("frontend/src/model-names.js")]
    assert (project / "storage/verified/doc.json").read_bytes() == old[Path("storage/verified/doc.json")]
    calls = [json.loads(line) for line in (state / "docker.jsonl").read_text().splitlines()]
    assert not any("pull" == call[0] or call[:2] == ["compose", "build"] for call in calls)
    assert not any(call[:2] == ["compose", "up"] for call in calls) if failure in {"build", "probe", "storage"} else True
    if failure in {"start", "health", "admin"}:
        assert (state / "restored").exists()


def test_repeat_activation_preserves_credentials_and_manual_rollback(offline):
    _, project, state, env = offline
    first = run(offline, "--https")
    assert first.returncode == 0, first.stderr
    database = state / "storage/security/users.sqlite3"
    import sqlite3
    with sqlite3.connect(database) as db:
        encoded = db.execute("SELECT password_hash FROM users WHERE role='admin'").fetchone()[0]
    second = run(offline)
    assert second.returncode == 0, second.stderr
    assert "уже существует" in second.stdout and "Пароль администратора:" not in second.stdout
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT password_hash FROM users WHERE role='admin'").fetchone()[0] == encoded
    backups = sorted((project / "admin-backups").iterdir())
    result = subprocess.run(["bash", str(backups[0] / "rollback.sh")], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (project / "backend/app/main.py").read_text() == "# previous server\n"
    assert (project / "frontend/index.html").read_text() == "previous frontend\n"
    assert "RAG_AUTH_COOKIE_SECURE=true" in (project / ".env").read_text()
    assert database.exists()


def test_corrupted_bundle_fails_before_docker(offline):
    bundle, _, state, _ = offline
    (bundle / "frontend/index.html").write_text("corrupted")
    result = run(offline)
    assert result.returncode != 0
    assert not (state / "docker.jsonl").exists()


def test_archive_content_and_checksums(tmp_path):
    archive = builder.build(tmp_path / "ppbz-admin-offline.tar.gz")
    with tarfile.open(archive) as stream:
        names = stream.getnames()
        assert {"activate.sh", "INSTALL.txt", "SHA256SUMS", "frontend/admin/index.html", "backend/app/user_auth.py"} <= set(names)
        assert not any(any(part in {".env", ".git", "node_modules", "storage", "models", "__pycache__"} for part in Path(name).parts) for name in names)
        assert all(not name.startswith("/") and ".." not in Path(name).parts for name in names)
        for line in stream.extractfile("SHA256SUMS").read().decode().splitlines():
            digest, name = line.split("  ", 1)
            assert hashlib.sha256(stream.extractfile(name).read()).hexdigest() == digest
    assert archive.with_name(archive.name + ".sha256").read_text().startswith(hashlib.sha256(archive.read_bytes()).hexdigest())
    second = builder.build(tmp_path / "again.tar.gz")
    assert second.read_bytes() == archive.read_bytes()


def test_real_preflight_without_model_or_network():
    result = subprocess.run([sys.executable, str(ROOT / "scripts/check_admin_offline.py"), "--frontend", str(ROOT / "frontend")],
                            env={**os.environ, "PYTHONPATH": str(ROOT / "backend")}, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
