"""Mining: card builder, dedup query, sentence bolding, media args, toast (no real Anki add)."""

import subprocess
import threading

import pytest
from saitenka_card import (
    AnimatedClip,
    MineConfig,
)
from saitenka_tokenize.japanese import tokenize
from session_builder import build_session

from saitenka.app.features.mining import miner
from saitenka.app.features.preview import miner_ui
from saitenka.app.features.preview.preview_controller import PreviewController
from saitenka.app.lookup import card_for
from saitenka.app.media import AudioOutputMissingError, Timespan, clip_audio
from saitenka.app.session.factory import SessionServices
from saitenka.app.toast import render_toast


def _discard_preview(*_args, **_kwargs) -> None:
    pass


def _await_mining(reader) -> None:
    from util import await_ready

    await_ready(
        lambda: not reader.graph.mining.operation_pending,
        "mining operation did not finish",
        pump=reader.pump,
    )


def test_card_data_from_token():
    tok = next(t for t in tokenize("本を読む") if t.surface == "読む")
    card = card_for(tok)
    assert card.expression == "読む"
    assert card.reading == "よむ"
    assert card.idseq.isdigit()  # JMdict ent_seq
    assert "to read" in card.glossary_html
    assert card.glossary_html.startswith("<ol>")


def test_dedupe_allows_add_when_card_format_has_no_expression_field():
    from saitenka.app.anki import dedupe

    # no {expression} anywhere → no reliable dedup key → allow the add (never KeyError on fields["expression"])
    cfg = MineConfig(card_format={"Sentence": "{sentence}"})
    assert cfg.expression_field() == ""
    called = []

    class _A:
        def find_notes(self, q):
            called.append(q)
            return [1]

    assert dedupe(_A(), cfg, "読む") == [] and called == []  # short-circuits, no query


def test_mine_token_card_format_dedupes_on_the_expression_field(monkeypatch, make_session):
    # end-to-end: an already-mined word is detected under card_format (the both-KeyError/false-negative fix)
    from util import FakeIPC

    ipc = FakeIPC()
    queries = []

    class QueryAnki(_FakeAnki):
        def find_notes(self, query):
            queries.append(query)
            return super().find_notes(query)

    anki = QueryAnki(existing=[7])
    r = make_session(
        ipc,
        services=SessionServices(
            anki=anki,
            mining=MineConfig(card_format={"Word": "{expression}", "Note": "{glossary}"}),
        ),
    )
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(PreviewController, "present_existing", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert anki.added == [] and "読む" in r.graph.mining.index_snapshot()
    assert queries and '"Word:読む"' in queries[0]


def test_mine_config_from_unknown_preset_warns_and_uses_lapis(caplog):
    with caplog.at_level("WARNING"):
        cfg = MineConfig.from_preset("Nonesuch")
    assert cfg.fields == MineConfig().fields and "unknown mining preset" in caplog.text


def test_mine_config_from_wires_word_audio_pack_when_enabled(tmp_path):
    """#93: `mine_config_from` (the run/attach-shared seam) resolves [mine].word_audio_* into the
    runtime MineConfig it hands the miner."""
    from saitenka.app.mining_config import mine_config_from

    cfg = mine_config_from(
        {
            "word_audio_enabled": True,
            "word_audio_pack_dir": str(tmp_path),
            "word_audio_field": "Pronunciation",
        }
    )
    assert cfg.word_audio_pack == tmp_path
    assert cfg.word_audio_field == "Pronunciation"


@pytest.mark.parametrize("config", [{"deck": "X"}, {"word_audio_pack_dir": "."}])
def test_mine_config_from_leaves_word_audio_off_by_default(config):
    from saitenka.app.mining_config import mine_config_from

    cfg = mine_config_from(config)
    assert cfg.word_audio_pack is None
    assert (
        cfg.word_audio_field == "WordAudio"
    )  # default field name still set (inert without a pack)


def test_timespan_padding():
    ts = Timespan(10.0, 12.0).padded(0.5)
    assert ts.start == 9.5 and ts.end == 12.5
    assert Timespan(0.1, 0.2).padded(0.5).start == 0.0  # clamps at 0


def test_clip_audio_builds_ffmpeg(monkeypatch, tmp_path):
    calls = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        tmp_path.joinpath("out.m4a").write_bytes(b"audio")

    monkeypatch.setattr("saitenka.app.media.subprocess.run", fake_run)
    # pin the binary so the assertion doesn't depend on the host's ffmpeg path (find_tool resolves it)
    monkeypatch.setattr("saitenka.mpvio.discover.find_tool", lambda name: name)
    clip_audio("/v.mkv", Timespan(10, 12), tmp_path / "out.m4a", pad=0.5, track=0)
    cmd = calls["cmd"]
    assert cmd[0] == "ffmpeg" and "aac" in cmd
    assert "0:a:0" in cmd
    assert "9.500" in cmd and "12.500" in cmd  # padded span
    assert "loudnorm" not in cmd[cmd.index("-af") + 1]  # normalization is opt-in
    assert cmd[cmd.index("-probesize") + 1] == "32768"
    assert cmd[cmd.index("-analyzeduration") + 1] == "0"
    assert cmd.index("-probesize") < cmd.index("-i")
    assert calls["kwargs"]["timeout"] == 120


def test_clip_audio_normalize_prepends_loudnorm(monkeypatch, tmp_path):
    calls = {}

    def fake_run(cmd, **_kwargs):
        calls["cmd"] = cmd
        tmp_path.joinpath("out.m4a").write_bytes(b"audio")

    monkeypatch.setattr("saitenka.app.media.subprocess.run", fake_run)
    monkeypatch.setattr("saitenka.mpvio.discover.find_tool", lambda name: name)
    clip_audio("/v.mkv", Timespan(10, 12), tmp_path / "out.m4a", normalize=True)
    af = calls["cmd"][calls["cmd"].index("-af") + 1]
    # loudnorm runs BEFORE the fades so it measures the raw span, not the faded-out tails
    assert af.startswith("loudnorm=I=-23:") and af.index("loudnorm") < af.index("afade")


@pytest.mark.parametrize("video", ["/v.mp4", "https://example.test/v.mkv"])
def test_clip_audio_keeps_normal_probing_for_nonlocal_matroska(monkeypatch, tmp_path, video):
    calls = {}

    def fake_run(cmd, **_kwargs):
        calls["cmd"] = cmd
        tmp_path.joinpath("out.m4a").write_bytes(b"audio")

    monkeypatch.setattr("saitenka.app.media.subprocess.run", fake_run)
    monkeypatch.setattr("saitenka.mpvio.discover.find_tool", lambda name: name)
    clip_audio(video, Timespan(10, 12), tmp_path / "out.m4a")
    assert "-probesize" not in calls["cmd"] and "-analyzeduration" not in calls["cmd"]


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (subprocess.TimeoutExpired("ffmpeg", 120), "audio extraction timed out — image only"),
        (subprocess.CalledProcessError(1, "ffmpeg"), "audio ffmpeg failed — image only"),
        (AudioOutputMissingError("missing"), "ffmpeg produced no audio — image only"),
    ],
)
def test_capture_media_reports_audio_subprocess_failure(
    monkeypatch, failure, message, diagnostic_trace
):
    r = _capture_reader(animated_enabled=False)
    monkeypatch.setattr(miner, "screenshot", lambda *_args: None)

    def run(*_args, **_kwargs):
        if not isinstance(failure, AudioOutputMissingError):
            raise failure

    toasts = []
    monkeypatch.setattr(
        r.graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: toasts.append((text, kind)),
    )
    with monkeypatch.context() as capture_process:
        capture_process.setattr("saitenka.app.media.subprocess.run", run)
        capture_process.setattr("saitenka.mpvio.discover.find_tool", lambda name: name)
        picture, audio = miner.capture_media(_ports(r), "saitenka_1", "/v.mkv")

    assert picture.endswith(".jpg") and audio == ""
    assert toasts == [(message, "warn")]
    events, analysis = diagnostic_trace()
    result = next(event["args"] for event in events if event["name"] == "mining_media_result")
    assert result["outcome"] == "partial"
    assert result["picture_error"] == ""
    assert result["audio_error"] == type(failure).__name__
    record = next(row for row in analysis["startup"] if row["name"] == "mining_media_result")
    assert record["args"]["outcome"] == "partial"
    assert record["args"]["audio_error"] == type(failure).__name__


def test_toast_renders_each_kind():
    for kind in ("ok", "warn", "err"):
        img = render_toast(f"mined 読む ({kind})", kind)
        assert img.width > 60 and img.getextrema()[3][1] > 0


# --- Stage 3: HTML escaping in Anki fields --------------------------------------------------------


