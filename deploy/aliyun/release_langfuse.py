"""Pinned Langfuse SDK release with a separate venv; Cloud export remains disabled."""
import hashlib
import importlib.util
import json
import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path("/opt/anlan2")
BASE = ROOT / "releases/conversation-summary-20261216"
NEW = ROOT / "releases/langfuse-20261217"
BACKUP = ROOT / "shared/before-langfuse-20261217"
HELPER = ROOT / "release-engineering-20261119.py"
HELPER_SHA = "5d4a17f5f3a7bf5a7e400b2619aa66ae57d53abedbb4cff8e6ca8a49e3d9ad88"
WHEEL_SHA = "7dcdcd0759ad8ac7cc00adbb350966ed727c3db3b9c95cb7449c0658b2c04d37"
DEPS_SHA = "a594a9b02c586e2e680ffba5409b4fd7eea730e90c6614797b1d776f8de78f5a"
DEPS = ROOT / "shared/langfuse-20261217/dependencies"

def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def load_release():
    if digest(HELPER) != HELPER_SHA:
        raise ValueError("Unexpected release helper")
    if not all(re.fullmatch(r"[a-f0-9]{64}", s) for s in (WHEEL_SHA, DEPS_SHA)):
        raise ValueError("Artifacts not pinned")
    spec = importlib.util.spec_from_file_location("langfuse_engineering_release", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.BASE, module.NEW, module.BACKUP, module.WHEEL_SHA = BASE, NEW, BACKUP, WHEEL_SHA
    module.REQUIRED |= {"anlan/infrastructure/observability.py"}

    query_factory = module.query_helper
    def queries():
        q = query_factory()
        signature = q.dependency_signature
        def normalized(wheel):
            requirements, python = signature(wheel)
            if Path(wheel).resolve() != (BASE / module.WHEEL_NAME).resolve():
                module.require("langfuse==5.3.0" in requirements, "Langfuse pin missing")
            return [r for r in requirements if r != "langfuse==5.3.0"], python
        q.dependency_signature = normalized
        return q
    module.query_helper = queries
    original = module.verify_dependencies
    def verify(h, release):
        if release == NEW:
            module.require(digest(DEPS / "manifest.json") == DEPS_SHA, "SDK manifest changed")
            manifest = json.loads((DEPS / "manifest.json").read_text())
            venv = NEW / "venv"
            if venv.is_symlink():
                module.require(venv.resolve() == (BASE / "venv").resolve(),
                               "Unexpected venv link")
                # Remove the new release's link, then copy. The baseline venv is untouched.
                venv.unlink()
                shutil.copytree((BASE / "venv").resolve(), venv, symlinks=True)
                site = venv / "lib/python3.13/site-packages"
                for record in manifest:
                    filename = record["filename"]
                    module.require(PurePosixPath(filename).name == filename, "Invalid SDK file")
                    wheel = DEPS / filename
                    module.require(digest(wheel) == record["sha256"], "SDK wheel changed")
                    with zipfile.ZipFile(wheel) as archive:
                        for item in archive.infolist():
                            path = PurePosixPath(item.filename)
                            module.require(not path.is_absolute() and ".." not in path.parts
                                           and ":" not in item.filename
                                           and "\\" not in item.filename
                                           and (item.external_attr >> 16) & 0o170000 != 0o120000
                                           and ".data" not in path.parts,
                                           "Invalid SDK archive member")
                            target = site / item.filename
                            if item.is_dir():
                                target.mkdir(parents=True, exist_ok=True)
                                continue
                            data = archive.read(item)
                            module.require(not target.exists() or target.read_bytes() == data,
                                           "SDK would overwrite an existing dependency")
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(data)
                (NEW / "sdk-dependencies.json").write_text(json.dumps(manifest))
            module.require((NEW / "sdk-dependencies.json").is_file(), "SDK install incomplete")
            module.require(json.loads((NEW / "sdk-dependencies.json").read_text()) == manifest,
                           "Installed SDK manifest changed")
            code = """
import importlib.metadata as m,json
from packaging.requirements import Requirement
from packaging.markers import default_environment
pins=json.loads(__import__('sys').argv[1])
for p in pins:
 assert m.version(p['name'])==p['version']
 for raw in m.requires(p['name']) or []:
  r=Requirement(raw)
  if r.marker and not r.marker.evaluate({**default_environment(),'extra':''}): continue
  assert m.version(r.name) in r.specifier,(p['name'],r.name)
import langfuse
assert __import__('pathlib').Path(langfuse.__file__).is_relative_to(
 __import__('pathlib').Path(__import__('sys').prefix))
print(json.dumps({'sdk':'5.3.0','packages':len(pins),'dependencies_satisfied':True}))
"""
            h.command(str(venv / "bin/python"), "-I", "-c", code, json.dumps(manifest),
                      env=h.environment())
        return original(h, release)
    module.verify_dependencies = verify
    return module

if __name__ == "__main__":
    raise SystemExit(load_release().main())
