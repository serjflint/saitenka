"""Prefetch lookahead: WARM the next cues' words while the current line plays, and the cache-size /
RSS gauges the telemetry interval sampler reports."""

import threading
from dataclasses import replace

import pytest
import util
from saitenka_subtitles import CueIndex, parse_srt
from saitenka_tokenize.japanese import Token
from saitenka_wordstate import TokenVerdict
from saitenka_wordstate.known import KnownWords
from session_builder import build_session

from saitenka.app.config import PerfOptions, ReaderOptions
from saitenka.app.features.tooltip import prefetch
from saitenka.app.scoring import TokenStyle
from saitenka.app.session.factory import SessionServices
from saitenka.app.subtitle_render import NullRenderer
from saitenka.panel import Definition, Entry

_SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\n本を読む\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n本を書く\n\n"
    "3\n00:00:10,000 --> 00:00:12,000\n水を飲む\n"
)


class _FakeIPC(util.FakeIPC):
    def __init__(self, props=None):
        super().__init__()
        self.props.update(props or {})


def _style(kind: str) -> TokenStyle:
    """A real scored style for the two classifications prefetch prioritises on."""
    verdict = (
        TokenVerdict(is_content=True, n_plus=1)
        if kind == "n+1"
        else TokenVerdict(is_content=True, is_known=True)
    )
    return TokenStyle(color=(0, 0, 0, 255), verdict=verdict)


class _FakeDS:
    """Records every warmed word; the entry content is irrelevant to a warm job."""

    def __init__(self):
        self.warmed = []

    def entry_for(self, tok, inflected=None, *, extra_terms=()):  # noqa: ARG002  # protocol shape
        self.warmed.append(tok.surface)
        return Entry(headword=tok.surface, defs=[Definition("D", ["x"])])

    def rareness_rank(self, _token):  # protocol shape
        """No frequency dictionaries, so no blended rank and no pill."""
        return


def _reader(
    monkeypatch,
    *,
    lookahead,
    props=None,
    head_lookahead: int = 0,
    head_queue_max: int = 4,
    scorer=None,
):
    ipc = _FakeIPC(props)
    options = ReaderOptions().with_overrides(
        prefetch_lookahead=lookahead,
        head_prefetch_lookahead=head_lookahead,
        head_prefetch_queue_max=head_queue_max,
    )
    r = build_session(
        ipc,
        services=SessionServices(
            scorer=scorer,
            dictionaries=_FakeDS(),
        ),
        options=options,
    )
    r.graph.screen.osd = (1280, 720)
    monkeypatch.setattr(r.graph.subtitle_presentation, "renderer", NullRenderer())
    r.graph.track_commands.navigation.current.sub_index = CueIndex(parse_srt(_SRT))
    return r


def _submitted_items(r, monkeypatch):
    submitted = []

    def capture(_state, jobs, _on_finished, *, context):  # noqa: ARG001
        for _priority, item in jobs:
            if isinstance(item, prefetch.CandidateScan):
                submitted.extend(
                    candidate
                    for _, candidate in prefetch.candidate_jobs(item.ports, item.head, item.gen)
                )
            else:
                submitted.append(item)
        return True

    monkeypatch.setattr(prefetch, "schedule", capture)
    r.graph.tooltip.update_prefetch()
    return submitted


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_prefetch_prepares_the_phrase_and_standalone_heads(monkeypatch):
    from util import await_ready

    reader = _reader(monkeypatch, lookahead=0, props={"pause": True})
    dictionary = reader.graph.profile.profile.dict_set
    monkeypatch.setattr(dictionary, "has_term", lambda term: term == "猫の手", raising=False)

    def entry(token, inflected=None, *, extra_terms=()):  # noqa: ARG001 -- dictionary protocol
        return Entry(headword=token.surface, reading="ねこのて" if extra_terms else "単語")

    monkeypatch.setattr(dictionary, "entry_for", entry)
    reader.graph.playback.observe("sub-text", "猫の手")
    reader.graph.cue.settle()
    tooltip = reader.graph.tooltip
    tooltip.start_prefetch()

    tooltip.update_prefetch()

    await_ready(
        lambda: tooltip.prefetch_snapshot.succeeded >= 2,
        "current cue did not finish warming",
        pump=reader.pump,
    )
    cat, _, hand = tooltip.prefetch_ports.tokens
    assert not tooltip.has_cached_panel(tooltip.panel_key(cat, "猫"))
    key = tooltip.panel_key(cat, "猫", phrase=("猫の手",))
    assert tooltip.surface_state().panel_cache.get(key).reading == "ねこのて"
    assert tooltip.has_cached_panel(tooltip.panel_key(hand, "手"))