def test_dedupe_escapes_special_chars_in_query():
    """dedupe must escape * and spaces in the expression to avoid Anki query injection.
    The escaped query must contain \\* (backslash-star), not a bare unescaped *."""
    from saitenka_card import MineConfig

    from saitenka.app.anki import dedupe

    queries = []

    class _FakeAnki:
        def find_notes(self, query):
            queries.append(query)
            return []

    dedupe(_FakeAnki(), MineConfig(), "食べ*物 and more")
    assert queries, "find_notes not called"
    q = queries[0]
    # The * in the expression must be escaped as \* — i.e. \* appears in the query string.
    assert "\\*" in q, f"* not escaped in dedupe query: {q}"
    # Spaces must also be escaped.
    assert "\\ " in q, f"spaces not escaped in dedupe query: {q}"


# --- Miner flow through fakes (Stage 8b tooling: cover the mine/dedupe/bulk paths) -----------------


def _ports(reader):
    """One transaction assembled by the production mining owner."""
    ports = reader.graph.mining._operation()
    assert ports is not None, "reader has no deck to mine into"
    return ports


class _FakeAnki:
    def __init__(self, existing=()):
        self.existing = list(existing)
        self.added = []
        self.stored = []

    def find_notes(self, _query):
        return self.existing

    def notes_info(self, _ids):
        return []

    def can_add(self, _note):
        return True

    def add_note(self, note):
        self.added.append(note)
        return 1

    def store_media(self, name, _path):
        self.stored.append(name)
        return name


class _HeldAddAnki(_FakeAnki):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def add_note(self, note):
        self.entered.set()
        assert self.release.wait(5), "test did not release delayed Anki add"
        return super().add_note(note)


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize("replace_source", [False, True])
def test_screenshot_reply_does_not_block_input_or_commit_an_obsolete_source(
    monkeypatch, make_session, replace_source
):
    from concurrent.futures import Future
    from pathlib import Path

    from util import FakeIPC, await_ready

    from saitenka.mpvio.ipc import IPCRequest

    class HeldScreenshot(FakeIPC):
        def __init__(self):
            super().__init__()
            self.shot = Future()
            self.entered = threading.Event()
            self.destination = None

        def command(self, *args):
            if args[0] == "screenshot-to-file":
                self.destination = Path(args[1])
                self.entered.set()
                return self.shot.result(timeout=5)
            return super().command(*args)

        def command_async(self, *args, **kwargs):
            if args[0] != "screenshot-to-file":
                return super().command_async(*args, **kwargs)
            self.commands.append(args)
            self.destination = Path(args[1])
            self.entered.set()
            return IPCRequest(123, 0, self.shot)

    ipc, anki = HeldScreenshot(), _FakeAnki()
    ipc.props.update({"path": "/video.mkv", "time-pos": 1, "sub-start": 1, "sub-end": 2})
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki,
            mining=MineConfig(card_format={"Word": "{expression}", "Picture": "{screenshot}"}),
        ),
    )
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.playback.install_seed(dict(ipc.props))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    try:
        reader.graph.mining.mine_token(token)
        await_ready(ipc.entered.is_set, "screenshot not requested", pump=reader.pump)
        ipc.set_prop("pause", value=True)
        reader.pump()
        assert reader.graph.playback.value("pause") is True
        assert not ipc.shot.done() and not anki.added
        if replace_source:
            ipc.set_prop("path", "/other.mkv")
            reader.pump()
            reader.close()
            assert ipc.destination.parent.exists()
        ipc.destination.write_bytes(b"frame")
        ipc.shot.set_result({"error": "success"})
        if replace_source:
            await_ready(lambda: not ipc.destination.parent.exists(), "settled scratch was retained")
            assert anki.added == []
        else:
            _await_mining(reader)
            assert len(anki.added) == 1
            assert anki.added[0]["fields"]["Word"] == "読む"
    finally:
        if not ipc.shot.done():
            ipc.shot.set_result({"error": "command failed"})


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_a_timed_out_screenshot_keeps_its_destination_until_the_real_reply(tmp_path):
    from concurrent.futures import Future, ThreadPoolExecutor

    from util import FakeIPC, await_ready

    from saitenka.app.features.mining.scratch import ScratchArtifacts
    from saitenka.app.media import screenshot
    from saitenka.mpvio.ipc import IPCRequest

    class ExpiredWait(Future):
        def result(self, timeout=None):
            if not self.done():
                raise TimeoutError
            return super().result(timeout)

    class HeldIPC(FakeIPC):
        def __init__(self):
            super().__init__()
            self.reply = ExpiredWait()

        def command_async(self, *args, **_kwargs):
            self.commands.append(args)
            return IPCRequest(1, 0, self.reply)

    directory = tmp_path / "mine"
    directory.mkdir()
    destination = directory / "frame.jpg"
    artifacts, ipc = ScratchArtifacts(directory), HeldIPC()
    with ThreadPoolExecutor(max_workers=1) as executor:
        work = executor.submit(screenshot, ipc, destination, retain=artifacts.retain)
        with pytest.raises(TimeoutError):
            work.result(timeout=1)
    artifacts.retire()
    assert directory.exists()

    destination.write_bytes(b"late frame")
    ipc.reply.set_result({"error": "success"})

    await_ready(lambda: not directory.exists(), "acknowledged scratch did not retire")
    assert not directory.exists()


def _capture_reader(*, animated_enabled: bool):
    from util import FakeIPC

    ipc = FakeIPC()
    ipc.props.update(
        {
            "path": "/v.mkv",
            "sub-start": 10.0,
            "sub-end": 12.0,
            "aid": 1,
            "track-list": [{"id": 1, "type": "audio", "ff-index": 1}],
        }
    )
    return build_session(
        ipc,
        services=SessionServices(
            anki=_FakeAnki(),
            mining=MineConfig(animated=AnimatedClip(enabled=animated_enabled)),
        ),
    )


def _stub_capture(monkeypatch, *, animated_result):
    """Stub the media boundary so capture_media runs without real mpv/ffmpeg. ``animated_result`` is
    what animated_screenshot returns (a Path = encode ok, None = no encoder)."""
    import saitenka.app.features.mining.miner as _M

    monkeypatch.setattr(_M, "screenshot", lambda *_a: None)
    monkeypatch.setattr(_M, "clip_audio", lambda *_a, **_k: None)
    calls: list = []
    monkeypatch.setattr(
        _M, "animated_screenshot", lambda *a, **_k: (calls.append(a), animated_result)[1]
    )
    return calls


def test_capture_media_uses_webp_when_encoder_available(monkeypatch, tmp_path):
    r = _capture_reader(animated_enabled=True)
    _stub_capture(monkeypatch, animated_result=tmp_path / "x.webp")
    pic, _audio = miner.capture_media(_ports(r), "saitenka_1", "/v.mkv")
    assert pic.endswith(".webp")  # the animated clip becomes the card image
    captured = r.graph.preview.panel.last_jpg
    assert captured is not None and str(captured).endswith(
        ".jpg"
    )  # still kept for preview/fallback


def test_capture_media_falls_back_to_still_when_encoder_absent(monkeypatch):
    r = _capture_reader(animated_enabled=True)
    _stub_capture(monkeypatch, animated_result=None)  # no animated encoder present
    pic, _audio = miner.capture_media(_ports(r), "saitenka_1", "/v.mkv")
    assert pic.endswith(".jpg")  # falls back to the mpv still


def test_capture_media_animated_override_forces_clip_over_config_default(monkeypatch, tmp_path):
    # config default is OFF, but the per-mine override (the video-mine shortcut) forces the clip
    r = _capture_reader(animated_enabled=False)
    calls = _stub_capture(monkeypatch, animated_result=tmp_path / "x.webp")
    pic, _audio = miner.capture_media(_ports(r), "saitenka_1", "/v.mkv", animated=True)
    assert calls and pic.endswith(".webp")  # the encode ran despite the config default being off


def test_capture_media_still_only_when_animated_disabled(monkeypatch, tmp_path):
    r = _capture_reader(animated_enabled=False)
    calls = _stub_capture(monkeypatch, animated_result=tmp_path / "x.webp")
    pic, _audio = miner.capture_media(_ports(r), "saitenka_1", "/v.mkv")
    assert calls == [] and pic.endswith(".jpg")  # animated off + no override → never encodes


