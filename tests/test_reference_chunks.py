"""Reference-list chunks (a paper's bibliography) must not crowd the top search hits.

Real case, 14 Dec 2026: a library search for "QANTS architecture infrastructure Mizan" returned six chunks and
four of them were bibliography pages (lists of authors, years and arXiv ids). They are now demoted in keyword
search and left out of the vector index; ordinary prose, in-text citations and Arabic text are untouched.
"""
from calibrated_assistant import books, semantic
from calibrated_assistant.books import REF_DEMOTE, Library, looks_like_references

REFERENCE_CHUNKS = [
    # taken from the real search results (arXiv:2503.16416, arXiv:2407.16741, arXiv:2406.12045, arXiv:2308.11432)
    "preprint arXiv:2107.07567. Qiantong Xu, Fenglu Hong, Bo Li, Changran Hu, Zhengyu Chen, and Jian Zhang. 2023. "
    "On the tool manipulation capability of open-source large lan- guage models. arXiv preprint arXiv:2305.16504. "
    "Tianze Xu, Pengrui Lu, Lyumanshan Ye, Xiangkun Hu, and Pengfei Liu. 2025a. Researcherbench: Evalu- ating deep ai "
    "research systems on the frontiers of scientific inquiry. arXiv preprint arXiv:2507.16280. Wujiang Xu, Zujie "
    "Liang, Kai Mei, Hang Gao, Juntao Tan, and Yongfeng Zhang. 2025b. A-mem: Agentic memory for llm agents. "
    "Preprint, arXiv:2502.12110. Tianci Xue, Weijian Qi, Tianne",
    "Published as a conference paper at ICLR 2025 Lifan Yuan, Yangyi Chen, Xingyao Wang, Yi R. Fung, Hao Peng, and "
    "Heng Ji. CRAFT: customizing llms by creating and retrieving from specialized toolsets. CoRR, abs/2309.17428, "
    "2023. doi: 10.48550/ARXIV.2309.17428. URL https://doi.org/10.48550/arXiv.2309.17428. 4 Lifan Yuan, Ganqu Cui, "
    "Hanbin Wang, Ning Ding, Xingyao Wang, Jia Deng, Boji Shan, Huimin Chen, Ruobing Xie, Yankai Lin, Zhenghao Liu, "
    "Bowen Zhou, Hao Peng, Zhiyuan Liu, and Maosong Sun. Advancing llm reasoning generalists with preference trees, "
    "2024. 10 Yizhe Zhang, Jiarui Lu, and Navdeep Jait",
    "sers. arXiv preprint arXiv:2403.09142, 2024. [29] S. Zhou, F. F. Xu, H. Zhu, X. Zhou, R. Lo, A. Sridhar, "
    "X. Cheng, Y. Bisk, D. Fried, U. Alon, et al. WebArena: A Realistic Web Environment for Building Autonomous "
    "Agents. arXiv preprint arXiv:2307.13854, 2023. 11",
    "34 Front. Comput. Sci., 2025, 0(0): 1-42 Governance Platform, Major Innovation & Plan- ning Interdisciplinary "
    "Platform for the \"Double- First Class\" Initiative, Renmin University of China, Public Computing Cloud, Renmin "
    "University of China, fund for building world-class universities (disciplines) of Renmin University of China, "
    "Intelli- gent Social Governance Platform. References 1. Mnih V, Kavukcuoglu K, Silver D, Rusu A A, Veness J, "
    "Bellemare M G, Graves A, Riedmiller M, Fidjeland A K, Ostrovski G, others . Human-level control through deep "
    "reinforcement learning. nature, 2015, 518(7540): 529-",
]

