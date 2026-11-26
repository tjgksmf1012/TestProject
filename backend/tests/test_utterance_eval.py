"""발언 유형 분류기 평가 지표 및 교체형 인터페이스 테스트."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from teamflow.meeting.utterance_types import (
    CLASSIFIER_MODEL,
    Classification,
    UtteranceClassifier,
    classify,
    evaluate_classifier,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_evaluate_classifier_computes_macro_f1_and_confusion():
    samples = [
        ("배포 일정은 언제로 잡혀 있나요?", "question"),
        ("그럼 세션 쿠키로 확정합시다.", "decision"),
        ("제가 금요일까지 API 구현을 맡겠습니다.", "commitment"),
        ("네.", "social"),
    ]
    report = evaluate_classifier(samples, classify)
    assert report.total == 4
    assert report.accuracy == 1.0
    assert report.macro_f1 == 1.0
    assert report.confusion["decision"]["decision"] == 1


def test_custom_utterance_classifier_protocol():
    class StubModel:
        def classify(self, text: str) -> Classification:
            return Classification("decision", 0.91, "stub", classifier=CLASSIFIER_MODEL)

    stub = StubModel()
    assert isinstance(stub, UtteranceClassifier)
    report = evaluate_classifier([("확정", "decision"), ("질문?", "question")], stub.classify)
    assert report.total == 2
    assert report.accuracy == 0.5
    assert report.confusion["question"]["decision"] == 1


def test_train_script_eval_rules_only_runs_cleanly():
    script = str(REPO_ROOT / "scripts" / "train_utterance_classifier.py")
    res = subprocess.run(
        [sys.executable, script, "--eval-rules-only"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "Macro-F1" in res.stdout
