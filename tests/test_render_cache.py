"""Persistent cross-session render cache (#149): the SQLite store + the Panel seed/store round-trip.

The cache persists a cost-gated precomposed first viewport so a cold hover in a later session is
copy+upload, not a head raster. These assert the observable contract: a stored head reads back
byte-identical, a config/geometry mismatch is a safe miss (→ live render), the cost gate keeps short
heads out, and the byte ceiling LRU-evicts. No mpv, no dicts — the store keys on plain strings and the
Panel round-trip uses constructed rows, mirroring test_windowed_prefetch.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import ClassVar
from weakref import WeakKeyDictionary

import numpy as np
import pytest
from session_builder import build_session

from saitenka.app.config import ReaderOptions
from saitenka.app.features.tooltip import (
    nested_popup,
    tooltip,
    tooltip_engaged,
    tooltip_panel,
    tooltip_raster,
)
from saitenka.app.features.tooltip.popups import Panel
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.render_cache import (
    RenderCache,
    config_signature,
    content_key,
    dict_set_signature,
)
from saitenka.app.session.factory import (
    SessionInfrastructure,
    SessionServices,
)
from saitenka.panel import Definition, Entry, panel_rows
from saitenka.runtime import EffectError, EffectFinished, EffectId, EffectOutcome

WIDTH = 384
SIG = "v1|w384|c260|test-dicts"


class _DeferredRenderSubmitter:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return True

    def finish(self):
        call = self.calls.pop(0)
        result = tooltip_raster.run_render_ahead(call["request"], threading.Event())
        call["on_finished"](
            EffectFinished(
                EffectId(1),
                call["owner"],
                call["identity"],
                EffectOutcome.SUCCEEDED,
                result=result,
            )
        )

    def finish_all(self):
        while self.calls:
            self.finish()


class _DeferredEngagedSubmitter:
    def __init__(self, reader):
        self.run = reader.graph.tooltip.run_engaged
        self.calls = []
        self.reject_next = False

    def __call__(self, **kwargs):
        if self.reject_next:
            self.reject_next = False
            return False
        self.calls.append(kwargs)
        return True

    def finish(self, *, outcome=EffectOutcome.SUCCEEDED, run=True):
        call = self.calls.pop(0)
        result = self.run(call["request"]) if run else None
        call["on_finished"](
            EffectFinished(
                EffectId(1),
                call["owner"],
                call["identity"],
                outcome,
                result=result,
                error=EffectError.INTERNAL if outcome is EffectOutcome.FAILED else None,
            )
        )


class _SwitchableSubmitter:
    def __init__(self):
        self.target = None

    def __call__(self, **kwargs):
        if self.target is None:
            return False
        return self.target(**kwargs)


_ENGAGED_SLOTS: WeakKeyDictionary[object, _SwitchableSubmitter] = WeakKeyDictionary()
_METADATA_SLOTS: WeakKeyDictionary[object, _SwitchableSubmitter] = WeakKeyDictionary()
_RENDER_SUBMITTERS: WeakKeyDictionary[object, _DeferredRenderSubmitter] = WeakKeyDictionary()


def _enable_engaged(reader):
    submitter = _DeferredEngagedSubmitter(reader)
    _ENGAGED_SLOTS[reader].target = submitter
    return submitter


def _render_submitter(reader) -> _DeferredRenderSubmitter:
    return _RENDER_SUBMITTERS[reader]


def _cache(tmp_path, **kw) -> RenderCache:
    cache = RenderCache.open(
        tmp_path / "render.sqlite", max_bytes=kw.pop("max_bytes", 10 * 1024**2)
    )
    assert cache is not None
    return cache


def _view(h: int = 260, w: int = WIDTH, fill: int = 7) -> np.ndarray:
    return np.full((h, w, 4), fill, dtype=np.uint8)


def _entry(n_defs: int = 20) -> Entry:
    return Entry(
        headword=["掛ける", {"tag": "rt", "content": "かける"}],
        defs=[
            Definition(f"辞書{i}", [f"意味{i}：長い説明文が縦に伸びていく本文。" * 2])
            for i in range(n_defs)
        ],
    )


def test_get_misses_across_config_partitions(tmp_path):
    cache = _cache(tmp_path)
    cache.put(SIG, "kakeru", 260, 260, 4000, _view())
    assert cache.peek_compressed("v1|w640|c432|test-dicts", "kakeru") is None


def test_stem_scored_tooltip_pixels_are_not_reused_for_selected_entry_difficulty(tmp_path):
    cache = _cache(tmp_path)
    cache.put("v1|w384|c260|test-dicts", "compound", 260, 260, 4000, _view())
    current = config_signature(width=384, cap=260, dict_sig="test-dicts")

    assert cache.peek_compressed(current, "compound") is None


def test_put_is_idempotent_last_write_wins(tmp_path):
    cache = _cache(tmp_path)
    cache.put(SIG, "kakeru", 260, 260, 4000, _view(fill=1))
    cache.put(SIG, "kakeru", 260, 260, 4000, _view(fill=9))
    got = cache.peek_compressed(SIG, "kakeru")
    assert got is not None and int(got.inflate().array[0, 0, 0]) == 9
    assert cache.stats()[0] == 1  # replaced, not duplicated


def test_put_never_trims_on_the_live_path(tmp_path):
    # The live write path (prefetch worker) must NOT trim — no per-put SUM(nbytes) scan. Three writes
    # past a 2-entry ceiling all survive until enforce_limits() runs offline.
    cache = _cache(tmp_path)
    cache.put(SIG, "a", 260, 260, 4000, _view(fill=1))
    cache.put(SIG, "b", 260, 260, 4000, _view(fill=2))
    cache.max_bytes = cache.stats()[1] + 1  # room for ~two — yet put still won't evict
    cache.put(SIG, "c", 260, 260, 4000, _view(fill=3))
    assert cache.stats()[0] == 3  # nothing evicted on the live path


def test_enforce_limits_evicts_oldest_inserted_offline(tmp_path):
    # Eviction is OFFLINE (prewarm) now, oldest-INSERTED first — a read no longer bumps recency (pure
    # read, no write). So a recently-read-but-oldest entry is still the victim.
    cache = _cache(tmp_path)
    cache.put(SIG, "a", 260, 260, 4000, _view(fill=1))
    cache.put(SIG, "b", 260, 260, 4000, _view(fill=2))
    cache.max_bytes = cache.stats()[1] + 1  # room for ~the two present, but not a third
    cache.put(SIG, "c", 260, 260, 4000, _view(fill=3))
    cache.peek_compressed(SIG, "a")  # a read does NOT save 'a' anymore (recency untracked)
    cache.enforce_limits()
    assert cache.peek_compressed(SIG, "a") is None  # oldest despite the recent read
    assert cache.peek_compressed(SIG, "b") is not None
    assert cache.peek_compressed(SIG, "c") is not None


def test_protected_prewarm_rows_evict_last(tmp_path):
    # The capped-cache fix, now enforced offline: enforce_limits evicts an unprotected row before a
    # prewarmed (protected=True) popular head — so a live write-back never thrashes the prewarm set.
    cache = _cache(tmp_path)
    cache.put(SIG, "popular", 260, 260, 4000, _view(fill=1), protected=True)  # prewarmed
    cache.put(SIG, "rare1", 260, 260, 4000, _view(fill=2))  # live write-back
    cache.max_bytes = cache.stats()[1] + 1  # room for ~two, not three
    cache.put(SIG, "rare2", 260, 260, 4000, _view(fill=3))  # live: no trim here
    cache.enforce_limits()  # offline: must evict rare1 (unprotected, oldest), NOT popular
    assert cache.peek_compressed(SIG, "popular") is not None  # protected — survived
    assert cache.peek_compressed(SIG, "rare1") is None  # unprotected + oldest — evicted
    assert cache.peek_compressed(SIG, "rare2") is not None


def test_config_signature_varies_with_width_and_dicts():
    a = config_signature(width=384, cap=260, dict_sig="X")
    assert a != config_signature(width=640, cap=260, dict_sig="X")
    assert a != config_signature(width=384, cap=432, dict_sig="X")
    assert a != config_signature(width=384, cap=260, dict_sig="Y")


def test_dict_set_signature_tracks_titles_and_db_stamp(tmp_path):
    db = tmp_path / "dictionaries.sqlite"
    db.write_bytes(b"x" * 10)
    ds = SimpleNamespace(
        dicts=[SimpleNamespace(title="Jitendex", db=SimpleNamespace(path=db))],
        freq_titles=["Freq"],
        pitch_titles=[],
    )
    sig = dict_set_signature(ds)
    ds2 = SimpleNamespace(
        dicts=[SimpleNamespace(title="Other", db=SimpleNamespace(path=db))],
        freq_titles=["Freq"],
        pitch_titles=[],
    )
    assert dict_set_signature(ds2) != sig  # a different dict title → different partition
    db.write_bytes(b"x" * 20)  # a re-import changes size → different stamp
    assert dict_set_signature(ds) != sig


def test_cost_gate_skips_short_heads(tmp_path):
    # A head shorter than min_height (the common, cheap-cold case) is NOT persisted — the cache stays
    # bounded to the pathological tall tail.
    cache = _cache(tmp_path)
    writer = Panel.from_rows(panel_rows(_entry(2), WIDTH), WIDTH, "かける")
    cap = 260
    writer.render_head(cap)
    tall_gate = writer.full_height + 10_000
    writer.precompose_head(
        cap, cache=cache, config_sig=SIG, content_key="short", min_height=tall_gate
    )
    assert cache.stats()[0] == 0  # nothing stored


class _TallDS:
    """A dict set stand-in whose every entry is tall (scrollable) so the cost gate keeps it."""

    dicts: ClassVar[list] = []
    freq_titles: ClassVar[list] = []
    pitch_titles: ClassVar[list] = []

    def entry_for(self, tok, inflected=None, *, extra_terms=()):  # noqa: ARG002  # protocol shape
        para = "とても長い定義の本文で" * 8
        return Entry(
            headword=[tok.surface],
            reading=getattr(tok, "reading", "") or tok.surface,
            defs=[Definition(f"辞書{i}", [para]) for i in range(3)],
        )

    def has_term(self, *forms):  # noqa: ARG002  # protocol shape
        return False

    def rareness_rank(self, _token):  # protocol shape
        """No frequency dictionaries, so no blended rank and no pill."""
        return


def test_cold_show_paints_directly_from_cache_before_building(tmp_path, monkeypatch, make_session):
    # The whole point of #149's direct-paint: a cold hover the cache HAS uploads the cached pixels
    # WITHOUT the build+measure+raster pipeline. Prove the path (not just identical pixels) with a
    # sentinel array a fresh raster could never produce — if mpv receives the sentinel, it came from disk.
    from util import FakeIPC

    from saitenka.app.config import TooltipOptions
    from saitenka.app.render_cache import content_key

    monkeypatch.setenv("SAITENKA_CACHE_DIR", str(tmp_path))
    r = make_session(
        FakeIPC(),
        services=SessionServices(
            dictionaries=_TallDS(),
        ),
        options=ReaderOptions(tooltip=TooltipOptions(render_cache=True)),
    )
    r.graph.screen.osd = (1920, 1080)
    r.graph.cue.set_subtitle("本命を読む")
    i = next(
        i for i, t in enumerate(r.graph.subtitle_presentation.cue.current.tokens) if t.is_content
    )
    r.graph.tooltip.select(i)
    tok = r.graph.subtitle_presentation.cue.current.tokens[i]
    cap, w = r.graph.tooltip.scale().cap, r.graph.tooltip.scale().width
    key = r.graph.tooltip.panel_key(
        tok,
        r.graph.tooltip.inflected_surface(i),
        mined=r.graph.tooltip.is_mined(tok),
    )

    # The reader uses the cache only WHEN AVAILABLE, so create + inject it (prewarm's role). The MAIN
    # thread now direct-paints from the in-memory tier-2 (never disk), so hydrate tier-2 as a worker
    # would (peek_compressed the persisted head → mem.put); then a real cold show paints from RAM.
    cache = _cache(tmp_path)
    r.graph.tooltip_preparation.cache.install_build_cache(cache)
    sentinel = np.full(
        (cap, w, 4), 123, dtype=np.uint8
    )  # full_h == view_h == cap → no scrollbar mutates it
    sig, ck = (
        r.graph.tooltip_preparation.cache.signature(r.graph.tooltip.preparation_inputs),
        content_key(key),
    )
    cache.put(sig, ck, cap, cap, cap, sentinel)
    assert r.graph.tooltip_preparation.cache.hydrate(r.graph.tooltip.preparation_inputs, key)

    uploaded: list = []
    monkeypatch.setattr(
        r.graph.overlay, "show_bgra", lambda view, *_a, **_k: uploaded.append(np.array(view))
    )
    r.graph.tooltip.surface_state().panel_cache.clear()  # force cold
    r.graph.tooltip.show_tooltip(i)

    assert uploaded and np.array_equal(
        uploaded[0], sentinel
    )  # painted from disk, not a fresh raster
    from saitenka.app.features.tooltip.popups import Panel

    assert isinstance(
        r.graph.tooltip.surface_state().view.state, Panel
    )  # …and the real interactive panel was still built after


# --- the reusable raster-accounting oracle + the unified popup view (Phase A) --------------------


class _ScrollTallDS:
    """Inner-word / hovered-word lookup returns a VERY tall entry (full_height ≫ one screen of
    overscan), so a scroll reaches genuinely cold 1× bands — the negative control needs a real raster to
    catch. Every word gets its own headword, so distinct tokens build distinct panels."""

    dicts: ClassVar[list] = []
    freq_titles: ClassVar[list] = []
    pitch_titles: ClassVar[list] = []

    def entry_for(self, tok, inflected=None, *, extra_terms=()):  # noqa: ARG002  # protocol shape
        para = "とても長い定義の本文がここに縦へ縦へと伸びていく段落" * 6
        return Entry(
            headword=[tok.surface],
            reading=getattr(tok, "reading", "") or tok.surface,
            defs=[Definition(f"辞書{i}", [para]) for i in range(16)],
        )

    def has_term(self, *forms):  # noqa: ARG002  # protocol shape
        return False

    def rareness_rank(self, _token):  # protocol shape
        """No frequency dictionaries, so no blended rank and no pill."""
        return


def _nested_reader(*, two_words: bool = False):
    """A 4K (hi-dpi → the crisp native compose path) scan reader whose inner-word lookup returns a TALL,
    scrollable entry — the fixture the nested-popup blit/scroll/crisp tests drive. Prefetch is on so
    scroll records render-ahead; the tests decide when to drain it (the 'worker'). ``two_words`` gives
    the base and the nested view DISTINCT words → distinct panels, so warming one can't warm the other."""
    from saitenka_tokenize.japanese import Token
    from util import FakeIPC

    from saitenka.app.subtitle_render import NullRenderer
    from saitenka.app.subtitles import WordBox

    submitter = _DeferredRenderSubmitter()
    r = build_session(
        FakeIPC(),
        services=SessionServices(
            dictionaries=_ScrollTallDS(),
        ),
        infrastructure=SessionInfrastructure(
            tooltip_jobs=lambda jobs: replace(jobs, render_ahead=submitter),
        ),
        options=ReaderOptions(prefetch=True).with_overrides(
            scan_delay=0.0,
        ),
    )
    _RENDER_SUBMITTERS[r] = submitter
    r.graph.screen.osd = (
        3840,
        2160,
    )  # 4K → tip_scale.raster 2.0, so _blit_native takes the crisp path
    r.graph.subtitle_presentation.cue.replace_geometry(origin=(0, 0))
    r.graph.subtitle_presentation.cue.replace_tokenized(
        tokens=[Token("本命", "本命", "ほんめい", "名詞", 0, 2)]
    )
    r.graph.subtitle_presentation.cue.replace_geometry(boxes=[WordBox(0, 100, 300, 40, 40)])
    if two_words:
        r.graph.subtitle_presentation.cue.current.tokens.append(
            Token("読書", "読書", "どくしょ", "名詞", 2, 4)
        )
        r.graph.subtitle_presentation.cue.current.boxes.append(WordBox(1, 420, 300, 40, 40))
    r.graph.subtitle_presentation.renderer = NullRenderer()
    return r


