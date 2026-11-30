# -*- coding: utf-8 -*-
"""起播失败自动回退专项测试（任务 #135）。

覆盖四种重点场景：
1. 首选起播失败 → 同录音备选起播成功（不跨翻唱/伴奏/异版本）。
2. 首选与备选全部起播失败 → 明确反馈 ONLINE_ERROR，不无限重试。
3. 后台回退在途时用户切歌/停止 → 旧任务立即取消，不再 loadfile 备选。
4. 首选正常起播 → 不触发备选回退。

复用现有 controller/mpv 替身基建，不依赖真实 mpv 进程；后台 failover 线程
通过轮询等待收口，超时兜底。
"""
import time
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

from app.core.state_store import StateNamespace
from app.music.controller import MusicController
from app.music.online.events import ONLINE_ERROR


class FakeMpv:
    """可控 mpv 替身：loadfile 成功响应，音频 codec/进度可配。"""

    def __init__(self, codec=None, succeed_on_retry=False):
        self.calls = []
        self._codec = codec
        self._properties = {}
        self._loadfile_count = 0
        self._succeed_on_retry = succeed_on_retry
        self._pos = 0.0

    def on_property_change(self, name, cb):
        self.calls.append(("on_property_change", name))

    def start(self, taskkill=True, pipe_timeout=3.0, prop_timeout=0.5):
        return True

    def stop(self):
        self.calls.append(("stop",))
        return True

    def stop_process(self):
        pass

    def is_running(self):
        return True

    def loadfile(self, filepath, mode="replace"):
        self._loadfile_count += 1
        self.calls.append(("loadfile", filepath))
        return {"error": "success"}

    def play(self):
        self.calls.append(("play",))

    def pause(self):
        self.calls.append(("pause",))

    def get_property(self, name, timeout=2.0):
        if name == "idle-active":
            return False
        if name == "current-tracks/audio":
            if self._succeed_on_retry and self._loadfile_count >= 2:
                return {"codec": "mp3"}
            return {"codec": self._codec} if self._codec else None
        if name == "time-pos":
            self._pos += 0.15
            return self._pos
        return self._properties.get(name)

    def set_property(self, name, value):
        self._properties[name] = value


def _make_ctrl(tmp_path, fake, db_name="start_failover.db"):
    cfg = {
        "database": str(tmp_path / db_name),
        "scan_dirs": [],
        "extensions": [".flac"],
        "mpv_path": "mpv",
        "mpv_ipc_pipe": "\\\\.\\pipe\\test_start_failover",
        "default_volume": 70,
    }
    with patch("app.music.controller.LxMusicClient") as lx_cls:
        lx_cls.return_value.is_connected.return_value = False
        ctrl = MusicController(cfg, mpv_adapter=fake)
        ctrl.lx_connected = False
        ctrl.set_movie_pauser(lambda: True)
    ctrl.online_manager = MagicMock()
    ctrl.online_manager.get_play_url.return_value = {
        "url": "http://example.com/stream.mp3", "headers": None}
    return ctrl


def _track(title="晴天", artist="周杰伦", source="src", tid="t1"):
    t = MagicMock()
    t.title = title
    t.artist = artist
    t.source_name = source
    t.track_id = tid
    t.cover_url = None
    t.album = "测试专辑"
    t.duration_seconds = 200.0
    t.extra = {}
    return t