def test_capture_media_uses_the_admitted_missing_timespan(monkeypatch):
    import saitenka.app.features.mining.miner as _M

    r = _capture_reader(animated_enabled=False)
    operation = _ports(r)
    operation = miner.MiningTransaction(
        operation.anki,
        operation.mine_cfg,
        operation.scratch,
        miner.MiningEncounter(
            operation.encounter.cue,
            operation.encounter.dict_set,
            operation.encounter.ipc,
            operation.encounter.media_path,
            operation.encounter.playhead,
            None,
            operation.encounter.sentence_html,
            operation.encounter.hovered_terms,
        ),
        operation.apply,
    )
    monkeypatch.setattr(_M, "screenshot", lambda *_a: None)
    monkeypatch.setattr(_M, "clip_audio", lambda *_a, **_k: None)
    pic, audio = miner.capture_media(operation, "saitenka_1", "/v.mkv")
    assert pic.endswith(".jpg") and audio == ""


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (MineConfig(), miner.MediaNeeds(picture=True, audio=True)),
        (
            MineConfig(card_format={"Word": "{expression}"}),
            miner.MediaNeeds(picture=False, audio=False),
        ),
        (
            MineConfig(card_format={"Front": "{screenshot}", "Back": "{sentence-audio}"}),
            miner.MediaNeeds(picture=True, audio=True),
        ),
    ],
)
def test_media_capture_follows_the_effective_card_markers(config, expected):
    assert miner.media_needs(config) == expected


def test_prepare_capture_skips_mpv_without_a_media_marker(make_session):
    from util import FakeIPC

    ipc = FakeIPC()
    r = make_session(
        ipc,
        services=SessionServices(
            anki=_FakeAnki(), mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )

    prepared = miner.prepare_capture(_ports(r), "saitenka_1")

    assert prepared.needs == miner.MediaNeeds(picture=False, audio=False)
    assert not any(command[0] == "screenshot-to-file" for command in ipc.commands)


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_delayed_anki_keeps_the_admitted_scene_snapshot(monkeypatch, make_session):
    from util import FakeIPC, await_ready

    from saitenka.app.features.mining.mining_controller import (
        MiningIdentity,
        MiningSpec,
        MiningTarget,
    )

    ipc = FakeIPC()
    ipc.props.update(
        {
            "path": "/x/Show - 01.mkv",
            "time-pos": 21.0,
            "sub-start": 20.0,
            "sub-end": 22.0,
        }
    )
    anki = _HeldAddAnki()
    config = MineConfig()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=config))
    mining = r.graph.mining
    identity = mining.desired_spec.identity
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda *_args, **_kwargs: ("", ""))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    try:
        r.graph.mining.mine_token(tok)

        await_ready(anki.entered.is_set, "Anki add did not start", pump=r.pump)
        assert r.graph.mining.operation_pending
        r.graph.mining.mine_token(tok)
        settings = {"deck": config.deck, "model": config.model}
        mining.select_mining_spec(
            MiningSpec(MiningIdentity("other", identity.generation + 1), settings)
        )
        returned = MiningIdentity(identity.profile, identity.generation + 2)
        mining.select_mining_spec(MiningSpec(returned, settings))
        replacement = _FakeAnki()
        assert mining.publish_mining_target(MiningTarget(returned, replacement, config))
        mining.record_mined_expression("current")
        ipc.set_prop("time-pos", 99.0)
        ipc.set_prop("sub-start", 98.0)
        ipc.set_prop("sub-end", 100.0)
        anki.release.set()
        _await_mining(r)

        assert len(anki.added) == 1
        assert anki.added[0]["deckName"] == config.deck
        assert replacement.added == []
        assert mining.index_snapshot().values == {"current"}
        assert anki.added[0]["fields"]["MiscInfo"].endswith("· 00:21")
        link = r.graph.mining.store.by_note_id(1)
        assert link is not None
        assert (link.video_path, link.cue_start, link.cue_end) == (
            "/x/Show - 01.mkv",
            20.0,
            22.0,
        )
        assert not any(command[0] in {"seek", "sub-seek"} for command in ipc.commands)
        assert not any(command[:2] == ("set_property", "pause") for command in ipc.commands)
    finally:
        anki.release.set()


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_an_anki_add_finishing_after_source_retirement_keeps_its_original_link(
    monkeypatch, make_session
):
    from util import FakeIPC, await_ready

    ipc, anki = FakeIPC(), _HeldAddAnki()
    ipc.props.update({"path": "/old.mkv", "sub-start": 1, "sub-end": 2, "time-pos": 1})
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.playback.install_seed(dict(ipc.props))
    shown = []
    monkeypatch.setattr(
        PreviewController, "present_mined", lambda *_args, **_kwargs: shown.append(True)
    )
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    try:
        reader.graph.mining.mine_token(token)
        await_ready(anki.entered.is_set, "Anki add not started", pump=reader.pump)
        ipc.set_prop("path", "/new.mkv")
        reader.pump()
        anki.release.set()
        await_ready(
            lambda: reader.graph.mining.store.by_note_id(1) is not None,
            "late commit lost its local record",
            pump=reader.pump,
        )
        link = reader.graph.mining.store.by_note_id(1)
        assert (link.video_path, link.cue_start, link.cue_end) == ("/old.mkv", 1, 2)
        assert len(anki.added) == 1
        assert shown == []
    finally:
        anki.release.set()


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_note_stays_mined_when_local_scene_link_cannot_be_saved(
    monkeypatch, make_session, tmp_path
):
    from util import FakeIPC

    from saitenka.app.features.mining import mined_store

    ipc, anki = FakeIPC(), _FakeAnki()
    ipc.props.update({"path": "/episode.mkv", "sub-start": 1, "sub-end": 2, "time-pos": 1})
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.playback.install_seed(dict(ipc.props))
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    toasts = []
    monkeypatch.setattr(mined_store, "db_path", lambda: tmp_path)
    monkeypatch.setattr(
        reader.graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: toasts.append((text, kind)),
    )

    reader.graph.mining.mine_token(token)
    _await_mining(reader)

    assert [note["fields"]["Word"] for note in anki.added] == ["読む"]
    assert ("Note added to Anki. Could not save its scene link.", "warn") in toasts


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_anki_add_acknowledged_after_close_keeps_its_original_link(monkeypatch, make_session):
    from util import FakeIPC, await_ready

    from saitenka.app.features.mining import mined_store, mining_operation

    finished = threading.Event()
    run = mining_operation.run_operation

    def observe_worker(request, cancelled):
        try:
            return run(request, cancelled)
        finally:
            if request.stage is mining_operation.OperationStage.COMMIT:
                finished.set()

    monkeypatch.setattr(mining_operation, "run_operation", observe_worker)
    ipc, anki = FakeIPC(), _HeldAddAnki()
    ipc.props.update({"path": "/old.mkv", "sub-start": 1, "sub-end": 2, "time-pos": 1})
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.playback.install_seed(dict(ipc.props))
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    try:
        reader.graph.mining.mine_token(token)
        await_ready(anki.entered.is_set, "Anki add not started", pump=reader.pump)
        reader.close()
    finally:
        anki.release.set()
    assert finished.wait(2)
    with mined_store.MinedCardStore() as store:
        link = store.by_note_id(1)
        assert link is not None
        assert (link.video_path, link.cue_start, link.cue_end) == ("/old.mkv", 1, 2)


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_bulk_mine_keeps_prior_link_after_unexpected_add_failure(make_session):
    from util import FakeIPC

    from saitenka.app.features.mining import mined_store

    class FailedSecondAdd(_FakeAnki):
        def add_note(self, note):
            if self.added:
                raise RuntimeError("unexpected failure during second add")
            return super().add_note(note)

    ipc, anki = FakeIPC(), FailedSecondAdd()
    ipc.props.update({"path": "/old.mkv", "sub-start": 1, "sub-end": 2, "time-pos": 1})
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.playback.install_seed(dict(ipc.props))

    reader.graph.mining.bulk_mine()
    _await_mining(reader)

    assert anki.added[0]["fields"]["Word"] in reader.graph.mining.index_snapshot()
    with mined_store.MinedCardStore() as store:
        link = store.by_note_id(1)
        assert link is not None
        assert (link.video_path, link.cue_start, link.cue_end) == ("/old.mkv", 1, 2)


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_close_cancels_before_the_anki_commit_point(monkeypatch, make_session):
    from util import FakeIPC, await_ready

    from saitenka.app.features.mining import mining_operation

    class BlockingAnki(_FakeAnki):
        def __init__(self) -> None:
            super().__init__()
            self.check_started = threading.Event()
            self.release_check = threading.Event()
            self.check_finished = threading.Event()

        def can_add(self, _note):
            self.check_started.set()
            assert self.release_check.wait(5), "test did not release Anki health check"
            self.check_finished.set()
            return True

    commit_finished = threading.Event()
    real_run = mining_operation.run_operation

    def complete_commit(request, cancelled):
        result = real_run(request, cancelled)
        if request.stage is mining_operation.OperationStage.COMMIT:
            commit_finished.set()
        return result

    monkeypatch.setattr(mining_operation, "run_operation", complete_commit)

    ipc = FakeIPC()
    anki = BlockingAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda *_args, **_kwargs: ("", ""))
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    try:
        r.graph.mining.mine_token(tok)
        await_ready(anki.check_started.is_set, "Anki health check did not start", pump=r.pump)

        r.close()
        anki.release_check.set()
        await_ready(anki.check_finished.is_set, "Anki health check did not finish")
        await_ready(commit_finished.is_set, "commit worker did not finish")

        assert anki.added == []
    finally:
        anki.release_check.set()


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_close_keeps_bulk_actions_recorded_before_cancellation(monkeypatch, make_session):
    from util import FakeIPC, await_ready

    from saitenka.app.features.mining import mining_operation

    class BlockingSecondCheckAnki(_FakeAnki):
        def __init__(self) -> None:
            super().__init__()
            self.checks = 0
            self.second_check_started = threading.Event()
            self.release_second_check = threading.Event()
            self.second_check_finished = threading.Event()

        def can_add(self, _note):
            self.checks += 1
            if self.checks == 2:
                self.second_check_started.set()
                assert self.release_second_check.wait(5), "test did not release Anki health check"
                self.second_check_finished.set()
            return True

    class RecordingHistory:
        def __init__(self) -> None:
            self.counts = []

        def record_mined(self, count):
            self.counts.append(count)

    ipc = FakeIPC()
    commit_consumed = threading.Event()
    real_submit = ipc.submit_runtime_job

    def submit(**job):
        if (
            job["lane"] == mining_operation.LANE
            and job["request"].stage is mining_operation.OperationStage.COMMIT
        ):
            callback = job["on_finished"]

            def finished(completion):
                callback(completion)
                commit_consumed.set()

            job["on_finished"] = finished
        return real_submit(**job)

    monkeypatch.setattr(ipc, "submit_runtime_job", submit)
    ipc.props["path"] = "/x/Show - 01.mkv"
    anki = BlockingSecondCheckAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda *_args, **_kwargs: ("", ""))
    monkeypatch.setattr(r.graph.tooltip, "mark_mined", lambda *_args: None)
    history = RecordingHistory()
    r.graph.history.replace_recorder(history)
    try:
        r.graph.mining.bulk_mine()
        await_ready(
            anki.second_check_started.is_set,
            "second Anki health check did not start",
            pump=r.pump,
        )

        r.graph.mining.invalidate()
        anki.release_second_check.set()
        await_ready(
            anki.second_check_finished.is_set,
            "second Anki health check did not finish",
            pump=r.pump,
        )
        await_ready(commit_consumed.is_set, "bulk commit terminal was not consumed", pump=r.pump)
        r.graph.history.replace_recorder(None)

        assert history.counts == [1]
        assert r.graph.mining.store.by_note_id(1) is not None
        assert len(anki.added) == 1
    finally:
        anki.release_second_check.set()
        r.graph.history.replace_recorder(None)


