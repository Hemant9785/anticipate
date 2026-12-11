"""Record test evidence in temporary storage, never the user's debug history."""
import pytest
from harness.debug import recorder as debug


@pytest.fixture(autouse=True)
def isolated_debug_recorder(tmp_path, monkeypatch):
    value = debug.Recorder(tmp_path / "debug" / "trace.db")
    monkeypatch.setattr(debug, "recorder", value)
    monkeypatch.setattr(debug, "_warned", False)
    return value


@pytest.fixture(autouse=True)
def offline_storage(tmp_path, monkeypatch):
    """Keep test imports and accidental default clients away from live user data."""
    import httpx
    import sqlite3
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]/"data"
    def redirected(path):
        try: return tmp_path/"isolated-data"/Path(path).absolute().relative_to(root)
        except (ValueError,TypeError): return path
    original_open, original_mkdir, original_connect=Path.open, Path.mkdir, sqlite3.connect
    def local_open(path,*args,**kwargs):
        target=redirected(path)
        if target!=path: original_mkdir(target.parent,parents=True,exist_ok=True)
        return original_open(target,*args,**kwargs)
    monkeypatch.setattr(Path,"open",local_open)
    monkeypatch.setattr(Path,"mkdir",lambda path,*a,**kw:original_mkdir(redirected(path),*a,**kw))
    monkeypatch.setattr(sqlite3,"connect",lambda path,*a,**kw:original_connect(str(redirected(path)),*a,**kw))
    def no_network(*a,**kw): raise RuntimeError("Tests require fake HTTP clients")
    monkeypatch.setattr(httpx,"get",no_network)
    monkeypatch.setattr(httpx,"post",no_network)
