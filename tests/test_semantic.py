"""Item 8 of the owner's brief: local vectors added next to the keyword search (no model download in tests)."""
import pytest

# ---------------------------------------------------------------- 8. semantic search

np = pytest.importorskip("numpy")


class FakeEmbedder:
    """Bag-of-concepts vectors: enough to test the store and the hybrid merge without a model download."""
    name = "fake-embedder"
    VOCAB = ["memory", "تخزين", "tool", "أداة", "plan", "خطة", "injection", "حقن"]
    PAIRS = [(0, 1), (2, 3), (4, 5), (6, 7)]

    def _vec(self, text):
        t = text.lower()
        v = np.zeros(len(self.PAIRS) + 1, dtype=np.float32)
        for i, (a, b) in enumerate(self.PAIRS):
            v[i] = (self.VOCAB[a] in t) + (self.VOCAB[b] in t)
        v[-1] = 0.05
        return v / np.linalg.norm(v)

    def passages(self, texts):
        return [self._vec(t) for t in texts]

    def query(self, text):
        return self._vec(text)


def _library(tmp_path):
    from calibrated_assistant.books import Library
    lib = Library(tmp_path / "books")
    lib.add_text("Paper A", "Agents keep long term memory in an external store and page it in. " * 5)
    lib.add_text("Paper B", "Agents call a tool through an API and parse the result. " * 5)
    return lib


def test_semantic_index_syncs_incrementally_and_searches(tmp_path):
    from calibrated_assistant import semantic
    lib = _library(tmp_path)
    idx = semantic.SemanticIndex(tmp_path / "sem.sqlite3", FakeEmbedder(), model="fake-embedder")
    st = idx.sync(semantic.collect_items(lib), kinds=("chunk",))
    assert st["embedded"] == st["total"] > 0
    assert idx.sync(semantic.collect_items(lib), kinds=("chunk",))["embedded"] == 0   # unchanged: nothing re-embedded
    hits = idx.search("وين بصير التخزين الطويل؟", k=1)                               # Arabic finds the English paper
    assert hits[0].title == "Paper A"
    # syncing only skills must not drop the chunks
    idx.sync([], kinds=("skill",))
    assert idx.count() == st["total"]


def test_hybrid_adds_vector_hits_without_replacing_keyword_hits(tmp_path):
    from calibrated_assistant import semantic
    from calibrated_assistant.retrieve import search_knowledge
    lib = _library(tmp_path)
    idx = semantic.SemanticIndex(tmp_path / "sem.sqlite3", FakeEmbedder(), model="fake-embedder")
    idx.tuning = (2.0, 0.45)
    base = search_knowledge("وين بصير التخزين الطويل؟", library=lib, semantic=False)
    hyb = search_knowledge("وين بصير التخزين الطويل؟", library=lib, semantic=idx)
    assert not base                                          # keywords alone find nothing for this Arabic wording
    assert hyb and hyb[0].title == "Paper A"
    eng = search_knowledge("tool API", library=lib, semantic=False)
    eng_h = search_knowledge("tool API", library=lib, semantic=idx)
    assert eng[0].book_id == eng_h[0].book_id and eng_h[0].score >= eng[0].score    # keyword hit kept, only boosted


def test_semantic_is_off_by_default():
    from calibrated_assistant import semantic
    assert not semantic.enabled({}) and semantic.shared_index({}) is None
    assert semantic.bonus(0.30, semantic.DEFAULT_MODEL, 10.0, 0.6) == 0.0        # below the floor: no bonus