def test_mine_token_with_explicit_card_mines_chosen_entry(monkeypatch, make_session):
    """A per-entry ⊕ passes an explicit CardData, so the mined note is that chosen entry (しりぞく),
    not whatever the default dict-first pick would derive for the token."""
    from saitenka_card import CardData
    from util import FakeIPC

    ipc = FakeIPC()
    anki = _FakeAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("p.jpg", "a.mp3"))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    chosen = CardData("退く", "しりぞく", "<ol><li>to retreat</li></ol>", glosses=("to retreat",))
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok, card=chosen)
    _await_mining(r)
    assert anki.added[0]["fields"]["Expression"] == "退く"
    assert anki.added[0]["fields"]["ExpressionReading"] == "しりぞく"


def test_preview_replay_key_is_tooltip_scoped():
    """`p` (replay preview) is bound only while a tooltip is up, so global `p` keeps mpv's pause
    (the Windows collision). It must NOT be a global startup binding."""
    from saitenka.app.bindings import PREVIEW_MSG, active_bindings
    from saitenka.app.config import ReaderOptions

    keys = ReaderOptions().keys
    global_msgs = {b.spec.message for b in active_bindings(keys, "global")}
    tooltip_msgs = {b.spec.message for b in active_bindings(keys, "tooltip")}
    assert PREVIEW_MSG not in global_msgs
    assert PREVIEW_MSG in tooltip_msgs


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_add_anyway_after_exists_creates_an_explicit_duplicate(monkeypatch, make_session):
    """An existing card can be explicitly mined again after a capture-free refusal."""
    from util import FakeIPC

    ipc = FakeIPC()
    anki = _FakeAnki(existing=[42])
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    previewed = []
    monkeypatch.setattr(
        PreviewController,
        "present_existing",
        lambda _owner, _ports, _source, _toast, nid, _card, status, **_options: previewed.append(
            (nid, status)
        ),
    )
    dup_status = []
    monkeypatch.setattr(
        PreviewController,
        "present_mined",
        lambda _owner, _ports, _source, _toast, _c, _t, _v, status="mined", **_options: (
            dup_status.append(status)
        ),
    )
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")

    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert anki.added == []
    assert previewed == [(42, "exists")]
    assert "読む" in r.graph.mining.index_snapshot()
    assert not any(command[0] == "screenshot-to-file" for command in ipc.commands)

    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("p.jpg", "a.mp3"))
    r.graph.preview_commands.ports().add_duplicate()
    _await_mining(r)
    assert len(anki.added) == 1
    assert anki.added[0]["fields"]["Expression"] == "読む"
    assert anki.added[0]["options"]["allowDuplicate"] is True
    assert dup_status == ["duplicate"]


def test_select_bulk_targets_dedupes_skips_known_and_caps():
    """Characterization test for the target-selection logic bulk_mine delegates to: content words
    only, "known"-tagged words skipped, duplicate lemmas collapsed to the first occurrence, capped
    at max_bulk."""
    from types import SimpleNamespace

    from saitenka_tokenize.japanese import Token
    from saitenka_tokenize.registry import UnidicTokenizer
    from saitenka_wordstate import TokenVerdict

    from saitenka.app.features.mining.miner import _select_bulk_targets
    from saitenka.app.scoring import TokenStyle

    def tok(surface, lemma, pos="名詞"):
        return Token(surface=surface, lemma=lemma, reading="", pos=pos, start=0, end=len(surface))

    tokens = [
        tok("猫", "猫"),  # 0: content, novel -> kept
        tok("は", "は", pos="助詞"),  # 1: particle -> not content, skipped
        tok("犬", "犬"),  # 2: content, "known"-tagged -> skipped
        tok("猫", "猫"),  # 3: content, dup lemma of #0 -> skipped
        tok("鳥", "鳥"),  # 4: content, novel -> kept
    ]
    styles = [
        TokenStyle(color=(0, 0, 0, 255)),
        TokenStyle(color=(0, 0, 0, 255)),
        TokenStyle(color=(0, 0, 0, 255), verdict=TokenVerdict(is_content=True, is_known=True)),
        TokenStyle(color=(0, 0, 0, 255)),
        TokenStyle(color=(0, 0, 0, 255)),
    ]
    r = SimpleNamespace(tokens=tokens, styles=styles, max_bulk=1, tokenizer=UnidicTokenizer())
    assert _select_bulk_targets(r) == [0]  # capped at 1 before reaching 鳥

    r.max_bulk = 10
    assert _select_bulk_targets(r) == [0, 4]  # は/犬/dup-猫 all filtered out


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_bulk_mine_counts_and_toasts(monkeypatch, make_session):
    from dataclasses import replace

    from util import FakeIPC

    from saitenka.app.features.mining import mine_intents

    ipc = FakeIPC()
    anki = _FakeAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    observation = r.graph.tooltip.observation
    monkeypatch.setattr(
        r.graph.tooltip,
        "observation",
        lambda: replace(observation(), dictionary_revision="stale-popup"),
    )
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("", ""))
    toasts = []
    monkeypatch.setattr(
        r.graph.notifications, "show", lambda text, _kind="ok", _seconds=2.8: toasts.append(text)
    )
    monkeypatch.setattr(
        r.graph.tooltip,
        "mark_mined",
        lambda _expr, _apply: None,
    )  # skip the view refresh
    r.graph.stateless_commands.run(mine_intents.MineCommand.EPISODE)
    _await_mining(r)
    assert sorted(note["fields"]["Expression"] for note in anki.added) == ["本", "読む"]
    assert "mined 2 · 0 dup" in toasts


