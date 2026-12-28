"""Компиляция пользовательских HTML и применение frontend без npm или сети."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULES = Path(os.environ.get("FRONTEND_TOOLKIT_MODULES", str(ROOT / "frontend/node_modules"))).resolve()

DOCKER = r'''
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['FAKE_CONTAINER'])
state = Path(os.environ['FAKE_STATE'])
with (state / 'calls.jsonl').open('a') as log: log.write(json.dumps(args) + '\n')
def mapped(value): return root / value.split(':', 1)[1].lstrip('/')
if args == ['compose', 'ps', '-q', 'backend']: print('test-backend')
elif args[:2] == ['inspect', '--format']: print('rag_model-backend:latest')
elif args[0] == 'commit': print('sha256:snapshot')
elif args[0] == 'build':
    assert '--pull=false' in args and '--network=none' in args
    staged = Path(args[-1]) / 'frontend/src/components/ChatView.render.js'
    assert 'Уникальное название MSI' in staged.read_text()
    if os.environ.get('FAIL_STAGE') == 'build': sys.exit(12)
elif args[0] == 'cp':
    source, target = args[1:]
    source = mapped(source) if source.startswith('test-backend:') else Path(source)
    target = mapped(target) if target.startswith('test-backend:') else Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir(): shutil.copytree(source, target, dirs_exist_ok=True)
    else: shutil.copyfile(source, target)
elif args[:3] == ['exec', '-i', 'test-backend']:
    sys.stdin.read()
    if os.environ.get('FAIL_STAGE') == 'http': sys.exit(13)
    manifest = json.loads((root / args[-1].lstrip('/')).read_text())
    import hashlib
    for path, digest in manifest['files'].items():
        assert hashlib.sha256((root / 'app/frontend' / path).read_bytes()).hexdigest() == digest
elif args[0] == 'tag': pass
else: sys.exit('Unexpected docker: ' + repr(args))
'''


@pytest.fixture
def offline(tmp_path):
    node = shutil.which("node")
    if not node or not MODULES.is_dir():
        pytest.skip("Для тестов комплекта нужны Node.js и уже установленные Vue devDependencies")
    kit = tmp_path / "compiler with spaces"
    kit.mkdir()
    for source, target in [("update_frontend_offline.sh", "update.sh"),
                           ("rollback_frontend_offline.sh", "rollback.sh"),
                           ("compile_frontend_offline.mjs", "compile.mjs")]:
        shutil.copyfile(ROOT / "scripts" / source, kit / target)
    (kit / "runtime").mkdir()
    (kit / "runtime/node-linux-arm64.tar.xz").write_bytes(b"test-runtime")
    (kit / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(kit)}\n"
        for p in kit.rglob("*") if p.is_file() and p.name != "SHA256SUMS"))
    project = tmp_path / "MSI rag"
    (project / "frontend").mkdir(parents=True)
    for part in ("index.html", "src", "vendor", "login", "admin", "plain"):
        source, target = ROOT / "frontend" / part, project / "frontend" / part
        if source.is_dir(): shutil.copytree(source, target)
        else: shutil.copyfile(source, target)
    (project / "docker-compose.yml").write_text("services: {}\n")
    chat = project / "frontend/src/components/ChatView.template.html"
    chat.write_text(chat.read_text().replace("Документы · ассистент", "Уникальное название MSI"))
    login = project / "frontend/src/components/LoginForm.template.html"
    login.write_text(login.read_text().replace("Вход в чат", "Моя форма MSI"))
    container = tmp_path / "container"
    shutil.copytree(ROOT / "frontend/src", container / "app/frontend/src")
    shutil.copyfile(ROOT / "frontend/index.html", container / "app/frontend/index.html")
    state = tmp_path / "state"
    state.mkdir()
    binary = tmp_path / "bin"
    binary.mkdir()
    for name, text in {
        "docker": f"#!{sys.executable}\n" + DOCKER,
        "uname": '#!/bin/sh\nif [ "$1" = -s ]; then echo Linux; else echo aarch64; fi\n',
        "tar": f'''#!{sys.executable}
import sys
from pathlib import Path
target = Path(sys.argv[sys.argv.index('-C') + 1]) / 'bin/node'
target.parent.mkdir(parents=True)
target.write_text('#!/bin/sh\\nexec "{node}" "$@"\\n')
target.chmod(0o755)
''',
    }.items():
        path = binary / name
        path.write_text(text)
        path.chmod(0o755)
    env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"],
           "NODE_PATH": str(MODULES), "FAKE_CONTAINER": str(container), "FAKE_STATE": str(state)}
    return kit, project, container, state, env


@pytest.mark.parametrize("failure", ["", "template", "build", "http"])
def test_compile_user_changes_and_update_or_restore(offline, failure):
    kit, project, container, state, env = offline
    env["FAIL_STAGE"] = failure
    old_render = (project / "frontend/src/components/ChatView.render.js").read_bytes()
    if failure == "template":
        template = project / "frontend/src/components/ChatView.template.html"
        template.write_text('<div v-if="broken +">Unclosed')
    result = subprocess.run(["bash", str(kit / "update.sh"), str(project)], env=env,
                            capture_output=True, text=True, timeout=30)
    assert bool(result.returncode) == bool(failure), result.stdout + result.stderr
    live_render = container / "app/frontend/src/components/ChatView.render.js"
    if failure:
        assert live_render.read_bytes() == old_render
        assert (project / "frontend/src/components/ChatView.render.js").read_bytes() == old_render
    else:
        assert "Уникальное название MSI" in live_render.read_text()
        assert "Моя форма MSI" in (container / "app/frontend/src/components/LoginForm.render.js").read_text()
        assert live_render.read_bytes() == (project / "frontend/src/components/ChatView.render.js").read_bytes()
        assert "Уникальное название MSI" in (project / "frontend/src/components/ChatView.template.html").read_text()
    calls = [json.loads(line) for line in (state / "calls.jsonl").read_text().splitlines()]
    assert not any(c[0] == "pull" or c[:2] in (["compose", "up"], ["compose", "restart"]) for c in calls)
    if failure == "template":
        assert not any(c[0] in {"cp", "commit", "build", "tag"} for c in calls)


def test_portable_compiler_matches_repository_generator(tmp_path):
    if not MODULES.is_dir() or not shutil.which("node"):
        pytest.skip("Нет devDependencies")
    output = tmp_path / "frontend"
    result = subprocess.run(["node", str(ROOT / "scripts/compile_frontend_offline.mjs"), str(ROOT / "frontend"), str(output)],
                            env={**os.environ, "NODE_PATH": str(MODULES)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    for generated in (output / "src/components").glob("*.render.js"):
        assert generated.read_bytes() == (ROOT / "frontend/src/components" / generated.name).read_bytes()