def assert_no_interactive_raster(view, act) -> int:
    """The raster-accounting invariant that makes 'no tooltip raster on the interactive thread'
    enforceable, not aspirational: drive ``act`` — an interactive-thread action on popup ``view`` — and
    return how many glyph bands it rasterised SYNCHRONOUSLY on the calling thread (the ``_sync_rasters``
    delta). The contract is now 0 on EVERY view, warm or cold — every tier composes warm-only and a
    miss paints background — so a cold view is no longer the negative control. Falsifiability comes
    from `_render_band` itself under `guard_main_render`; see the test below."""
    st = view.state
    assert st is not None, "the view must have a panel to account for its rasters"
    before = st.windowed._sync_rasters
    act()
    return st.windowed._sync_rasters - before


def test_a_cold_nested_scroll_still_rasters_nothing_on_the_interactive_thread():
    # The contract that replaced the old negative control: scrolling a nested popup into its COLD tail
    # (never warmed — we don't drain the render-ahead) used to raster glyph bands on the calling
    # thread. Now it paints the cached bands over background and owes itself a re-blit, so a scroll
    # costs the interactive thread nothing however cold the destination is.
    r = _nested_reader()
    tok = r.graph.subtitle_presentation.cue.current.tokens[0]
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        tok.surface,
        nested_popup.Anchor(300.0, 2000.0, 40.0),
    )

    def scroll_to_the_cold_tail() -> None:
        for _ in range(6):  # each notch moves further past anything the show warmed
            tooltip_panel.scroll_view(
                r.graph.tooltip.tip_ports,
                r.graph.tooltip.surface_state().nest,
                r.graph.tooltip.surface_state().nest.view_h,
            )

    assert (
        assert_no_interactive_raster(r.graph.tooltip.surface_state().nest, scroll_to_the_cold_tail)
        == 0
    )
    assert r.graph.tooltip.surface_state().nest.scroll > 0, (
        "the wheel must still move the view, warm or not"
    )