@pytest.mark.parametrize(
    ("check", "add", "message"),
    [
        (b'{"result":[true]}', b'{"error":"unknown deck","result":null}', "unknown deck"),
        (b"{", None, "invalid response for canAddNotes"),
        (b'{"result":null}', None, "invalid response for canAddNotes"),
        (b'{"result":[true]}', b"\xff", "Check Anki before retrying"),
        pytest.param(
            b'{"result":[true]}',
            b'{"result":' + b"1" * 10000 + b"}",
            "Check Anki before retrying",
            id="oversized-integer",
        ),
        (b'{"result":[true]}', b'{"result":9223372036854775808}', "Check Anki before retrying"),
    ],
)
def test_bulk_mine_persists_commits_before_a_later_add_fails(
    monkeypatch, make_session, check, add, message
):
    import io
    import urllib.request
    from dataclasses import replace

    from util import FakeIPC

    from saitenka.app import anki as api

    replies = iter([b'{"result":[true]}', b'{"result":1}', check, add])

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: io.BytesIO(next(replies)))

    ipc = FakeIPC()
    ipc.props["path"] = "/x/Show - 01.mkv"
    anki = _FakeAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    r.graph.cue.set_subtitle("本を読む")
    transaction = _ports(r)
    plan = miner.preflight_bulk(transaction)
    assert plan is not None and len(plan.items) >= 2
    committed = []
    toasts = []
    monkeypatch.setattr(api, "resolve_anki", lambda: ("http://localhost:8765", None))
    transaction = replace(
        transaction,
        anki=api.Anki(),
        apply=replace(
            transaction.apply,
            commit_mined=lambda note_id, _card, _video: committed.append(note_id),
            record_link=lambda *_args: False,
            toast=lambda text, kind="ok": toasts.append((text, kind)),
        ),
    )
    monkeypatch.setattr(miner, "capture_media", lambda *_args, **_kwargs: ("", ""))
    prepared = miner.PreparedCapture(
        "bulk",
        None,
        miner.MediaNeeds(picture=False, audio=False),
        None,
        None,
        animated=False,
    )

    miner.commit_bulk(transaction, plan, prepared)

    assert committed == [1]
    [(text, kind)] = toasts
    assert kind == "err" and text.startswith("mined 1 · bulk failed:") and message in text
    assert "Could not save 1 scene link(s)." in text
    assert ("Check Anki" in text) == ("Check Anki" in message)


@pytest.mark.parametrize("replaced", [False, True])
def test_mine_link_mines_the_selected_stacked_entry(monkeypatch, tmp_path, make_session, replaced):
    """The per-entry ⊕ arrives as a 'mine:<i>' LinkBox; _mine_link mines cards_for(tok)[i] — clicking
    the しりぞく block (index 1) mines that reading/gloss, not the default のく."""
    import dicthelp
    from saitenka_tokenize.japanese import Token
    from util import FakeIPC

    from saitenka.app.features.tooltip import tooltip
    from saitenka.model import LinkBox

    d = dicthelp.term_zip(
        tmp_path / "tk.zip",
        "Multi",
        [["退く", "しりぞく", ["to retreat"]], ["退く", "のく", ["to step aside"]]],
    )
    ds = dicthelp.load_set([d])
    ipc = FakeIPC()
    ipc.props["path"] = "/x/S - 01.mkv"
    anki = _FakeAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig(), dictionaries=ds))
    r.graph.cue.set_subtitle("退いた")
    revision = ds.revision
    if replaced:
        replacement = dicthelp.term_zip(
            tmp_path / "replacement.zip",
            "Multi",
            [["退く", "のく", ["to step aside"]], ["退く", "ひく", ["to pull back"]]],
        )
        dicthelp.load_dict(replacement)
    toasts = []
    monkeypatch.setattr(r.graph.notifications, "show", lambda text, *_args: toasts.append(text))
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("", ""))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = Token(surface="退いた", lemma="退く", reading="のいた", pos="動詞", start=0, end=3)
    handled = tooltip._mine_link(  # cards_for: のく=0, しりぞく=1
        r.graph.profile.profile.dict_set,
        r.graph.tooltip.observation().metadata.terms,
        r.graph.mining.mine_token,
        LinkBox("mine:1", 0, 0, 10, 10),
        tok,
        dictionary_revision=revision,
    )
    _await_mining(r)
    assert handled
    if replaced:
        assert not anki.added
        assert "Dictionary changed. Look up the word again before mining." in toasts
        return
    f = anki.added[0]["fields"]
    assert (f["Expression"], f["ExpressionReading"]) == ("退く", "しりぞく")
    assert f["Glossary"] == "<ol><li>to retreat</li></ol>"


# --- #93: word-pronunciation audio attach at the mine-time add_note seam --------------------------


def _word_audio_pack(tmp_path, term: str, reading: str, filename: str):
    import json

    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "index.json").write_text(
        json.dumps({"index": {term: {reading: [filename]}}}, ensure_ascii=False), encoding="utf-8"
    )
    (pack / filename).write_bytes(b"fake-opus-bytes")
    return pack


def test_mine_token_attaches_word_audio_when_pack_resolves(monkeypatch, tmp_path, make_session):
    from util import FakeIPC

    pack = _word_audio_pack(tmp_path, "読む", "よむ", "yomu.opus")
    ipc = FakeIPC()
    anki = _FakeAnki()
    cfg = MineConfig(word_audio_pack=pack, word_audio_field="WordAudio")
    r = make_session(ipc, services=SessionServices(anki=anki, mining=cfg))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("p.jpg", "a.mp3"))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert len(anki.added) == 1
    note = anki.added[0]
    assert note["fields"]["WordAudio"] == "[sound:yomu.opus]"
    assert "yomu.opus" in anki.stored  # storeMediaFile called with the resolved file


def test_mine_token_leaves_word_audio_field_unset_on_a_pack_miss(
    monkeypatch, tmp_path, make_session
):
    """The pack has no entry for this word — the field must stay unset, not an empty [sound:] tag."""
    from util import FakeIPC

    pack = _word_audio_pack(tmp_path, "書く", "かく", "kaku.opus")  # different word
    ipc = FakeIPC()
    anki = _FakeAnki()
    cfg = MineConfig(word_audio_pack=pack, word_audio_field="WordAudio")
    r = make_session(ipc, services=SessionServices(anki=anki, mining=cfg))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("p.jpg", "a.mp3"))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert len(anki.added) == 1
    assert "WordAudio" not in anki.added[0]["fields"]
    assert anki.stored == []  # never stores media for a miss


def test_mine_token_never_uploads_an_out_of_pack_word_audio_file(
    monkeypatch, tmp_path, make_session
):
    """P1 containment through the mine path: a poisoned index entry escaping the pack dir (`../` or an
    absolute path) resolves to a miss — the word-audio field stays unset and store_media is NEVER called,
    so a shared/downloaded pack can't read+upload an arbitrary local file into Anki."""
    import json

    from util import FakeIPC

    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top-secret")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "index.json").write_text(
        json.dumps(
            {"index": {"読む": {"よむ": ["../secret.txt", str(secret)]}}}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    ipc = FakeIPC()
    anki = _FakeAnki()
    r = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(word_audio_pack=pack, word_audio_field="WordAudio")
        ),
    )
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("p.jpg", "a.mp3"))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert len(anki.added) == 1
    assert "WordAudio" not in anki.added[0]["fields"]  # out-of-pack entry → field unset
    assert not any("secret" in name for name in anki.stored)  # never uploaded the escaping file


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize("mined", [False, True])
@pytest.mark.parametrize("work", ["INLINE", "DEFERRED"])
def test_group_mined_of_marks_entries_by_expression(tmp_path, make_session, mined, work):
    import dicthelp
    from driver import Driver
    from util import FakeIPC, await_ready, session_gateway

    from saitenka.app.session.factory import SessionInfrastructure, TooltipWorkMode
    from saitenka.app.subtitle_raster import PillowRasterProvider
    from saitenka.app.subtitle_render import SubtitleRenderer

    dictionary = dicthelp.load_set(
        [
            dicthelp.term_zip(
                tmp_path / "gm.zip",
                "Multi",
                [
                    ["退く", "しりぞく", ["to retreat"]],
                    ["退く", "のく", ["to step aside"]],
                ],
            )
        ]
    )
    ipc = FakeIPC()
    ipc.props["osd-dimensions"] = {"w": 1280, "h": 720}
    gateway = session_gateway(ipc)
    reader = make_session(
        ipc,
        services=SessionServices(dictionaries=dictionary),
        infrastructure=SessionInfrastructure(
            renderer=SubtitleRenderer(PillowRasterProvider()),
            tooltip_work=TooltipWorkMode[work],
        ),
    )
    try:
        if mined:
            reader.graph.mining.record_mined_expression("退く")
        reader.graph.presentation.refresh_osd()
        reader.graph.playback.observe("sub-text", "退いた")
        reader.pump()
        ui = Driver(reader).move_to_word(0)
        await_ready(
            lambda: ui.tip_shown, "grouped tooltip did not open", pump=reader.pump, timeout=1.0
        )

        flags = reader.graph.tooltip.observation().metadata.group_mined
        assert tuple(flags or (False, False)) == (mined, mined)
    finally:
        reader.close()
        gateway.close()