def test_lookahead_warms_the_next_cues_words(monkeypatch):
    r = _reader(monkeypatch, lookahead=2)
    r.graph.cue.set_subtitle("本を読む")  # cue 1
    surfaces = [i.token.surface for i in _submitted_items(r, monkeypatch)]
    # cue 2 (書く) and cue 3 (水, 飲む) get warmed; を is a particle, skipped.
    assert "書く" in surfaces and "水" in surfaces and "飲む" in surfaces


def test_study_rules_reach_both_speculative_dictionary_and_head_scoring():
    from saitenka_dict import FreqDict
    from saitenka_subtitles import Cue
    from saitenka_tokenize.registry import UnidicTokenizer
    from saitenka_wordstate import Scorer

    from saitenka.app.scoring import Coloring
    from saitenka.app.study_text import StudyRules

    index = CueIndex([Cue(0, 1, "今"), Cue(2, 3, "太郎：本を読む。\n花子：水を飲む。\n［雷鳴］♪")])
    scorer = Coloring(
        Scorer(
            known=KnownWords.from_set([]),
            freq=FreqDict(
                {"太郎": 1, "花子": 1, "雷鳴": 1, "本": 1, "読む": 1, "水": 1, "飲む": 1}, "test"
            ),
        )
    )
    ports = prefetch.PrefetchPorts(
        enabled=True,
        engaged=False,
        cues=prefetch.LookaheadCues(index, "今", 0, 1),
        tokens=[],
        styles=[],
        tokenizer=UnidicTokenizer(),
        lines=[],
        is_mined=lambda _token: False,
        study_rules=StudyRules(speaker_labels=True, annotations=True, music=True),
    )
    head = prefetch.HeadProbe(
        scorer, lambda token, *_args, **_kwargs: token.surface, lambda _key: False, 1, 16
    )

    jobs = prefetch.candidate_jobs(ports, head, 1)

    for kind in (prefetch.PrefetchItem, prefetch.HeadPrefetchItem):
        assert {item.token.surface for _, item in jobs if isinstance(item, kind)} == {
            "本",
            "読む",
            "水",
            "飲む",
        }
    raw = prefetch.candidate_jobs(replace(ports, study_rules=StudyRules()), head, 2)
    assert "雷鳴" in {item.token.surface for _, item in raw}


def test_dependency_replacement_readmits_the_unchanged_cue(monkeypatch):
    r = _reader(monkeypatch, lookahead=0)
    r.graph.cue.set_subtitle("本を読む")
    scheduled: list[list[object]] = []

    def capture(_state, jobs, _on_finished, *, context):  # noqa: ARG001
        scheduled.append([item for _priority, item in jobs])
        return True

    monkeypatch.setattr(prefetch, "schedule", capture)
    r.graph.tooltip.update_prefetch()

    r.graph.profile_integration.dependencies_changed()
    r.graph.tooltip.update_prefetch()

    assert len(scheduled) == 2


