import json
from pathlib import Path

from scripts.demo_manuals import MANUALS


def test_controlled_corpus_queries_match_manuals():
    backend_root = Path(__file__).resolve().parents[2]
    fixture = backend_root / "demo" / "fixtures" / "knowledge_qa" / "queries.json"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    titles = {title for _, title, _ in MANUALS}
    assert 3 <= len(data) <= 5
    for item in data:
        assert item["query"].strip()
        assert item["expected_titles"]
        assert set(item["expected_titles"]) <= titles
        assert 1 <= item["top_k"] <= 20