def test_mine_fills_id_field_from_a_jmdict_derived_dicts_seq(monkeypatch, tmp_path, make_session):
    """#255 end-to-end: dict-first mining with an imported JMdict-derived dict (Jitendex-titled) and
    `[dictdb] persist_seq` on writes the real Kanji Study deep-link `ID` field — without jamdict."""
    import dicthelp
    from util import FakeIPC

    from saitenka.app.config import DictDbOptions
    from saitenka.app.dictdb import DictionaryDb

    d = dicthelp.term_zip(tmp_path / "jx.zip", "Jitendex", [["読む", "よむ", ["to read"]]])  # seq=1
    db = DictionaryDb.open(db_opts=DictDbOptions(persist_seq=True))
    ds = dicthelp.load_set([d], on=db)
    ipc = FakeIPC()
    ipc.props["path"] = "/x/Show - 01.mkv"
    anki = _FakeAnki()
    r = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig(), dictionaries=ds))
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(miner, "capture_media", lambda _p, _base, _video, **_k: ("", ""))
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    tok = next(t for t in r.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む")
    r.graph.mining.mine_token(tok)
    _await_mining(r)
    assert anki.added[0]["fields"]["ID"] == "1"


def test_card_for_degrades_without_jamdict(monkeypatch):
    """When the optional jmdict extra (jamdict) isn't installed, card_for degrades to an
    expression-only card instead of crashing — the broad except in lookup is load-bearing."""
    from saitenka.app import lookup

    lookup.card_data.cache_clear()

    def _no_jam():
        raise ImportError("No module named 'jamdict'")

    monkeypatch.setattr(lookup, "_jam", _no_jam)
    tok = next(t for t in tokenize("本を読む") if t.surface == "読む")
    card = lookup.card_for(tok)
    assert card.expression == "読む"
    assert card.glossary_html == ""
    lookup.card_data.cache_clear()  # don't leave the poisoned (jamdict-less) entry cached


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("mine:0", 0),
        ("mine:3", 3),
        ("それにしては", None),  # an ordinary cross-reference
        ("mine:", None),
        ("mine:abc", None),
        ("mine:1.5", None),
        (None, None),
        (42, None),
    ],
)
def test_a_stacked_entry_mine_link_is_read_without_breaking_navigation(query, expected):
    """The ⊕ rides the normal link hit-test, so this runs on EVERY link click. A malformed suffix
    has to read as "not a mine link" rather than raise, or one bad dictionary entry breaks
    navigation for every link in the panel."""
    from saitenka.app.features.tooltip.tooltip import mine_index

    assert mine_index(query) == expected


@pytest.mark.parametrize("delay", [-11.0, -2.0, 0.0, 2.0])
def test_media_capture_freezes_delay_before_later_playback_changes(
    monkeypatch, make_session, delay
):
    from util import FakeIPC

    ipc = FakeIPC()
    ipc.props.update(
        {
            "path": "/video.mkv",
            "sub-start": 10.0,
            "sub-end": 12.0,
            "sub-delay": delay,
            "aid": 1,
            "track-list": [{"id": 1, "type": "audio", "ff-index": 1}],
        }
    )
    reader = make_session(ipc, services=SessionServices(anki=_FakeAnki(), mining=MineConfig()))
    operation = _ports(reader)
    captured = []

    def audio(_video, span, _path, **_kwargs):
        captured.append((span.start, span.end))

    monkeypatch.setattr(miner, "clip_audio", audio)
    monkeypatch.setattr(miner, "screenshot", lambda *_args: None)
    ipc.props["sub-delay"] = 99.0

    miner.capture_media(operation, "frozen", "/video.mkv")

    assert captured == [(max(0.0, 10.0 + delay), 12.0 + delay)]


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize("missing", ["sub-start", "sub-end", "source-change", "file-loaded"])
def test_incomplete_cue_keeps_the_word_without_inventing_a_scene(
    monkeypatch, make_session, missing
):
    from pathlib import Path

    from util import FakeIPC

    ipc, anki = FakeIPC(), _FakeAnki()
    ipc.props.update({"path": "/Old.mkv", "time-pos": 91.0, "sub-start": 90.0, "sub-end": 92.0})
    config = MineConfig(
        card_format={"Word": "{expression}", "Info": "{misc}", "Audio": "{sentence-audio}"}
    )
    reader = make_session(ipc, services=SessionServices(anki=anki, mining=config))
    graph = reader.graph
    notices = []
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    monkeypatch.setattr(graph.notifications, "show", lambda text, *_args: notices.append(text))
    graph.playback.install_seed(dict(ipc.props))
    if missing in {"source-change", "file-loaded"}:
        graph.episode_watch.install_reslot_hook(
            lambda _path: graph.reslot.rebind_episode(), initial=Path("/Old.mkv")
        )
        ipc.props.update({"path": "/New.mkv", "time-pos": None, "sub-start": None, "sub-end": None})
        if missing == "file-loaded":
            graph.episode_watch.file_loaded()
        else:
            graph.playback.observe("path", "/New.mkv")
    else:
        graph.playback.observe(missing, None)
        graph.playback.observe("time-pos", None)
    graph.playback.observe("sub-text", "本を読む")
    reader.pump()

    graph.mining.mine_index(0)
    _await_mining(reader)

    fields = anki.added[0]["fields"]
    assert fields["Word"] == "本"
    assert fields["Info"] == ("New" if missing in {"source-change", "file-loaded"} else "Old")
    assert graph.mining.store.by_note_id(1).media_start is None
    assert any("timing unavailable" in message for message in notices)


@pytest.mark.parametrize("delay", [-2.0, 0.0, 2.0])
@pytest.mark.integration
@pytest.mark.timeout(5)
def test_mining_persists_authored_identity_and_frozen_media_bounds(
    monkeypatch, make_session, delay
):
    from util import FakeIPC, await_ready

    ipc, anki = FakeIPC(), _HeldAddAnki()
    ipc.props.update(
        {"path": "/Show - 01.mkv", "sub-start": 10.0, "sub-end": 12.0, "sub-delay": delay}
    )
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki, mining=MineConfig(card_format={"Word": "{expression}"})
        ),
    )
    reader.graph.playback.observe("sub-text", "本を読む")
    reader.pump()
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    try:
        reader.graph.mining.mine_token(token)
        await_ready(anki.entered.is_set, "Anki add not started", pump=reader.pump)
        ipc.props["sub-delay"] = 99.0
        anki.release.set()
        _await_mining(reader)
        card = reader.graph.mining.store.by_note_id(1)
        assert (card.cue_start, card.cue_end) == (10.0, 12.0)
        assert (card.media_start, card.media_end) == (10.0 + delay, 12.0 + delay)
    finally:
        anki.release.set()