def test_the_raster_oracle_can_fire():
    # Falsifiability for `assert_no_interactive_raster`: with the render-loop guard armed, a band
    # raster on this thread raises rather than quietly counting up. Without this, a 0 above could mean
    # "nothing rasters" or "nothing ran".
    from saitenka.render import banded

    r = _nested_reader()
    tok = r.graph.subtitle_presentation.cue.current.tokens[0]
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        tok.surface,
        nested_popup.Anchor(300.0, 2000.0, 40.0),
    )
    panel = r.graph.tooltip.surface_state().nest.state
    assert panel is not None
    banded.guard_main_render(on=True)
    try:
        with pytest.raises(RuntimeError, match="reached the render loop"):
            panel.windowed.viewport_bgra(4000, 200, 0)  # the rastering path, on this thread
    finally:
        banded.guard_main_render(on=False)


def test_warm_nested_scroll_upgrades_to_crisp_with_no_interactive_raster(diagnostic_trace):
    # Phase A: the nested popup finally gets render-ahead + crisp-poll. After a scroll records a warm and
    # the worker drains it, the poll tick assembles the crisp viewport from warm native bands with ZERO
    # synchronous raster on the interactive thread — the guarantee the base tooltip already had.
    r = _nested_reader()
    tok = r.graph.subtitle_presentation.cue.current.tokens[0]
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        tok.surface,
        nested_popup.Anchor(300.0, 2000.0, 40.0),
    )  # soft first paint
    tooltip_panel.scroll_view(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.surface_state().nest,
        r.graph.tooltip.surface_state().nest.view_h // 2,
    )  # soft-first + records a render-ahead
    assert r.graph.tooltip.surface_state().nest.crisp_pending
    _render_submitter(r).finish_all()

    rasters = assert_no_interactive_raster(
        r.graph.tooltip.surface_state().nest,
        lambda: tooltip_panel.apply_pending_crisp(
            r.graph.tooltip.tip_ports, r.graph.tooltip.surface_state().nest
        ),
    )
    assert rasters == 0
    assert (
        r.graph.tooltip.surface_state().nest.crisp_miss == ""
        and not r.graph.tooltip.surface_state().nest.crisp_pending
    )  # upgraded soft → crisp
    events, analysis = diagnostic_trace()
    compositions = [event["args"] for event in events if event["name"] == "tip_compose"]
    assert any(row["kind"] == "nested" and row["soft_reason"] for row in compositions)
    assert analysis["tooltip_quality"]["nested"]["crisp"] > 0
    assert analysis["tooltip_quality"]["nested"]["soft"] > 0