PROSE_CHUNKS = [
    "Broad platform support indicates a convergence toward a common interface layer. Beyond standard executables, "
    "research explores learnable memories of tool capabilities to handle uncertain neural tools, and architecture- "
    "as-skill perspectives where specialized agents are callable modules within a modular design space (Xiao et al., "
    "2025b; Wang et al., 2025i; Zhao et al., 2025a). Collectively, these strands reframe skill memory as a learnable, "
    "evolving, and orchestrable capability layer.",
    "ReAct (Yao et al., 2023) interleaves reasoning traces and actions. Reflexion (Shinn et al., 2023) adds verbal "
    "self-feedback, and Toolformer (Schick et al., 2023) teaches a model to call APIs. These agents differ in how they "
    "store memory, how they plan, and how they recover from errors.",
    "In 2023, ReAct [12] and Reflexion [31] showed that agents improve when they reason before acting. We follow the "
    "setup of Yao et al. and evaluate on WebShop, ALFWorld and HotpotQA, reporting the success rate. Table 2 lists "
    "the results; our method improves by 4.1 points.",
    "الوسيط لثماني قيم هو متوسط القيمتين الرابعة والخامسة بعد الترتيب تصاعدياً، وهذا يلغي حالة التساوي عندما يكون "
    "المجموع فردياً، ولهذا يكتب الحد بدقة كعدد صحيح أو عدد صحيح متبوع بنصف.",
    "The European Central Bank publishes euro reference rates around 16:00 CET on each TARGET business day. Rates "
    "are based on a regular daily concertation procedure between central banks across and outside Europe.",
]


def test_reference_lists_are_detected():
    assert all(looks_like_references(t) for t in REFERENCE_CHUNKS)


def test_prose_in_text_citations_and_arabic_are_not():
    assert not any(looks_like_references(t) for t in PROSE_CHUNKS)
    assert not looks_like_references("")
    assert not looks_like_references("Smith J, 2020. [1]")          # too short to judge


def _lib(tmp_path):
    src = tmp_path / "paper.txt"
    # one prose section about agent memory, then a bibliography that also says "memory" and "agents" many times
    prose = ("Agent memory lets an agent keep facts between tasks. A good agent memory stores what was learned, "
             "forgets what is stale, and retrieves the right fact for the current step. ") * 3
    refs = " ".join(REFERENCE_CHUNKS[:3]) + (" Memory agents memory agents, arXiv preprint arXiv:2502.12110, 2025. "
                                             "Zhang A, Li B, Wang C, et al. Agentic memory. 2024.") * 4
    src.write_text(prose + "\n\n" + refs, encoding="utf-8")
    lib = Library(tmp_path / "books")
    lib.add(src, "paper.txt", title="A paper on agent memory")
    return lib


def test_prose_ranks_above_the_bibliography(tmp_path, monkeypatch):
    lib = _lib(tmp_path)
    assert any(lib._refs) and not all(lib._refs)
    for q in ("memory agents", "llm agents memory"):
        monkeypatch.setattr(books, "REF_DEMOTE", 1.0)              # without the fix the bibliography wins
        assert looks_like_references(lib.search(q, k=3)[0].text)
        monkeypatch.setattr(books, "REF_DEMOTE", REF_DEMOTE)       # with it, the prose comes first
        assert not looks_like_references(lib.search(q, k=3)[0].text)


def test_reference_chunks_are_still_reachable_but_demoted(tmp_path):
    lib = _lib(tmp_path)
    q = "arXiv:2502.12110"
    hits = lib.search(q, k=10)
    assert any(looks_like_references(h.text) for h in hits)        # demoted, not deleted
    raw = lib._index.scores(["2502", "12110"])
    best_ref = max(s for s, r in zip(raw, lib._refs) if r)
    assert 0 < REF_DEMOTE < 1 and best_ref > 0


def test_vector_index_skips_reference_chunks(tmp_path):
    lib = _lib(tmp_path)
    items = semantic.collect_items(lib)
    texts = [i["text"] for i in items if i["kind"] == "chunk"]
    assert texts and not any(looks_like_references(t) for t in texts)
    assert len(texts) == sum(1 for r in lib._refs if not r)