@pytest.mark.parametrize("co_timed", [True, False])
def test_head_lookahead_respects_compounds_and_event_scoring(monkeypatch, co_timed):
    from saitenka_subtitles import Cue
    from saitenka_wordstate import Scorer

    from saitenka.app.scoring import Coloring

    scorer = Coloring(Scorer(known=KnownWords.from_set([]), min_sentence_words=1))
    reader = _reader(monkeypatch, lookahead=1, head_lookahead=1, scorer=scorer)
    future = (
        [Cue(2, 3, "応急処置"), Cue(2, 3, "読んだ")]
        if co_timed
        else [Cue(2, 3, "応急処置\\N読んだ")]
    )
    reader.graph.track_commands.navigation.current.sub_index = CueIndex([Cue(0, 1, "今"), *future])
    monkeypatch.setattr(
        reader.graph.profile.profile.dict_set,
        "terms_exist",
        lambda forms: {"応急処置"}.intersection(forms),
        raising=False,
    )
    reader.graph.cue.set_subtitle("今")

    jobs = _submitted_items(reader, monkeypatch)

    assert {
        (item.token.lemma, item.inflected)
        for item in jobs
        if isinstance(item, prefetch.HeadPrefetchItem)
    } == ({("応急処置", "応急処置"), ("読む", "読んだ")} if co_timed else set())
    assert {"応急", "処置"} <= {
        item.token.lemma for item in jobs if isinstance(item, prefetch.PrefetchItem)
    }


def test_lookahead_items_are_warm_only_even_while_engaged(monkeypatch):
    # Paused ⇒ the CURRENT line renders full; a future line is never engaged → always warm/unmined.
    r = _reader(monkeypatch, lookahead=1, props={"pause": True})
    r.graph.cue.set_subtitle("本を読む")
    items = _submitted_items(r, monkeypatch)
    future = [i for i in items if i.token.surface == "書く"]  # only in cue 2
    assert future and all(i.full is False and i.mined is False for i in future)
    current = [i for i in items if i.token.surface == "読む"]  # only in cue 1
    assert current and all(i.full is True for i in current)


def test_lookahead_dedupes_against_the_current_line(monkeypatch):
    r = _reader(monkeypatch, lookahead=1)
    r.graph.cue.set_subtitle("本を読む")  # 本 is also cue 2's first word
    surfaces = [i.token.surface for i in _submitted_items(r, monkeypatch)]
    assert surfaces.count("本") == 1  # warmed once by the current line, not again for the next


def test_no_lookahead_when_disabled(monkeypatch):
    assert PerfOptions().prefetch_lookahead == 0
    r = _reader(monkeypatch, lookahead=0)
    r.graph.cue.set_subtitle("本を読む")
    surfaces = [i.token.surface for i in _submitted_items(r, monkeypatch)]
    assert "書く" not in surfaces and "水" not in surfaces  # only the current line queued


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_future_tokenization_and_scoring_leave_the_owner_free_to_process_input(monkeypatch):
    from util import await_ready

    owner = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    scored = []

    class Scorer:
        def score_line(self, tokens):
            assert threading.get_ident() != owner
            scored.extend(token.surface for token in tokens)
            return [_style("n+1") for _token in tokens]

    reader = _reader(monkeypatch, lookahead=1, head_lookahead=1)
    reader.graph.cue.set_subtitle("本を読む")
    reader.graph.mining.record_mined_expression("猫")
    tokenizer = reader.graph.profile.profile.tokenizer
    tokenize = tokenizer.tokenize

    def held(text):
        if text == "本を書く":
            assert threading.get_ident() != owner
            entered.set()
            assert release.wait(5)
        return tokenize(text)

    monkeypatch.setattr(tokenizer, "tokenize", held)
    probe = replace(reader.graph.tooltip.head_probe, scorer=Scorer())
    monkeypatch.setattr(type(reader.graph.tooltip), "head_probe", property(lambda _self: probe))
    reader.graph.tooltip.start_prefetch()
    try:
        reader.graph.tooltip.update_prefetch()
        assert entered.wait(2)
        reader.graph.ipc.set_prop("pause", value=True)
        reader.pump()
        assert reader.graph.playback.value("pause") is True
        release.set()
        await_ready(
            lambda: "書く" in reader.graph.profile.profile.dict_set.warmed,
            "future word was not warmed",
            pump=reader.pump,
        )
        assert "書く" in scored
    finally:
        release.set()