def test_nested_scroll_requests_render_ahead_for_the_nested_view():
    # The wiring behind the guarantee above: scrolling the nested popup records a render-ahead request
    # for the NESTED panel (not the base) so a worker can warm its next bands.
    r = _nested_reader()
    tok = r.graph.subtitle_presentation.cue.current.tokens[0]
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        tok.surface,
        nested_popup.Anchor(300.0, 2000.0, 40.0),
    )
    nest = r.graph.tooltip.surface_state().nest.state
    tooltip_panel.scroll_view(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.surface_state().nest,
        max(1, r.graph.tooltip.surface_state().nest.view_h // 3),
    )
    req = _render_submitter(r).calls[-1]["request"]
    assert req is not None and req.panel is nest  # the request targets the nested panel


def _render_ahead_scales(r, view, monkeypatch) -> list[float]:
    """Drive a flick + one worker render-ahead pass, recording every ``scale`` the panel's render_ahead
    was warmed at — the observable of #297's fix (raw bands warmed ahead, not only native)."""
    _render_submitter(r).finish_all()
    seen: list[float] = []
    st = view.state
    assert st is not None
    real = st.render_ahead

    def spy(*a, **k):
        seen.append(k.get("scale", 1.0))
        return real(*a, **k)

    monkeypatch.setattr(st, "render_ahead", spy)
    tooltip_panel.scroll_view(
        r.graph.tooltip.tip_ports, view, view.view_h
    )  # flick → records a render-ahead
    _render_submitter(r).finish_all()
    return seen


def test_render_ahead_warms_raw_bands_ahead_on_hidpi(monkeypatch):
    # #297: on a hi-dpi display the soft-first blit rasters RAW 1× bands for a region beyond the soft
    # overscan — synchronously on the flick tick. The worker must now warm the raw (scale=1.0) bands ahead
    # in ADDITION to the native ones, so a fast flick finds them cached instead of rastering on-thread.
    r = _nested_reader()
    r.graph.tooltip.select(0)
    monkeypatch.setattr(r.graph.overlay, "show_bgra", lambda *_a, **_k: None)
    r.graph.tooltip.show_tooltip(0)
    scales = _render_ahead_scales(r, r.graph.tooltip.surface_state().view, monkeypatch)
    assert r.graph.tooltip.scale().raster > 1.0  # the fixture is 4K → native scale
    assert r.graph.tooltip.scale().raster in scales  # native bands warmed ahead (unchanged)
    assert 1.0 in scales  # …and the raw bands the soft flick path reads (the fix)


def test_render_ahead_warms_raw_once_on_lodpi(monkeypatch):
    # Negative control: at scale 1.0 the native path IS the raw path, so render-ahead warms raw exactly
    # once — the fix must not add a redundant second 1.0 warm when there are no separate native bands.
    r = _nested_reader()
    r.graph.screen.osd = (1920, 1080)  # lo-dpi → tip_scale.raster 1.0
    r.graph.tooltip.select(0)
    monkeypatch.setattr(r.graph.overlay, "show_bgra", lambda *_a, **_k: None)
    r.graph.tooltip.show_tooltip(0)
    scales = _render_ahead_scales(r, r.graph.tooltip.surface_state().view, monkeypatch)
    assert r.graph.tooltip.scale().raster == 1.0
    assert scales == [1.0]  # exactly one raw warm, no duplicate


def test_soft_nested_paint_upgrades_the_nested_view_not_the_base(monkeypatch):
    # Regression (the bug Phase A closes): _blit_native wrote a SINGLE shared crisp flag, so a nested
    # soft paint flipped the BASE's crisp_pending — apply_pending_crisp then re-blit the base and cleared
    # it, and the nested popup NEVER upgraded to crisp. Per-view flags fix it: each popup owns its own.
    r = _nested_reader(two_words=True)  # distinct base/nested words → distinct panels
    r.graph.tooltip.select(0)
    r.graph.tooltip.show_tooltip(0)  # base tooltip up, cold → its own crisp_pending
    assert r.graph.tooltip.surface_state().view.crisp_pending
    tok = r.graph.subtitle_presentation.cue.current.tokens[
        1
    ]  # nested on a DIFFERENT word, so warming it can't warm the base
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        tok.surface,
        nested_popup.Anchor(300.0, 2000.0, 40.0),
    )  # nested soft paint
    assert r.graph.tooltip.surface_state().nest.crisp_pending  # nested has its OWN pending flag…
    assert r.graph.tooltip.surface_state().view.crisp_pending  # …and did NOT clobber the base's

    nest = r.graph.tooltip.surface_state().nest.state
    assert nest is not None
    vh = min(r.graph.tooltip.surface_state().nest.view_h, nest.full_height)
    y0 = max(0, min(r.graph.tooltip.surface_state().nest.scroll, max(0, nest.full_height - vh)))
    nest.viewport(
        y0, vh, overscan=vh, scale=r.graph.tooltip.scale().raster
    )  # worker warms ONLY the nested native

    uploads: list = []
    monkeypatch.setattr(
        r.graph.overlay, "show_bgra", lambda _v, *_a, oid=None, **_k: uploads.append(oid)
    )
    tooltip_panel.apply_pending_crisp(
        r.graph.tooltip.tip_ports, r.graph.tooltip.surface_state().view
    )  # base native still cold → no-op, base not re-blit
    tooltip_panel.apply_pending_crisp(
        r.graph.tooltip.tip_ports, r.graph.tooltip.surface_state().nest
    )  # nested native warm → upgrades the NESTED to crisp

    assert (
        not r.graph.tooltip.surface_state().nest.crisp_pending
        and r.graph.tooltip.surface_state().nest.crisp_miss == ""
    )  # nested is crisp now
    assert (
        r.graph.tooltip.surface_state().view.crisp_pending
    )  # base still pending (untouched by the nested upgrade)
    assert uploads == [
        OverlayId.NESTED
    ]  # ONLY the nested re-blit; the base was not spuriously redrawn


def test_popular_terms_ranks_by_frequency_dedupes_and_caps(tmp_path):
    # The prewarm population is the top-N by freq rank, most-popular first, de-duped across freq dicts —
    # NOT the whole term dump. A term in two freq dicts takes its best (lowest) rank.
    import dicthelp

    from saitenka.app.prewarm import _popular_terms

    def _zip(name, rows):
        return dicthelp.meta_zip(
            tmp_path / f"{name}.zip",
            name,
            "freq",
            [[term, {"reading": reading, "frequency": rank}] for term, reading, rank in rows],
        )

    ds = dicthelp.load_set(
        freq_zips=[
            _zip("A", [("見る", "みる", 5), ("手", "て", 1), ("鬱", "うつ", 900)]),
            _zip("B", [("手", "て", 3), ("気", "き", 2)]),  # 手 also here, worse rank
        ]
    )
    # rank 1,2,5 — 鬱(900) dropped by the cap
    assert _popular_terms(ds, limit=3) == [("手", "て"), ("気", "き"), ("見る", "みる")]


def test_popular_terms_is_empty_without_a_frequency_dictionary():
    """`limit <= 0` means "every ranked term", so an unguarded empty set would ask for the whole
    corpus of a database that has no ranks in it."""
    import dicthelp

    from saitenka.app.prewarm import _popular_terms

    assert _popular_terms(dicthelp.load_set(), limit=0) == []


def test_content_key_is_stable_and_distinguishing():
    k1 = content_key(("見る", "見る", "みる", "見る", 384, True, False, (), ()))
    k2 = content_key(("見る", "見る", "みる", "見る", 384, True, True, (), ()))
    assert k1 == content_key(("見る", "見る", "みる", "見る", 384, True, False, (), ()))
    assert k1 != k2  # mined flag flips the ⊕→✓ header pixels → a distinct key


# --- pure reads + compressed round-trip ---------------------------------------------------------


def test_reads_never_write_back(tmp_path):
    # The worker's compressed disk read is pure (no LRU used_seq bump).
    import sqlite3

    cache = _cache(tmp_path)
    cache.put(SIG, "k", 260, 260, 4000, _view())

    def used_seq() -> int:
        conn = sqlite3.connect(cache.path)
        try:
            return conn.execute("SELECT used_seq FROM heads WHERE content_key='k'").fetchone()[0]
        finally:
            conn.close()

    before = used_seq()
    cache.peek_compressed(SIG, "k")
    assert used_seq() == before  # no read bumped recency


def test_peek_compressed_round_trips_and_misses_when_absent(tmp_path):
    cache = _cache(tmp_path)
    arr = _view(fill=5)
    cache.put(SIG, "k", 260, 260, 4000, arr)
    cv = cache.peek_compressed(SIG, "k")
    assert cv is not None and cv.view_h == 260 and cv.overscan == 260 and cv.full_h == 4000
    assert 0 < cv.nbytes < arr.nbytes  # stored compressed
    assert np.array_equal(cv.inflate().array, arr)  # inflates byte-identical
    assert cache.peek_compressed(SIG, "absent") is None


# --- tier-2 in-memory compressed head cache -----------------------------------------------------


def _cv(nbytes: int, fill: int = 1):
    from saitenka.app.render_cache import CompressedView

    return CompressedView(260, 260, 4000, 1, nbytes, bytes([fill]) * nbytes)


def test_compressed_head_cache_evicts_oldest_by_bytes():
    from saitenka.app.render_cache import CompressedHeadCache

    c = CompressedHeadCache(max_bytes=250)
    c.put("a", _cv(100))
    c.put("b", _cv(100))
    assert len(c) == 2 and c.nbytes == 200
    c.put("c", _cv(100))  # 300 > 250 → drop the oldest ('a')
    assert c.get("a") is None
    assert c.get("b") is not None and c.get("c") is not None
    assert c.nbytes == 200


def test_compressed_head_cache_get_bumps_ram_recency():
    # tier-2 IS recency-aware (an in-RAM move_to_end — cheap, no IO), unlike the disk store's
    # insertion-order eviction. A recently-read entry survives the next eviction.
    from saitenka.app.render_cache import CompressedHeadCache

    c = CompressedHeadCache(max_bytes=250)
    c.put("a", _cv(100))
    c.put("b", _cv(100))
    c.get("a")  # bump 'a' → 'b' is now the LRU victim
    c.put("c", _cv(100))
    assert c.get("b") is None
    assert c.get("a") is not None and c.get("c") is not None