@pytest.mark.parametrize(
    ("property_name", "value"),
    [
        ("options/sub-speed", 1.1),
        ("options/sub-fps", 25),
        ("options/play-direction", "backward"),
        ("sub-delay", float("nan")),
        ("sub-end", 9.0),
        ("sub-delay", -12.0),
    ],
)
def test_mining_rejects_unsupported_or_invalid_cue_timing(
    monkeypatch, make_session, property_name, value
):
    from util import FakeIPC

    ipc, anki = FakeIPC(), _FakeAnki()
    ipc.props.update(
        {"path": "/video.mkv", "sub-start": 10.0, "sub-end": 12.0, property_name: value}
    )
    reader = make_session(ipc, services=SessionServices(anki=anki, mining=MineConfig()))
    reader.graph.playback.observe("sub-text", "本を読む")
    reader.pump()
    messages = []
    monkeypatch.setattr(
        reader.graph.notifications, "show", lambda text, *_args: messages.append(text)
    )
    reader.graph.mining.mine_index(0)
    assert anki.added == []
    assert not reader.graph.mining.operation_pending
    assert messages and messages[-1].startswith("mine failed:")


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize(("aid", "stream"), [(1, 1), (42, 5)])
def test_deferred_mining_keeps_selected_audio_stream(monkeypatch, make_session, aid, stream):
    from pathlib import Path

    from util import FakeIPC, await_ready

    class HeldDedupe(_FakeAnki):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def find_notes(self, query):
            if '"Word:' in query:
                self.entered.set()
                assert self.release.wait(5), "release deferred mining"
            return super().find_notes(query)

    ipc, anki = FakeIPC(), HeldDedupe()
    tracks = [{"id": aid, "type": "audio", "ff-index": stream, "selected": True}]
    if aid == 42:
        tracks.insert(0, {"id": 7, "type": "audio", "ff-index": 1, "selected": False})
    ipc.props.update(
        {"path": "/video.mkv", "sub-start": 10.0, "sub-end": 12.0, "aid": aid, "track-list": tracks}
    )
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=anki,
            mining=MineConfig(card_format={"Word": "{expression}", "Audio": "{sentence-audio}"}),
        ),
    )
    reader.graph.playback.install_seed(dict(ipc.props))
    reader.graph.playback.observe("sub-text", "本を読む")
    reader.pump()
    commands = []

    def run(cmd, **_kwargs):
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"selected audio")

    monkeypatch.setattr("saitenka.app.media.subprocess.run", run)
    monkeypatch.setattr(PreviewController, "present_mined", _discard_preview)
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    try:
        reader.graph.mining.mine_token(token)
        await_ready(anki.entered.is_set, "preflight did not start", pump=reader.pump)
        assert commands == []
        ipc.set_prop("aid", 99)
        ipc.set_prop("track-list", [{"id": 99, "type": "audio", "ff-index": 8}])
        tracks[-1]["ff-index"] = 9
        reader.pump()
        anki.release.set()
        _await_mining(reader)
        assert [(cmd[cmd.index("-i") + 1], cmd[cmd.index("-map") + 1]) for cmd in commands] == [
            ("/video.mkv", f"0:{stream}")
        ]
        assert anki.added[0]["fields"]["Audio"].startswith("[sound:")
    finally:
        anki.release.set()


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    ("aid", "tracks", "reason"),
    [
        (False, [], "audio is disabled"),
        ("no", [], "audio is disabled"),
        (None, [], "audio selection unavailable"),
        (2, [{"id": 1, "type": "audio", "ff-index": 1}], "selected audio track is missing"),
        (2, [{"id": 2, "type": "audio"}], "selected audio stream is unidentified"),
        (2, [{"id": 2, "type": "audio", "ff-index": -1}], "selected audio stream is unidentified"),
        (
            2,
            [{"id": 2, "type": "audio", "ff-index": True}],
            "selected audio stream is unidentified",
        ),
        (
            2,
            [
                {
                    "id": 2,
                    "type": "audio",
                    "external": True,
                    "external-filename": "/ja.mka",
                    "ff-index": 0,
                }
            ],
            "external audio capture is unsupported",
        ),
    ],
)
def test_unavailable_audio_never_substitutes_another_track(
    monkeypatch, make_session, aid, tracks, reason, required
):
    from util import FakeIPC

    ipc = FakeIPC()
    ipc.props.update(
        {"path": "/video.mkv", "sub-start": 10.0, "sub-end": 12.0, "aid": aid, "track-list": tracks}
    )
    fields = {"Word": "{expression}"}
    if required:
        fields["Audio"] = "{sentence-audio}"
    reader = make_session(
        ipc, services=SessionServices(anki=_FakeAnki(), mining=MineConfig(card_format=fields))
    )
    toasts, commands = [], []
    monkeypatch.setattr(
        reader.graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: toasts.append((text, kind)),
    )
    monkeypatch.setattr(
        "saitenka.app.media.subprocess.run", lambda *args, **_kwargs: commands.append(args)
    )

    picture, audio = miner.capture_media(_ports(reader), "unavailable", "/video.mkv")

    assert (picture, audio, commands) == ("", "", [])
    assert toasts == ([(reason, "warn")] if required else [])


class _RetainedAnki(_FakeAnki):
    def __init__(self):
        super().__init__(existing=[42])
        self.fields = {
            "Expression": "読む",
            "ExpressionReading": "よむ",
            "Sentence": "以前の文",
            "SentenceFurigana": "以前[いぜん]の文[ぶん]",
            "SentenceTranslation": "old translation",
            "SentenceAudio": "[sound:old.mp3]",
            "Picture": '<img src="old.jpg">',
            "MiscInfo": "old source",
            "Glossary": "old definition",
            "ID": "retained-dictionary-id",
        }
        self.cards = [
            {
                "cardId": 77,
                "queue": 2,
                "due": 100,
                "ivl": 90,
                "reps": 12,
                "lapses": 1,
                "data": '{"s":92,"d":4}',
            }
        ]
        self.updates = []
        self.messages = []
        self.missing = False
        self.before_read = lambda: None
        self.after_update = lambda: None

    def notes_info(self, ids):
        self.before_read()
        return (
            []
            if self.missing or 42 not in ids
            else [
                {
                    "noteId": 42,
                    "modelName": "Kiku",
                    "fields": {name: {"value": value} for name, value in self.fields.items()},
                    "cards": [77],
                }
            ]
        )

    def retrieve_media(self, _name):
        return None

    def update_note_fields(self, note_id, fields):
        self.updates.append((note_id, fields.copy()))
        self.fields.update(fields)
        self.after_update()


def _merge_session(make_session, monkeypatch, *, adapter="kiku", playhead=11.0):
    from pathlib import Path

    from saitenka_card import CardData
    from util import FakeIPC, await_ready

    ipc, anki = FakeIPC(), _RetainedAnki()
    ipc.props.update(
        {
            "path": "/Show - 01.mkv",
            "time-pos": playhead,
            "sub-start": 10.0,
            "sub-end": 12.0,
            "sub-delay": 2.0,
            "aid": 42,
            "track-list": [{"id": 42, "type": "audio", "ff-index": 3}],
        }
    )
    reader = make_session(
        ipc,
        services=SessionServices(anki=anki, mining=MineConfig(model="Kiku", merge_adapter=adapter)),
    )
    monkeypatch.setattr(
        reader.graph.notifications, "show", lambda text, *_args: anki.messages.append(text)
    )
    reader.graph.playback.install_seed(dict(ipc.props))
    reader.graph.playback.observe("sub-text", "本を読む")
    reader.pump()
    commands = []

    def run(cmd, **_kwargs):
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"scene media")

    monkeypatch.setattr("saitenka.app.media.subprocess.run", run)
    token = next(
        t for t in reader.graph.subtitle_presentation.cue.current.tokens if t.surface == "読む"
    )
    reader.graph.mining.mine_token(token, card=CardData("読む", "よむ", "definition"))
    _await_mining(reader)
    await_ready(
        lambda: reader.graph.preview.state.open, "duplicate preview missing", pump=reader.pump
    )
    return reader, ipc, anki, commands