def test_lookahead_construction_is_bounded_before_job_admission(monkeypatch):
    r = _reader(monkeypatch, lookahead=10_000)
    calls = 0
    tokenize = r.graph.profile.profile.tokenizer.tokenize

    def counted(text):
        nonlocal calls
        calls += 1
        return tokenize(text)

    monkeypatch.setattr(r.graph.profile.profile.tokenizer, "tokenize", counted)
    monkeypatch.setattr(prefetch, "upcoming_cue_texts", lambda _index, n, **_kw: ["本"] * n)

    r.graph.cue.set_subtitle("本を読む")
    _submitted_items(r, monkeypatch)

    assert calls <= 65  # current cue plus at most 64 future cues


def test_head_construction_bounds_scorer_work_when_no_word_is_eligible(monkeypatch):
    calls = 0

    class _Scorer:
        known = KnownWords.from_set([])
        fsrs_snap = None

        def score_line(self, tokens):
            nonlocal calls
            calls += 1
            return [_style("known") for _token in tokens]

    r = _reader(
        monkeypatch,
        lookahead=0,
        head_lookahead=10_000,
        head_queue_max=4,
        scorer=_Scorer(),
    )
    r.graph.cue.set_subtitle("本を読む")
    calls = 0
    monkeypatch.setattr(prefetch, "upcoming_cue_texts", lambda _index, n, **_kw: ["本"] * n)

    _submitted_items(r, monkeypatch)

    assert calls == 4


def test_head_construction_bounds_candidate_probes_within_one_long_cue(monkeypatch):
    tokens = [Token(f"語{i}", f"語{i}", f"ご{i}", "名詞", i, i + 1) for i in range(100)]
    probes = 0

    class _Scorer:
        known = KnownWords.from_set([])
        fsrs_snap = None

        def score_line(self, values):
            return [_style("n+1") for _value in values]

    def is_mined(_token):
        nonlocal probes
        probes += 1
        return False

    r = _reader(monkeypatch, lookahead=0, head_lookahead=1, head_queue_max=4, scorer=_Scorer())
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(r.graph.profile.profile.tokenizer, "tokenize", lambda _text: tokens)
    monkeypatch.setattr(r.graph.profile.profile.tokenizer, "is_content", lambda _token: True)
    monkeypatch.setattr(r.graph.tooltip, "is_mined", is_mined)
    monkeypatch.setattr(prefetch, "upcoming_cue_texts", lambda _index, _n, **_kw: ["long"])

    heads = prefetch._head_prefetch_items(
        replace(r.graph.tooltip.prefetch_ports, is_mined=is_mined),
        r.graph.tooltip.head_probe,
        1,
        set(),
    )

    assert len(heads) == probes == 4


def test_head_job_limit_does_not_hide_an_eligible_token_after_an_ineligible_prefix(monkeypatch):
    tokens = [
        Token("は", "は", "は", "助詞", 0, 1),
        Token("語", "語", "ご", "名詞", 1, 2),
    ]

    class _Scorer:
        known = KnownWords.from_set([])
        fsrs_snap = None

        def score_line(self, values):
            return [
                _style("known"),
                _style("n+1"),
            ][: len(values)]

    r = _reader(monkeypatch, lookahead=0, head_lookahead=1, head_queue_max=1, scorer=_Scorer())
    r.graph.cue.set_subtitle("本を読む")
    monkeypatch.setattr(r.graph.profile.profile.tokenizer, "tokenize", lambda _text: tokens)
    monkeypatch.setattr(
        r.graph.profile.profile.tokenizer, "is_content", lambda token: token.surface == "語"
    )
    monkeypatch.setattr(r.graph.tooltip, "is_mined", lambda _token: False)
    monkeypatch.setattr(prefetch, "upcoming_cue_texts", lambda _index, _n, **_kw: ["ordinary"])

    heads = prefetch._head_prefetch_items(
        r.graph.tooltip.prefetch_ports, r.graph.tooltip.head_probe, 1, set()
    )

    assert [item.token.surface for _priority, item in heads] == ["語"]