def _wait(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _loadfiles(fake):
    return [c[1] for c in fake.calls if c[0] == "loadfile"]


class TestFailoverScenarios:
    def test_primary_fails_alt_succeeds(self, tmp_path):
        """备选候选起播成功 → failover 收口，不发全失败反馈。"""
        fake = FakeMpv(codec="mp3")
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]
        bus = MagicMock()
        ctrl.event_bus = bus

        ctrl._spawn_online_failover(primary, (), time.perf_counter_ns())

        # 等待 failover 线程收口（起播探测窗口内）
        assert _wait(lambda: not ctrl._candidate_switching, timeout=5.0)
        # 备选确实被尝试并 loadfile
        assert len(_loadfiles(fake)) >= 1
        # 未发布全失败反馈
        errors = [c for c in bus.publish.call_args_list
                  if c[0][0].event_type == ONLINE_ERROR]
        assert errors == []

    def test_all_candidates_fail_publishes_error(self, tmp_path):
        """首选+备选均无 codec → 发 ONLINE_ERROR，切换态复位。"""
        fake = FakeMpv(codec=None)
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]
        bus = MagicMock()
        ctrl.event_bus = bus

        ctrl._spawn_online_failover(primary, (), time.perf_counter_ns())

        assert _wait(lambda: not ctrl._candidate_switching, timeout=5.0)
        errors = [c for c in bus.publish.call_args_list
                  if c[0][0].event_type == ONLINE_ERROR]
        assert len(errors) == 1
        assert ctrl._candidate_switching is False

    def test_cancel_during_failover_stops_attempts(self, tmp_path):
        """回退在途时切歌（取消令牌递增）→ 不再 loadfile 备选。"""
        fake = FakeMpv(codec=None)
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]

        ctrl._spawn_online_failover(primary, (), time.perf_counter_ns())
        # 立即取消（模拟用户切歌/停止）
        ctrl._cancel_candidate_switch()

        time.sleep(0.15)
        # 备选不应被尝试：仅有首选那一次 loadfile（线程已被令牌取消）
        assert len(_loadfiles(fake)) <= 1
        assert ctrl._candidate_switching is False

    def test_primary_started_no_alt_tried(self, tmp_path):
        """首选已实际起播（有 codec）→ 不触发备选回退。"""
        fake = FakeMpv(codec="mp3")
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]

        # 直接走观察入口：首选探测成功即静默退出，不启动 failover
        ctrl._observe_online_start(primary, (), time.perf_counter_ns())
        time.sleep(0.15)

        # 未启动后台回退，切换态保持复位；观察入口本身不 loadfile
        assert ctrl._candidate_switching is False
        assert [c for c in fake.calls if c[0] == "loadfile"] == []

    def test_cross_version_not_treated_as_alternative(self, tmp_path):
        """跨版本（伴奏/翻唱）不作为自动回退备选：同录音守卫过滤。"""
        fake = FakeMpv(codec=None)
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(title="晴天", artist="周杰伦", tid="p1")
        cover = _track(title="晴天 (伴奏)", artist="周杰伦", source="cover", tid="c1")
        ctrl._active_candidates = [primary, cover]

        alts = ctrl._online_alternatives(primary, ())
        # 伴奏/伴奏版本被 same_recording 守卫排除
        assert cover not in alts

    def test_observe_invalidated_by_new_intent(self, tmp_path):
        """观察在途时用户切歌（取消令牌递增/守卫清除）→ 旧观察失效，不触发回退。"""
        fake = FakeMpv(codec=None)
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]

        ctrl._observe_online_start(primary, (), time.perf_counter_ns())
        time.sleep(0.1)
        # 模拟用户切歌：取消在途换源并作废观察
        ctrl._cancel_candidate_switch()
        time.sleep(0.3)

        # 未触发后台回退（无任何 loadfile），观察守卫已复位
        assert [c for c in fake.calls if c[0] == "loadfile"] == []
        assert ctrl._observe_active is False
        assert ctrl._observe_guard is None

    def test_observe_window_matches_current_intent(self, tmp_path):
        """观察期守卫仅在快照与当前意图一致时拦截自动切歌；代次变更后放行。"""
        fake = FakeMpv(codec="mp3")
        ctrl = _make_ctrl(tmp_path, fake)
        primary = _track(tid="p1")
        alt = _track(source="alt", tid="a1")
        ctrl._active_candidates = [primary, alt]

        ctrl._observe_online_start(primary, (), time.perf_counter_ns())
        try:
            assert ctrl._in_observe_window() is True
            # 新播放意图递增代次 → 守卫不再匹配
            ctrl._cancel_candidate_switch()
            assert ctrl._in_observe_window() is False
        finally:
            ctrl._cancel_candidate_switch()

    def test_probe_success_needs_codec_and_finite_pos(self, tmp_path):
        """probe：无 codec 判未起播；codec 出现且进度有限/前进判起播。"""
        fake = FakeMpv(codec=None)
        ctrl = _make_ctrl(tmp_path, fake)
        # 无 codec → 探测失败
        assert ctrl._probe_started(lambda: True, timeout=0.3) is False

        fake._codec = "mp3"
        fake._pos = 0.0
        orig_get = FakeMpv.get_property

        def pos_growing(name, timeout=2.0):
            if name == "time-pos":
                fake._pos += 0.2
                return fake._pos
            return orig_get(fake, name, timeout)

        fake.get_property = pos_growing
        assert ctrl._probe_started(lambda: True, timeout=1.0) is True