def _click_merge(reader):
    rect = reader.graph.preview.panel.merge_rect
    assert rect is not None
    assert reader.graph.preview_commands.click(rect[0] + rect[2] / 2, rect[1] + rect[3] / 2)
    _await_mining(reader)


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize(("playhead", "expected"), [(11.0, "11.0"), (None, "12.0")])
def test_manual_merge_uses_admitted_scene_and_preserves_retained_cards(
    monkeypatch, make_session, playhead, expected
):
    import copy

    from saitenka_card.merge import scene_ids

    reader, ipc, anki, commands = _merge_session(make_session, monkeypatch, playhead=playhead)
    before_cards = copy.deepcopy(anki.cards)
    original_link = reader.graph.mining.store.record(
        note_id=42,
        video_path="/Original - 01.mkv",
        cue_start=1.0,
        cue_end=2.0,
        expression="読む",
        reading="よむ",
        deck="Saitenka::Mining",
    )
    before_preview = reader.graph.preview.state.content
    assert commands == []
    assert reader.graph.preview.panel.dup_rect is not None
    ipc.set_prop("time-pos", 80.0)
    ipc.set_prop("sub-delay", -5.0)
    ipc.set_prop("aid", 99)
    ipc.set_prop("track-list", [{"id": 99, "type": "audio", "ff-index": 9}])
    reader.pump()
    _click_merge(reader)
    assert anki.added == []
    assert [note_id for note_id, _fields in anki.updates] == [42]
    assert anki.cards == before_cards
    assert anki.fields["ID"] == "retained-dictionary-id"
    assert anki.fields["Glossary"] == "old definition"
    assert len(scene_ids(anki.fields)) == 2
    assert "本を<b>読む</b>" in anki.fields["Sentence"]
    assert "以前[いぜん]の文[ぶん]" in anki.fields["SentenceFurigana"]
    assert "本を<b>読む</b>" in anki.fields["SentenceFurigana"]
    assert anki.fields["SentenceTranslation"].endswith("></span>")
    assert commands[0][commands[0].index("-ss") + 1] == expected
    assert commands[1][commands[1].index("-map") + 1] == "0:3"
    assert commands[1][commands[1].index("-ss") + 1] == "11.500"
    assert reader.graph.preview.state.content is before_preview
    assert reader.graph.mining.store.for_path("/Show - 01.mkv") == []
    assert reader.graph.mining.store.by_note_id(42) == original_link


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_repeating_same_merge_does_not_append_or_store_media_twice(monkeypatch, make_session):
    reader, _ipc, anki, commands = _merge_session(make_session, monkeypatch)
    _click_merge(reader)
    once = anki.fields.copy()
    _click_merge(reader)
    assert anki.fields == once
    assert len(anki.updates) == 1
    assert len(commands) == 2
    assert len(anki.stored) == 2


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "failure", ["missing", "deleted-during-media", "conflict", "media", "collision"]
)
def test_merge_refuses_precommit_failure_without_overwriting_retained_note(
    monkeypatch, make_session, failure
):
    from saitenka.app.features.mining import merge_encounter

    reader, _ipc, anki, _commands = _merge_session(make_session, monkeypatch)
    if failure == "missing":
        anki.missing = True
    elif failure == "deleted-during-media":

        def deleted_at_write(*_args, **_kwargs):
            anki.missing = True
            return "audio.m4a", None

        monkeypatch.setattr(merge_encounter.miner, "_capture_audio", deleted_at_write)
    elif failure == "conflict":

        def changed_at_write():
            anki.fields["Sentence"] = "externally edited"

        monkeypatch.setattr(
            merge_encounter.miner,
            "_capture_audio",
            lambda *_a, **_k: (changed_at_write() or "audio.m4a", None),
        )
    elif failure == "media":
        monkeypatch.setattr(
            merge_encounter.miner, "_capture_audio", lambda *_a, **_k: ("", OSError("no audio"))
        )
    else:
        from saitenka_card.merge import merge_scene

        offer = reader.graph.mining.merge_offer
        anki.fields.update(
            merge_scene(
                anki.fields,
                {
                    "Sentence": "other",
                    "SentenceAudio": "[sound:x]",
                    "Picture": '<img src="x">',
                    "MiscInfo": "other",
                },
                42,
                offer.group_id,
            )
        )
    before = anki.fields.copy()
    preview = reader.graph.preview.state.content
    _click_merge(reader)
    assert anki.updates == []
    assert anki.fields == (
        {**before, "Sentence": "externally edited"} if failure == "conflict" else before
    )
    assert reader.graph.preview.state.content is preview
    assert "merge failed" in anki.messages[-1]


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_unsupported_adapter_keeps_preview_and_add_anyway_without_merge(monkeypatch, make_session):
    reader, _ipc, anki, commands = _merge_session(make_session, monkeypatch, adapter="")
    assert reader.graph.preview.panel.merge_rect is None
    assert reader.graph.preview.panel.dup_rect is not None
    assert anki.updates == []
    assert commands == []


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize("at_commit", [False, True])
def test_merge_cancellation_respects_field_update_commit_point(
    monkeypatch, make_session, at_commit
):
    from saitenka.app.features.mining import merge_encounter

    reader, _ipc, anki, _commands = _merge_session(make_session, monkeypatch)
    before = anki.fields.copy()
    preview = reader.graph.preview.state.content
    from util import await_ready

    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert release.wait(5), "release merge worker"

    if at_commit:
        anki.after_update = hold
    else:
        original = merge_encounter.miner._capture_audio

        def hold_after_audio(*args, **kwargs):
            result = original(*args, **kwargs)
            hold()
            return result

        monkeypatch.setattr(merge_encounter.miner, "_capture_audio", hold_after_audio)
    try:
        reader.graph.preview_commands.merge_duplicate()
        await_ready(entered.is_set, "merge did not reach cancellation point", pump=reader.pump)
        assert reader.graph.preview.state.content.merge_pending
        rect = reader.graph.preview.panel.merge_rect
        assert reader.graph.preview_commands.click(rect[0] + rect[2] / 2, rect[1] + rect[3] / 2)
        assert not reader.graph.preview.state.content.merge_pending
        release.set()
        _await_mining(reader)
    finally:
        release.set()
    assert bool(anki.updates) is at_commit
    assert (anki.fields == before) is not at_commit
    assert reader.graph.preview.state.content is preview
    assert ("scene attached" in anki.messages[-1]) is at_commit
    assert not reader.graph.preview.state.content.merge_pending


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_dismissed_preview_cannot_reuse_its_merge_offer(monkeypatch, make_session):
    reader, _ipc, anki, commands = _merge_session(make_session, monkeypatch)
    offer = reader.graph.mining.merge_offer
    reader.graph.preview_commands.hide()
    reader.graph.mining.merge_duplicate(offer)
    _await_mining(reader)
    assert anki.updates == []
    assert commands == []


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_unknown_merge_commit_is_visible_and_never_rolled_back(monkeypatch, make_session):
    reader, _ipc, anki, _commands = _merge_session(make_session, monkeypatch)

    def lost_response():
        raise OSError("response lost after update")

    anki.after_update = lost_response
    _click_merge(reader)
    assert len(anki.updates) == 1
    assert "本を<b>読む</b>" in anki.fields["Sentence"]
    assert "merge outcome unknown" in anki.messages[-1]


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_replacing_duplicate_preview_does_not_reuse_its_merge_offer(monkeypatch, make_session):
    from saitenka_card import CardData

    reader, _ipc, anki, commands = _merge_session(make_session, monkeypatch)
    offer = reader.graph.mining.merge_offer
    prepared = miner_ui.prepare_existing(
        reader.graph.preview_commands.card_source(),
        42,
        CardData("読む", "よむ", "definition"),
        "exists",
    )
    miner_ui.show_preview(reader.graph.preview_commands.ports(), prepared.data, prepared.audio)
    reader.graph.mining.merge_duplicate(offer)
    _await_mining(reader)
    assert reader.graph.preview.panel.merge_rect is None
    assert anki.updates == []
    assert commands == []


def test_mining_keeps_selected_rank_and_pitch_across_capture(monkeypatch, tmp_path, make_session):
    import dicthelp
    from util import FakeIPC

    def metadata(rank, position):
        freq = dicthelp.meta_zip(tmp_path / "f.zip", "F", "freq", [["猫", rank]])
        pitch = dicthelp.meta_zip(
            tmp_path / "p.zip",
            "P",
            "pitch",
            [["猫", {"reading": "ねこ", "pitches": [{"position": position}]}]],
        )
        return [freq], [pitch]

    terms = dicthelp.term_zip(tmp_path / "d.zip", "D", [["猫", "ねこ", ["cat"]]])
    ds = dicthelp.load_set([terms], *metadata(1, 0))
    anki = _FakeAnki()
    cfg = MineConfig(card_format={"Rank": "{frequency-rank}", "Pitch": "{pitch-accent-positions}"})
    reader = make_session(
        FakeIPC(), services=SessionServices(anki=anki, mining=cfg, dictionaries=ds)
    )
    tok = tokenize("猫")[0]

    def capture(*_args, **_kwargs):
        dicthelp.load_set([], *metadata(9, 1))
        return "", ""

    monkeypatch.setattr(miner, "capture_media", capture)
    miner.mine_token(_ports(reader), tok)
    assert anki.added[0]["fields"]["Rank"] == "1"
    assert anki.added[0]["fields"]["Pitch"] == "0"
    assert ds.frequency_field(tok)[1] == "9"
    assert ds.pitch_field(tok)[1] == "1"


def test_mining_stale_visible_dictionary_requests_a_fresh_lookup(tmp_path, make_session):
    from dataclasses import replace

    import dicthelp
    from util import FakeIPC

    path = tmp_path / "d.zip"
    ds = dicthelp.load_set([dicthelp.term_zip(path, "D", [["猫", "ねこ", ["cat"]]])])
    anki = _FakeAnki()
    cfg = MineConfig(card_format={"Expression": "{expression}"})
    reader = make_session(
        FakeIPC(), services=SessionServices(anki=anki, mining=cfg, dictionaries=ds)
    )
    graph = reader.graph
    graph.screen.osd = (1920, 1080)
    graph.playback.observe("sub-text", "猫")
    graph.cue.settle()
    tok = graph.subtitle_presentation.cue.current.tokens[0]
    graph.tooltip.select(0)
    graph.tooltip.panel_for(tok, graph.tooltip.inflected_surface(0), mined=False)
    graph.tooltip.show_tooltip(0)
    assert graph.tooltip.observation().reading == "ねこ"
    dicthelp.load_dict(dicthelp.term_zip(path, "D", [["猫", "ねこ", ["kitty"]]]))
    warnings = []
    p = _ports(reader)
    miner.mine_token(
        replace(p, apply=replace(p.apply, toast=lambda msg, kind: warnings.append((msg, kind)))),
        tok,
    )
    assert warnings == [("Dictionary changed. Look up the word again before mining.", "warn")]
    assert not anki.added