def test_telemetry_gauges_report_cache_occupancy(monkeypatch):
    r = _reader(monkeypatch, lookahead=0)

    class _Panel:
        def __init__(self, n):
            self.retained_nbytes = n

    r.graph.tooltip.surface_state().panel_cache.setdefault("a", _Panel(100))
    r.graph.tooltip.surface_state().panel_cache.setdefault("b", _Panel(250))
    monkeypatch.setattr(
        r.graph.profile.profile.dict_set, "decoded_entry_count", lambda: 7, raising=False
    )
    gauges = r.graph.diagnostics.gauges()
    assert gauges["panel_cache.size"] == 2.0
    assert gauges["panel_cache.bytes"] == 350.0
    assert gauges["dict_cache.size"] == 7.0


class _Content:
    def __init__(self, skip=()):
        self.skip = set(skip)

    def is_content(self, token):
        return token.surface not in self.skip


def _tok(surface, lemma=None):
    return Token(surface, lemma or surface, "", "名詞", 0, len(surface))


def test_lookahead_reads_the_cues_after_the_one_on_screen():
    from saitenka_subtitles import CueIndex

    from saitenka.app.features.tooltip.prefetch import upcoming_cue_texts

    index = CueIndex(parse_srt(_srt(["one", "two", "three", "four"])))

    assert upcoming_cue_texts(index, 2, text="one", preferred=-1) == ["two", "three"]


def test_lookahead_at_the_last_cue_has_nothing_to_warm():
    from saitenka_subtitles import CueIndex

    from saitenka.app.features.tooltip.prefetch import upcoming_cue_texts

    index = CueIndex(parse_srt(_srt(["one", "two"])))

    assert upcoming_cue_texts(index, 3, text="two", preferred=-1) == []


def test_lookahead_off_the_index_warms_nothing():
    """A cue mpv is showing from a track we never indexed. Warming from index position 0 would
    decode the start of the episode while the user is in the middle of it."""
    from saitenka_subtitles import CueIndex

    from saitenka.app.features.tooltip.prefetch import upcoming_cue_texts

    assert upcoming_cue_texts(None, 2, text="one", preferred=-1) == []
    assert upcoming_cue_texts(CueIndex([]), 2, text="one", preferred=-1) == []
    index = CueIndex(parse_srt(_srt(["one", "two"])))
    assert upcoming_cue_texts(index, 2, text="not in this file", preferred=-1) == []


def test_warming_puts_the_next_new_words_first():
    """N+1 words are the likeliest hover and mine target, so they lead — everything else follows in
    line order."""
    from saitenka.app.features.tooltip.prefetch import _candidates

    tokens = [_tok("既知"), _tok("新出"), _tok("既知2")]
    styles = [_style("known"), _style("n+1"), _style("known")]

    assert [i for _p, i, _t in _candidates(tokens, styles, _Content())] == [1, 0, 2]


def test_warming_skips_repeats_of_a_lemma_already_queued():
    """The same word twice in one line is one warm — the cache is keyed by lemma, so the second
    would decode nothing new and displace a word that would."""
    from saitenka.app.features.tooltip.prefetch import _candidates

    tokens = [_tok("見る", "見る"), _tok("見た", "見る"), _tok("猫")]

    assert len(_candidates(tokens, [], _Content())) == 2


def test_warming_skips_what_the_tokenizer_calls_non_content():
    from saitenka.app.features.tooltip.prefetch import _candidates

    tokens = [_tok("は"), _tok("猫")]

    assert [t.surface for _p, _i, t in _candidates(tokens, [], _Content(skip={"は"}))] == ["猫"]


def test_warming_a_line_with_no_styles_yet_still_queues_its_words():
    """Scoring can lag the tokenization; treating a missing style row as "not N+1" keeps the warm
    running rather than dropping the line."""
    from saitenka.app.features.tooltip.prefetch import _candidates

    assert len(_candidates([_tok("猫"), _tok("犬")], [], _Content())) == 2


def _srt(lines):
    return "".join(
        f"{n}\n00:00:{n:02d},000 --> 00:00:{n + 1:02d},000\n{text}\n\n"
        for n, text in enumerate(lines, 1)
    )