# --- worker disk→tier-2 hydration + tier-3 poll-deferred render ----------------------------------


def _tall_reader(tmp_path, monkeypatch, ipc=None, *, tooltip_inline: bool = False):
    from util import FakeIPC

    from saitenka.app.config import TooltipOptions

    monkeypatch.setenv("SAITENKA_CACHE_DIR", str(tmp_path))
    engaged_slot = _SwitchableSubmitter()
    metadata_slot = _SwitchableSubmitter()

    def runtime_jobs(jobs):
        if tooltip_inline:
            return replace(jobs, metadata=None, engaged=None)
        return replace(jobs, engaged=engaged_slot, metadata=metadata_slot)

    r = build_session(
        ipc or FakeIPC(),
        services=SessionServices(
            dictionaries=_TallDS(),
        ),
        infrastructure=SessionInfrastructure(
            tooltip_jobs=runtime_jobs,
        ),
        options=ReaderOptions(tooltip=TooltipOptions(render_cache=True)),
    )
    _ENGAGED_SLOTS[r] = engaged_slot
    _METADATA_SLOTS[r] = metadata_slot
    r.graph.screen.osd = (1920, 1080)
    r.graph.cue.set_subtitle("本命を読む")
    r.graph.tooltip_preparation.cache.set_min_height(0)
    cache = _cache(tmp_path)
    r.graph.tooltip_preparation.cache.install_build_cache(cache)
    return r, cache


def test_preloop_demo_hover_is_ready_with_a_real_runtime_gateway(tmp_path, monkeypatch):
    from util import FakeIPC, session_gateway

    ipc = FakeIPC()
    gateway = session_gateway(ipc)
    r, _cache_obj = _tall_reader(tmp_path, monkeypatch, ipc, tooltip_inline=True)
    i, _tok, _inflected, _mined = _first_content(r)
    r.graph.tooltip.surface_state().panel_cache.clear()
    try:
        r.graph.tooltip.prepare_hover_blocking(i)
        assert r.graph.tooltip.surface_state().view.state is not None
    finally:
        r.close()
        gateway.close()


def _first_content(r):
    i = next(
        i for i, t in enumerate(r.graph.subtitle_presentation.cue.current.tokens) if t.is_content
    )
    tok = r.graph.subtitle_presentation.cue.current.tokens[i]
    return (
        i,
        tok,
        r.graph.tooltip.inflected_surface(i),
        r.graph.tooltip.is_mined(tok),
    )


def test_worker_seed_head_hydrates_tier2_from_disk_no_raster(tmp_path, monkeypatch):
    # The worker seeds an evicted-then-rebuilt panel's first view from disk (inflate off the main
    # thread) and mirrors it into tier-2 — so the main-thread read then hits RAM, never SQLite.
    r, cache = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, mined = _first_content(r)
    cap = r.graph.tooltip.scale().cap
    key = r.graph.tooltip.panel_key(tok, inflected, mined=mined)
    st = r.graph.tooltip.panel_for(tok, inflected, min_h=cap, mined=mined)
    r.graph.tooltip_preparation.cache.precompose_head(
        r.graph.tooltip.preparation_inputs,
        st,
        key,
        cap=cap,
        protected=True,
    )
    assert cache.stats()[0] == 1  # persisted to disk
    view_h = min(st.full_height, cap)
    expected = st.viewport(0, view_h, overscan=view_h)

    r.graph.tooltip.surface_state().panel_cache.clear()  # simulate the in-memory panel evicted
    fresh = r.graph.tooltip.panel_for(tok, inflected, min_h=cap, mined=mined)
    assert fresh.windowed.first_view is None  # cold rebuild
    assert r.graph.tooltip_preparation.cache.worker_seed_head(
        r.graph.tooltip.preparation_inputs,
        fresh,
        key,
        cap=cap,
    )
    assert fresh.windowed.first_view is not None  # seeded from disk on the worker
    actual = fresh.viewport(0, view_h, overscan=view_h)
    assert fresh.last_frame_rasters == 0
    assert np.array_equal(actual, expected)
    assert r.graph.tooltip_preparation.cache.memory_entries == 1
    assert (
        r.graph.tooltip_preparation.cache.peek(
            r.graph.tooltip.preparation_inputs,
            r.graph.tooltip.panel_key(tok, inflected, mined=mined),
        )
        is not None
    )  # main hits RAM


@pytest.mark.parametrize("mismatch", ["view_h", "overscan"])
def test_worker_seed_head_rejects_incompatible_disk_geometry(tmp_path, monkeypatch, mismatch):
    r, cache = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, mined = _first_content(r)
    cap = r.graph.tooltip.scale().cap
    panel = r.graph.tooltip.panel_for(tok, inflected, min_h=cap, mined=mined)
    view_h = min(panel.full_height, cap)
    stored_view_h = view_h + (mismatch == "view_h")
    stored_overscan = view_h + (mismatch == "overscan")
    key = r.graph.tooltip.panel_key(tok, inflected, mined=mined)
    signature = r.graph.tooltip_preparation.cache.signature(r.graph.tooltip.preparation_inputs)
    cache.put(
        signature,
        content_key(key),
        stored_view_h,
        stored_overscan,
        panel.full_height,
        np.zeros((view_h, r.graph.tooltip.scale().width, 4), dtype=np.uint8),
    )

    assert not r.graph.tooltip_preparation.cache.worker_seed_head(
        r.graph.tooltip.preparation_inputs,
        panel,
        key,
        cap=cap,
    )
    assert panel.windowed.first_view is None


def test_cold_miss_defers_showing_nothing_and_enqueues(tmp_path, monkeypatch):
    # A cold miss (empty tier-2 + disk) must NOT build/raster on the main thread: no tooltip is shown,
    # and a top-priority worker compose is enqueued instead.
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    i, _tok, _inflected, _mined = _first_content(r)
    r.graph.tooltip.surface_state().panel_cache.clear()  # ensure cold
    tooltip.show_tooltip(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        i,
    )
    assert r.graph.tooltip.surface_state().view.state is None  # nothing shown — deferred
    assert submitter.calls  # handed to the runtime actor


