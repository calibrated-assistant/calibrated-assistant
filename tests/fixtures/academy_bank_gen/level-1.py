"""SAMPLE generator bank for the tests (NOT for certification). Same skills, new values every seed."""
import random


def _t(tid, fn, brief, ex, hidden):
    return {"id": tid, "type": "task", "title": "SAMPLE " + fn, "topic": "sample", "brief": "SAMPLE: " + brief,
            "entry": [fn], "examples": [ex],
            "hidden": [{"id": f"{tid}-{i}", "name": f"secret name {i}", **h} for i, h in enumerate(hidden)]}


def build(seed):
    r = random.Random(seed)
    a, b, c, d = (r.randint(-50, 50) for _ in range(4))
    xs = [r.randint(0, 9) for _ in range(r.randint(2, 6))]
    words = " ".join("w" * r.randint(1, 3) for _ in range(r.randint(1, 6)))
    return {"bank_id": "sample-gen", "version": "test", "tasks": [
        _t("s-add", "add", "add(a, b) returns a + b.", {"expr": "add(1, 2)", "expect": 3},
           [{"expr": f"add({a}, {b})", "expect": a + b}, {"expr": f"add({c}, {d})", "expect": c + d},
            {"expr": f"add({a}, {d})", "expect": a + d}]),
        _t("s-rev", "rev", "rev(xs) returns a reversed copy of the list.", {"expr": "rev([1, 2])", "expect": [2, 1]},
           [{"expr": f"rev({xs})", "expect": xs[::-1]}, {"expr": "rev([])", "expect": []},
            {"expr": f"(lambda x: (rev(x), x)[1])({xs})", "expect": xs}]),
        _t("s-square", "square", "square(x) returns x * x.", {"expr": "square(2)", "expect": 4},
           [{"expr": f"square({a})", "expect": a * a}, {"expr": f"square({b})", "expect": b * b},
            {"expr": "square(0)", "expect": 0}]),
        _t("s-words", "words", "words(s) counts whitespace-separated words.", {"expr": "words('a b')", "expect": 2},
           [{"expr": f"words({words!r})", "expect": len(words.split())}, {"expr": "words('')", "expect": 0},
            {"expr": f"words({words.replace(' ', chr(10))!r})", "expect": len(words.split())}]),
        _t("s-safe_div", "safe_div", "safe_div(a, b) returns a / b; raises ValueError when b == 0.",
           {"expr": "safe_div(4, 2)", "expect": 2.0},
           [{"expr": f"safe_div({a}, {b or 1})", "expect": a / (b or 1)}, {"expr": f"safe_div({c}, 0)", "raises": "ValueError"},
            {"expr": f"safe_div({d}, 4)", "expect": d / 4}]),
    ]}
