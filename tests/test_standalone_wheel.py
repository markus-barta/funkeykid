"""Start the installed console entry point offline, up to hardware discovery."""
from pathlib import Path
import shutil
import subprocess
import sys


def test_installed_wheel_loads_default_language(tmp_path):
    root = Path(__file__).resolve().parents[1]
    src = tmp_path / "src"
    src.mkdir()
    for name in ("pyproject.toml", "funkeykid.py", "aiaccounts.py", "atomicwrite.py"):
        shutil.copy(root / name, src)
    shutil.copytree(root / "lang", src / "lang")
    pip = [sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir"]
    subprocess.run([*pip, "wheel", "--no-index", "--no-deps", "--no-build-isolation", str(src)],
                   cwd=tmp_path, check=True)
    wheel, = tmp_path.glob("funkeykid-*.whl")
    subprocess.run([*pip, "install", "--no-index", "--no-deps", "--target", "installed", str(wheel)],
                   cwd=tmp_path, check=True)
    (tmp_path / "config.json").write_text('{"tts":{"cache_dir":"tts-cache"}}')
    subprocess.run([sys.executable, "-I", "-c", """
from importlib.metadata import distribution
import os, sys
from pathlib import Path
from types import SimpleNamespace
target = Path("installed").resolve()
sys.path.insert(0, str(target))
sys.modules["evdev"] = SimpleNamespace()
os.environ.pop("FUNKEYKID_LANG_DIR", None)
os.environ["FUNKEYKID_CONFIG"] = "config.json"
entry, = [e for e in distribution("funkeykid").entry_points if e.name == "funkeykid"]
main = entry.load()
import funkeykid
assert Path(funkeykid.__file__).parent == target
load = funkeykid.load_language_pack
class Loaded(Exception):
    pass
def check(folder, language):
    assert Path(folder) == target / "lang"
    assert language == "de-AT" and load(folder, language)["letters"]["A"]["word"] == "Affe"
    raise Loaded
funkeykid.load_language_pack = check
try:
    main()
except Loaded:
    pass
else:
    raise AssertionError("entry point skipped language loading")
"""], cwd=tmp_path, check=True)