def test_engaged_render_composes_then_completion_shows_warm(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip, tooltip_panel

    r, cache = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    i, tok, inflected, mined = _first_content(r)
    key = tooltip_panel.panel_key(
        r.graph.tooltip.panel_ports,
        tok,
        inflected,
        mined=mined,
        phrase=r.graph.tooltip.observation().metadata.terms,
    )

    # Cold hover defers → worker composes (panel cache + tier-2 + disk all warmed).
    r.graph.tooltip.surface_state().panel_cache.clear()
    tooltip.show_tooltip(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        i,
    )
    assert r.graph.tooltip.surface_state().view.state is None and submitter.calls
    r.graph.tooltip.select(i)
    submitter.finish()
    assert cache.stats()[0] == 1 and r.graph.tooltip_preparation.cache.memory_entries == 1

    # Still hovering the same word → completion shows the now-warm tooltip.
    assert r.graph.tooltip.surface_state().view.state is not None  # shown
    assert tuple(r.graph.tooltip.surface_state().view.key) == tuple(key)


def test_engaged_render_failure_emits_a_terminal_tooltip_outcome(tmp_path, monkeypatch):
    import contextlib

    from saitenka import otel_metrics
    from saitenka.app.features.tooltip import tooltip_panel

    r, _cache = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, mined = _first_content(r)
    key = tooltip_panel.panel_key(r.graph.tooltip.panel_ports, tok, inflected, mined=mined)
    spans = []

    @contextlib.contextmanager
    def traced(name, **attrs):
        spans.append((name, attrs))
        yield None

    monkeypatch.setattr(otel_metrics, "traced", traced)
    submitter = _enable_engaged(r)
    r.graph.tooltip.surface_state().view.job_id = r.graph.tooltip.surface_state().jobs.begin(
        "tooltip"
    )
    assert r.graph.tooltip.request_engaged_tooltip(
        tooltip_engaged.HoverRequest(
            tok,
            inflected,
            mined,
            tuple(key),
            r.graph.tooltip.scale().cap,
            job_id=r.graph.tooltip.surface_state().view.job_id,
        )
    )
    submitter.finish(outcome=EffectOutcome.FAILED, run=False)

    assert spans[-1][0] == "tooltip_request"
    assert spans[-1][1]["outcome"] == "failed"


def test_engaged_render_capability_change_does_not_strand_hover(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip, tooltip_panel

    r, _cache = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    i, tok, inflected, mined = _first_content(r)
    old_key = tooltip_panel.panel_key(r.graph.tooltip.panel_ports, tok, inflected, mined=mined)
    r.graph.tooltip.surface_state().view.job_id = r.graph.tooltip.surface_state().jobs.begin(
        "tooltip"
    )
    assert r.graph.tooltip.request_engaged_tooltip(
        tooltip_engaged.HoverRequest(
            tok,
            inflected,
            mined,
            tuple(old_key),
            r.graph.tooltip.scale().cap,
            job_id=r.graph.tooltip.surface_state().view.job_id,
        )
    )

    assert r.graph.tts_capability is not None
    r.graph.tts_capability._publish(0, available=True)
    r.graph.tooltip.select(i)
    monkeypatch.setattr(tooltip, "_paint_from_cache", lambda *_args: False)
    submitter.finish()

    assert r.graph.tooltip.surface_state().view.state is not None or submitter.calls
    if submitter.calls:
        queued = submitter.calls[-1]["request"].request
        assert isinstance(queued, tooltip_engaged.HoverRequest)
        assert tuple(queued.key) != tuple(old_key)


def test_engaged_result_discarded_when_word_changed(tmp_path, monkeypatch):
    # Key guard (the analysis-overlay pattern): a composed head for a word the user left is dropped — no
    # tooltip flashes for the wrong word. (tier-2/disk stay warm for a later re-hover.)
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    r.graph.tooltip.retire_selection()
    r.graph.tooltip.surface_state().view.state = None  # not hovering that word anymore
    tooltip.apply_engaged_hover(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        tooltip_engaged.HoverReady(("old",), nested=False, tail="", job_id=None),
        lookup=r.graph.tooltip.word_lookup,
    )
    assert r.graph.tooltip.surface_state().view.state is None  # nothing shown


def test_engaged_result_cannot_drive_a_new_hover_job(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    i, _tok, _inflected, _mined = _first_content(r)
    old_job = r.graph.tooltip.surface_state().jobs.begin("tooltip")
    r.graph.tooltip.select(i)
    r.graph.tooltip.surface_state().view.job_id = r.graph.tooltip.surface_state().jobs.begin(
        "tooltip"
    )

    tooltip.apply_engaged_hover(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        tooltip_engaged.HoverReady(("old",), nested=False, tail="", job_id=old_job),
        lookup=r.graph.tooltip.word_lookup,
    )

    assert r.graph.tooltip.surface_state().view.state is None


# --- nested scan popup: the same tier-3 off-thread treatment (PR A) ------------------------------


def test_nested_cold_miss_defers_and_enqueues_nested(tmp_path, monkeypatch):
    # A cold inner word (scan-hover) with a worker running defers: the getmask2 raster goes off the main
    # thread, no nested popup is shown yet, and a NESTED engaged request is queued.
    from saitenka.app.features.tooltip import nested_popup

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    _i, tok, inflected, _mined = _first_content(r)
    (
        r.graph.tooltip.surface_state().view.xy,
        r.graph.tooltip.surface_state().view.scroll,
    ) = (0, 0), 0
    r.graph.tooltip.surface_state().panel_cache.clear()
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        inflected,
        nested_popup.Anchor(5, 300, 20),
        defer=True,
    )
    assert r.graph.tooltip.surface_state().nest.state is None  # nothing shown — deferred
    request = submitter.calls[-1]["request"].request
    assert isinstance(request, tooltip_engaged.HoverRequest) and request.nested


def test_nested_no_worker_opens_synchronously(tmp_path, monkeypatch):
    # defer=True but no worker to service it → the nested popup builds synchronously (never a dead defer
    # that shows nothing forever).
    from saitenka.app.features.tooltip import nested_popup

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, _mined = _first_content(r)
    (
        r.graph.tooltip.surface_state().view.xy,
        r.graph.tooltip.surface_state().view.scroll,
    ) = (0, 0), 0
    r.graph.tooltip.surface_state().panel_cache.clear()
    nested_popup.open_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        tok,
        inflected,
        nested_popup.Anchor(5, 300, 20),
        defer=True,
    )
    assert r.graph.tooltip.surface_state().nest.state is not None  # shown synchronously


def test_engaged_nested_composes_warms_bands_without_disk(tmp_path, monkeypatch):
    # The nested worker compose WARMS the nested-cap viewport bands (so the re-show has no synchronous
    # raster) but does NOT persist to disk — the nested viewport is nested-cap-shaped, not the base head
    # the render-cache keys share, so a write would collide.
    from saitenka.app.features.tooltip import tooltip_panel

    r, cache = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    _i, tok, inflected, mined = _first_content(r)
    key = tooltip_panel.panel_key(r.graph.tooltip.panel_ports, tok, inflected, mined=mined)

    r.graph.tooltip.surface_state().panel_cache.clear()
    assert r.graph.tooltip.request_engaged_tooltip(
        tooltip_engaged.HoverRequest(
            tok,
            inflected,
            mined,
            tuple(key),
            r.graph.tooltip.scale().cap,
            nested=True,
            tail=tok.surface,
        )
    )
    submitter.finish()
    assert cache.stats()[0] == 0  # nested never persisted to disk
    st = r.graph.tooltip.surface_state().panel_cache.get(key)  # panel warmed into the cache
    assert st is not None
    vh = min(
        st.full_height,
        r.graph.tooltip.cap_for(r.graph.tooltip.visual.nested_height_fraction),
    )
    st.viewport(0, vh, overscan=vh)
    assert (
        st.last_frame_rasters == 0
    )  # bands were rastered off the main thread — the re-show is warm


def test_engaged_nested_drain_reopens_warm(tmp_path, monkeypatch):
    # End-to-end: a cold scan-hover defers → the worker composes → the tick re-derives the anchor from the
    # scan cell and re-opens the now-warm nested popup (a cache hit, no cold raster).
    import threading
    import time
    from types import SimpleNamespace

    from saitenka.app.features.tooltip import hover_metadata, nested_popup, tooltip
    from saitenka.runtime import EffectFinished, EffectId, EffectOutcome, Owner

    r, cache = _tall_reader(tmp_path, monkeypatch)

    def submit_metadata(**kwargs):
        result = hover_metadata.run_metadata(kwargs["request"], threading.Event())
        kwargs["on_finished"](
            EffectFinished(
                EffectId(1),
                Owner.INTERACTION,
                kwargs["identity"],
                EffectOutcome.SUCCEEDED,
                result=result,
            )
        )
        return True

    _METADATA_SLOTS[r].target = submit_metadata
    submitter = _enable_engaged(r)
    _i, tok, _inflected, _mined = _first_content(r)
    (
        r.graph.tooltip.surface_state().view.xy,
        r.graph.tooltip.surface_state().view.scroll,
    ) = (0, 0), 0
    sb = SimpleNamespace(text=tok.surface, x=10, y=10, h=20, subtitle=False)
    # Both lookup sites: the metadata completion re-derives through `nested_popup`, the composed
    # head through `tooltip`.
    for module in (tooltip, nested_popup):
        monkeypatch.setattr(module, "visible_scan_hit", lambda _tip, _scale, _mx, _my, **_kw: sb)

    r.graph.tooltip.surface_state().panel_cache.clear()
    nested_popup.show_nested(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.word_lookup,
        sb,
    )  # cold → defer (same phrase the worker will build under)
    deadline = time.monotonic() + 1
    while not submitter.calls and time.monotonic() < deadline:
        time.sleep(0.001)
    assert r.graph.tooltip.surface_state().nest.state is None and submitter.calls
    submitter.finish()
    assert r.graph.tooltip.surface_state().nest.state is not None  # nested popup now shown
    assert cache.stats()[0] == 0  # still never persisted


def test_mined_generation_change_requeues_current_hover_metadata(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip.hover_metadata import HoverMetadata

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    index, _tok, _inflected, _mined = _first_content(r)
    requests = []
    monkeypatch.setattr(r.graph.tooltip, "request_interaction_metadata", requests.append)
    r.graph.tooltip.select(index)
    r.graph.tooltip.surface_state().view.job_id = r.graph.tooltip.surface_state().jobs.begin(
        "tooltip"
    )
    tooltip._request_hover_metadata(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.word_lookup,
        r.graph.tooltip.hover_inputs,
        index,
    )
    original = requests[-1]
    r.graph.mining.record_mined_expression("__newly-mined__")
    tooltip.apply_hover_metadata(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.word_lookup,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        HoverMetadata(
            original.key,
            phrase_terms=(),
            phrase_span=None,
            mined=False,
            group_mined=(),
        ),
    )

    assert requests[-1].key.mined_generation == r.graph.mining.index_snapshot().generation
    assert requests[-1].key.job_id == r.graph.tooltip.surface_state().view.job_id


def test_engaged_nested_dropped_when_cursor_left(tmp_path, monkeypatch):
    # A composed nested head whose inner word the cursor has left is dropped — no stale nested flash. With
    # no base tooltip up, scan_hit finds nothing, so the guard drops it cleanly.
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    (
        r.graph.tooltip.surface_state().view.state,
        r.graph.tooltip.surface_state().view.rect,
    ) = None, None
    tooltip.apply_engaged_hover(
        r.graph.tooltip.tip_ports,
        r.graph.tooltip.panel_ports,
        r.graph.tooltip.hover_inputs,
        r.graph.tooltip.show_actions,
        tooltip_engaged.HoverReady(("k",), nested=True, tail="本", job_id=None),
        lookup=r.graph.tooltip.word_lookup,
    )
    assert r.graph.tooltip.surface_state().nest.state is None


# --- clicked cross-reference navigation: off the main thread too (tier-3) ------------------------


def _base_tip_up(r):
    _i, tok, inflected, mined = _first_content(r)
    r.graph.tooltip.surface_state().view.state = r.graph.tooltip.panel_for(
        tok, inflected, min_h=r.graph.tooltip.scale().cap, mined=mined
    )
    return tok


def test_clicked_nav_defers_when_worker_running(tmp_path, monkeypatch):
    # A clicked cross-ref with a worker running enqueues an off-thread nav (build+raster off the click
    # tick) and does NOT swap synchronously — no getmask2 on the tick.
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    tooltip.navigate_tip(r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface)
    request = submitter.calls[-1]["request"].request
    assert isinstance(request, tooltip_engaged.NavigateRequest) and request.query == tok.surface
    assert r.graph.tooltip.observation().navigation_depth == 0  # nothing pushed / swapped yet


def test_clicked_nav_no_worker_navigates_synchronously(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    tok = _base_tip_up(r)
    tooltip.navigate_tip(r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface)
    assert (
        r.graph.tooltip.observation().navigation_depth == 1
    )  # synchronous swap pushed the previous view


@pytest.mark.parametrize("reimport", [False, True])
def test_engaged_nav_composes_then_swaps_from_warm_bands(tmp_path, monkeypatch, reimport):
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    old = r.graph.tooltip.surface_state().view.state
    tooltip.navigate_tip(
        r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface
    )  # defer
    if reimport:
        monkeypatch.setattr(_TallDS, "revision", "replacement", raising=False)
        submitter.finish()
        assert r.graph.tooltip.surface_state().view.state is old
        assert submitter.calls[0]["request"].request.dictionary_revision == "replacement"
    submitter.finish()
    assert (
        r.graph.tooltip.surface_state().view.state is not None
        and r.graph.tooltip.surface_state().view.state is not old
    )  # navigated panel installed
    assert r.graph.tooltip.observation().navigation_depth == 1  # previous view pushed for Esc/back
    assert r.graph.tooltip.surface_state().view.key is None  # a navigated view is keyless


def test_engaged_nav_worker_failure_uses_current_origin_sync_fallback(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    old = r.graph.tooltip.surface_state().view.state

    tooltip.navigate_tip(r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface)
    submitter.finish(outcome=EffectOutcome.FAILED, run=False)

    assert (
        r.graph.tooltip.surface_state().view.state is not None
        and r.graph.tooltip.surface_state().view.state is not old
    )
    assert r.graph.tooltip.observation().navigation_depth == 1


def test_rejected_new_generation_uses_its_own_sync_fallback(tmp_path, monkeypatch):
    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    old = r.graph.tooltip.surface_state().view.state
    assert r.graph.tooltip.request_engaged_tooltip(
        tooltip_engaged.HoverRequest(
            tok, tok.surface, mined=False, key=("old",), cap=r.graph.tooltip.scale().cap
        )
    )
    r.graph.tooltip_preparation.cancel()
    r.graph.tooltip.cancel_current_work()
    assert r.graph.tooltip.request_engaged_tooltip(
        tooltip_engaged.NavigateRequest(tok.surface, id(old))
    )
    submitter.reject_next = True

    submitter.finish(outcome=EffectOutcome.FAILED, run=False)

    assert (
        r.graph.tooltip.surface_state().view.state is not None
        and r.graph.tooltip.surface_state().view.state is not old
    )
    assert r.graph.tooltip.observation().navigation_depth == 1


def test_engaged_nav_dropped_when_tooltip_changed(tmp_path, monkeypatch):
    # origin guard: if the base tooltip changed (a word switch) in the defer window, the composed nav is
    # dropped — never hijacks the new tooltip into the clicked target.
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    tooltip.navigate_tip(r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface)
    call = submitter.calls.pop(0)
    result = submitter.run(call["request"])
    # A word switch in the defer window → a genuinely different panel object under _tip_state.
    j = next(
        k
        for k, t in enumerate(r.graph.subtitle_presentation.cue.current.tokens)
        if t.is_content and t.surface != tok.surface
    )
    r.graph.tooltip.surface_state().view.state = r.graph.tooltip.panel_for(
        r.graph.subtitle_presentation.cue.current.tokens[j],
        r.graph.tooltip.inflected_surface(j),
        min_h=r.graph.tooltip.scale().cap,
        mined=False,
    )
    call["on_finished"](
        EffectFinished(
            EffectId(1), call["owner"], call["identity"], EffectOutcome.SUCCEEDED, result=result
        )
    )
    assert r.graph.tooltip.observation().navigation_depth == 0  # not swapped — origin mismatch


def test_stale_engaged_nav_failure_skips_sync_rebuild(tmp_path, monkeypatch):
    from saitenka.app.features.tooltip import tooltip

    r, _cache_obj = _tall_reader(tmp_path, monkeypatch)
    submitter = _enable_engaged(r)
    tok = _base_tip_up(r)
    tooltip.navigate_tip(r.graph.tooltip.tip_ports, r.graph.tooltip.panel_ports, tok.surface)
    j = next(
        k
        for k, t in enumerate(r.graph.subtitle_presentation.cue.current.tokens)
        if t.is_content and t.surface != tok.surface
    )
    r.graph.tooltip.surface_state().view.state = r.graph.tooltip.panel_for(
        r.graph.subtitle_presentation.cue.current.tokens[j],
        r.graph.tooltip.inflected_surface(j),
        min_h=r.graph.tooltip.scale().cap,
        mined=False,
    )
    rebuilt = []
    monkeypatch.setattr(r.graph.tooltip, "navigated_panel", lambda query: rebuilt.append(query))

    submitter.finish(outcome=EffectOutcome.FAILED, run=False)

    assert rebuilt == [] and r.graph.tooltip.observation().navigation_depth == 0


def test_the_panel_cache_evicts_the_least_recently_used_entry_at_the_cap():
    """First-writer-wins with an LRU cap, checkable without a session. A cache that evicted the
    newest entry would thrash exactly the panel the user is looking at."""
    import threading

    from saitenka.app.features.tooltip.popups import PanelCache

    cache = PanelCache(3, threading.Lock())
    for key in ("a", "b", "c"):
        cache.setdefault(key, f"panel-{key}")
    cache.setdefault("a", "panel-a")  # touch: 'a' is now newest

    cache.setdefault("d", "panel-d")

    assert "b" not in cache  # the least recently used went, not the oldest inserted
    assert all(k in cache for k in ("a", "c", "d")) and len(cache) == 3


def test_a_second_writer_for_the_same_key_loses_to_the_first():
    """Two workers racing to build the same panel produce equivalent results, so the winner's is
    kept — returning the loser's would hand back an object the cache does not hold."""
    import threading

    from saitenka.app.features.tooltip.popups import PanelCache

    cache = PanelCache(8, threading.Lock())
    first = cache.setdefault("k", "winner")
    second = cache.setdefault("k", "loser")

    assert first == second == "winner"
    assert cache.get("k") == "winner"


def test_clear_refuses_a_panel_whose_build_started_in_the_previous_generation():
    """A dependency swap can clear while an old-profile panel is still being built."""
    from saitenka.app.features.tooltip.popups import PanelCache

    cache = PanelCache(8, threading.Lock())
    started = threading.Event()
    release = threading.Event()
    returned: list[str] = []

    def build_old() -> str:
        started.set()
        assert release.wait(1)
        return "old-profile"

    worker = threading.Thread(
        target=lambda: returned.append(cache.get_or_build("same-token", build_old))
    )
    worker.start()
    assert started.wait(1)

    cache.clear()
    release.set()
    worker.join(1)

    assert not worker.is_alive()
    assert returned == ["old-profile"]
    assert cache.get("same-token") is None
    assert cache.get_or_build("same-token", lambda: "new-profile") == "new-profile"


@pytest.mark.parametrize("phrase_first", [False, True])
def test_engaged_preparation_keeps_bare_and_phrase_heads_distinct(
    tmp_path, monkeypatch, phrase_first
):
    def entry_for(_dictionary, tok, inflected=None, *, extra_terms=()):  # noqa: ARG001 -- dictionary protocol
        title = extra_terms[0] if extra_terms else tok.surface
        return Entry(
            headword=[title], reading=tok.reading, defs=[Definition("辞典", [title * 800])]
        )

    monkeypatch.setattr(_TallDS, "entry_for", entry_for)
    r, cache = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, mined = _first_content(r)
    cap = r.graph.tooltip.scale().cap
    panels = r.graph.tooltip.panel_ports
    phrases = [("本命馬",), ()] if phrase_first else [(), ("本命馬",)]
    for phrase in phrases:
        key = tooltip_panel.panel_key(panels, tok, inflected, mined=mined, phrase=phrase)
        r.graph.tooltip_preparation.prepare_engaged(
            tooltip_engaged.HoverRequest(tok, inflected, mined, key, cap, phrase, panels=panels),
            lambda: False,
        )
        stored = r.graph.tooltip_preparation.cache.peek(r.graph.tooltip.preparation_inputs, key)
        reference = tooltip_panel.panel_for(
            replace(panels, cache=type(panels.cache)(4, threading.Lock())),
            tok,
            inflected,
            min_h=cap,
            mined=mined,
            extra_terms=phrase,
        )
        assert stored is not None
        assert np.array_equal(stored.array, reference.viewport(0, stored.view_h, stored.overscan))
    assert cache.stats()[0] == 2


@pytest.mark.parametrize("bad_payload", [b"invalid zlib", b"x\x9cc\x00\x00\x00\x01\x00\x01"])
def test_corrupt_persistent_head_falls_back_and_can_be_repaired(tmp_path, monkeypatch, bad_payload):
    import sqlite3

    r, cache = _tall_reader(tmp_path, monkeypatch)
    _i, tok, inflected, mined = _first_content(r)
    cap = r.graph.tooltip.scale().cap
    key = r.graph.tooltip.panel_key(tok, inflected, mined=mined)
    inputs = r.graph.tooltip.preparation_inputs
    preparation = r.graph.tooltip_preparation.cache
    panel = r.graph.tooltip.panel_for(tok, inflected, min_h=cap, mined=mined)
    preparation.precompose_head(inputs, panel, key, cap=cap)
    with sqlite3.connect(cache.path) as conn:
        conn.execute("UPDATE heads SET blob = ?", (bad_payload,))
    assert preparation.hydrate(inputs, key)
    assert preparation.peek(inputs, key) is None
    r.graph.tooltip.surface_state().panel_cache.clear()
    fresh = r.graph.tooltip.panel_for(tok, inflected, min_h=cap, mined=mined)

    assert not preparation.worker_seed_head(inputs, fresh, key, cap=cap)

    preparation.precompose_head(inputs, fresh, key, cap=cap)
    assert preparation.hydrate(inputs, key)
    loaded = preparation.peek(inputs, key)
    assert loaded is not None
    assert np.array_equal(loaded.array, fresh.viewport(0, loaded.view_h, loaded.overscan))


@pytest.mark.parametrize("operation", ["owner-seed", "worker-seed", "write"])
def test_replacement_during_preparation_retires_old_key(tmp_path, make_session, operation):
    import dicthelp
    from saitenka_tokenize.japanese import Token
    from util import FakeIPC

    from saitenka.app.config import TooltipOptions

    path = tmp_path / "d.zip"

    def load(gloss):
        return dicthelp.load_set([dicthelp.term_zip(path, "D", [["猫", "ねこ", [gloss] * 60]])])

    ds = load("old")
    session = make_session(
        FakeIPC(),
        services=SessionServices(dictionaries=ds),
        options=ReaderOptions(tooltip=TooltipOptions(render_cache=True)),
    )
    graph = session.graph
    graph.screen.osd = (1920, 1080)
    tip = graph.tooltip
    tok = Token("猫", "猫", "ねこ", "名詞", 0, 1)
    key = tip.panel_key(tok, "猫")
    prep = graph.tooltip_preparation.cache
    prep.install_build_cache(_cache(tmp_path))
    prep.set_min_height(0)
    inputs = tip.preparation_inputs
    cap = tip.scale().cap
    if operation != "write":
        old = tip.panel_for(tok, "猫", min_h=cap, mined=False)
        prep.precompose_head(inputs, old, key, cap=cap)
        assert prep.hydrate(inputs, key)
    load("new")
    fresh = tip.panel_for(tok, "猫", min_h=cap, mined=False)

    if operation == "owner-seed":
        assert not prep.seed_precomposed(inputs, fresh, key, cap)
    elif operation == "worker-seed":
        assert not prep.worker_seed_head(inputs, fresh, key, cap=cap)
    else:
        prep.precompose_head(inputs, fresh, key, cap=cap)
        assert not prep.hydrate(inputs, key)
