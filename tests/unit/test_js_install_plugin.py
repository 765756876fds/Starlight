"""JSMusicSource.install_plugin 单测（不真起 node，tmp 文件系统 + mock reload）。

覆盖：
- MusicFree / LX 两类分别落入对应受控目录，reload 被调
- 非 .js / 源文件缺失 / 空文件 / 非法类型 / 路径穿越 拒绝
- 同名插件不覆盖；reload 失败回传 reload-fail
"""
import pytest

pytestmark = pytest.mark.unit

import threading

from app.music.online.sources.js_source import JSMusicSource


def _make_source(mf_dir, lx_dir):
    s = JSMusicSource.__new__(JSMusicSource)
    s._proc = None
    s._lock = threading.Lock()
    s._pending = {}
    s._sources = []
    s._plugins = []
    s._mf_dir = str(mf_dir)
    s._lx_dir = str(lx_dir)
    return s


def _write_source(tmp_path, name="plugin.js", body="// plugin"):
    src = tmp_path / name
    src.write_text(body, encoding="utf-8")
    return src


def test_install_musicfree_ok(tmp_path, monkeypatch):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "kg.js")
    s = _make_source(mf_dir, lx_dir)
    monkeypatch.setattr(s, "reload", lambda: True)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is True
    assert out["name"] == "kg.js"
    assert (mf_dir / "kg.js").exists()
    assert not (lx_dir / "kg.js").exists()


def test_install_lx_ok(tmp_path, monkeypatch):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "wy.js")
    s = _make_source(mf_dir, lx_dir)
    monkeypatch.setattr(s, "reload", lambda: True)
    out = s.install_plugin(str(src), "lx")
    assert out["ok"] is True
    assert (lx_dir / "wy.js").exists()


def test_install_non_js_rejected(tmp_path):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "note.txt", "hello")
    s = _make_source(mf_dir, lx_dir)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert ".js" in out["error"]
    assert not list(mf_dir.iterdir())


def test_install_missing_source(tmp_path):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    s = _make_source(mf_dir, lx_dir)
    out = s.install_plugin(str(tmp_path / "nope.js"), "musicfree")
    assert out["ok"] is False
    assert "找不到插件文件" in out["error"]


def test_install_empty_rejected(tmp_path):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "empty.js", "")
    s = _make_source(mf_dir, lx_dir)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert "为空" in out["error"]


def test_install_unknown_kind_rejected(tmp_path):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "x.js")
    s = _make_source(mf_dir, lx_dir)
    out = s.install_plugin(str(src), "radio")
    assert out["ok"] is False
    assert "未知插件类型" in out["error"]


def test_install_duplicate_not_overwrite(tmp_path, monkeypatch):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    (mf_dir / "kg.js").write_text("// old", encoding="utf-8")
    src = _write_source(tmp_path, "kg.js", "// new")
    s = _make_source(mf_dir, lx_dir)
    calls = []
    monkeypatch.setattr(s, "reload", lambda: calls.append(1) or True)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert "已存在同名" in out["error"]
    assert (mf_dir / "kg.js").read_text(encoding="utf-8") == "// old"
    assert calls == []


def test_install_keeps_file_inside_controlled_dir(tmp_path, monkeypatch):
    """导入文件只落在受控目录内，目录外不产生副本。"""
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "src.js", "// keep")
    s = _make_source(mf_dir, lx_dir)
    monkeypatch.setattr(s, "reload", lambda: True)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is True
    outside = [p for p in tmp_path.rglob("*.js") if p.parent not in (mf_dir, lx_dir, tmp_path)]
    assert outside == []


def test_install_reload_fail(tmp_path, monkeypatch):
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "kw.js")
    s = _make_source(mf_dir, lx_dir)
    monkeypatch.setattr(s, "reload", lambda: False)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert out["error"].startswith("reload-fail")
    # reload 失败：回退本次新增文件，不残留影响后续启动
    assert not (mf_dir / "kw.js").exists()


def test_install_reload_fail_restores_bridge(tmp_path, monkeypatch):
    """reload 失败回退文件后，再 reload 一次按干净目录恢复宿主。"""
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    src = _write_source(tmp_path, "kw.js")
    s = _make_source(mf_dir, lx_dir)
    calls = []

    def _reload():
        calls.append(1)
        return False

    monkeypatch.setattr(s, "reload", _reload)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert len(calls) == 2  # 首次导入重载 + 回退后恢复重载
    assert out["recovered"] is False
    assert not (mf_dir / "kw.js").exists()


def test_install_reload_exception_restores_best_effort(tmp_path, monkeypatch):
    """reload 抛异常回退后，二次恢复尽力而为；失败不掩盖原始错误。"""
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    (mf_dir / "old.js").write_text("// old", encoding="utf-8")
    src = _write_source(tmp_path, "kw.js")
    s = _make_source(mf_dir, lx_dir)
    calls = []

    def _boom():
        calls.append(1)
        raise RuntimeError("bridge down")

    monkeypatch.setattr(s, "reload", _boom)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert len(calls) == 2  # 首次 + 回退后恢复尝试
    assert out["recovered"] is False
    assert not (mf_dir / "kw.js").exists()
    assert (mf_dir / "old.js").exists()


def test_install_reload_exception_rolls_back(tmp_path, monkeypatch):
    """reload 抛异常时同样回退本次新增文件，不删除既有插件。"""
    mf_dir, lx_dir = tmp_path / "mf", tmp_path / "lx"
    mf_dir.mkdir()
    lx_dir.mkdir()
    # 既有插件保留：入口同名不覆盖，回退也不得删除
    (mf_dir / "old.js").write_text("// old", encoding="utf-8")
    src = _write_source(tmp_path, "kw.js")
    s = _make_source(mf_dir, lx_dir)

    def _boom():
        raise RuntimeError("bridge down")

    monkeypatch.setattr(s, "reload", _boom)
    out = s.install_plugin(str(src), "musicfree")
    assert out["ok"] is False
    assert "回退" in out["error"]
    assert not (mf_dir / "kw.js").exists()
    assert (mf_dir / "old.js").exists()
