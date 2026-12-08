"""발언 유형 분류기 평가 및 KLUE-RoBERTa 파인튜닝 스크립트 (`docs/08` §9주차).

사용 예시:
    # 1) CPU/의존성 없이 규칙 기준선 Macro-F1 벤치마크 실행
    python scripts/train_utterance_classifier.py --eval-rules-only

    # 2) 커스텀 JSONL 데이터셋 평가 ({"text": "...", "label": "decision"} 형식)
    python scripts/train_utterance_classifier.py --eval-rules-only --dataset path/to/eval.jsonl

    # 3) GPU 환경에서 klue/roberta-base 파인튜닝
    python scripts/train_utterance_classifier.py --train \
        --dataset train.jsonl --eval-dataset eval.jsonl \
        --output models/klue-roberta-utterance
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from teamflow.meeting.utterance_types import (  # noqa: E402
    LABELS,
    classify,
    evaluate_classifier,
)

# 13개 라벨 전부와 경계 사례를 담은 기본 한국어 회의 평가 표본
BUILTIN_BENCHMARK: list[tuple[str, str]] = [
    ("배포 일정은 언제로 잡혀 있나요?", "question"),
    ("이번 스프린트에 세션 캐시를 먼저 붙이는 게 어때요?", "proposal"),
    ("확인해 보니 Redis 메모리 여유가 충분합니다.", "answer"),
    ("저도 같은 생각이라 쿠키 방식에 동의합니다.", "agreement"),
    ("그 일정은 테스트 시간이 부족해서 어려울 것 같습니다.", "objection"),
    ("동의합니다. 다만 만료 정책은 별도로 정해야 합니다.", "refinement"),
    ("그럼 인증 방식은 HttpOnly 세션 쿠키로 확정합시다.", "decision"),
    ("민수 님이 내일까지 로그인 API 스펙 정리해 주세요.", "request"),
    ("제가 금요일까지 로그인 API 구현을 맡겠습니다.", "commitment"),
    ("올려 둔 PR 한 번만 검토해 주실 수 있나요?", "confirmation"),
    ("개인적으로는 문서 구조가 지금보다 단순하면 좋을 것 같아요.", "opinion"),
    ("네.", "social"),
    ("동의합니다.", "social"),
    ("잠깐 화면이 멈췄다가 다시 들어왔습니다.", "other"),
]


def load_jsonl(path: Path) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        item = json.loads(raw)
        text = str(item["text"])
        label = str(item["label"])
        if label not in LABELS:
            raise ValueError(f"{path}:{line_no} 알 수 없는 라벨: {label} (허용: {LABELS})")
        rows.append((text, label))
    return rows


def print_report(title: str, samples: list[tuple[str, str]], classifier=classify) -> dict:
    report = evaluate_classifier(samples, classifier)
    print(f"=== {title} ===")
    print(
        f"표본 수: {report.total} · 정확도: {report.accuracy:.4f} · "
        f"Macro-F1: {report.macro_f1:.4f}"
    )
    for m in report.per_label:
        print(
            f"  {m.label:14s}  n={m.support:3d}  "
            f"P={m.precision:.3f}  R={m.recall:.3f}  F1={m.f1:.3f}"
        )
    return {
        "total": report.total,
        "accuracy": report.accuracy,
        "macro_f1": report.macro_f1,
        "confusion": report.confusion,
    }


def stratified_split(
    samples: list[tuple[str, str]],
    *,
    eval_ratio: float = 0.2,
    seed: int = 42,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """라벨별 비율을 유지한 80/20 계층적 분할 (데이터 누수 방지, QA-P2-11)."""
    import random
    from collections import defaultdict

    rng = random.Random(seed)
    by_label: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in samples:
        by_label[row[1]].append(row)
    train_rows: list[tuple[str, str]] = []
    eval_rows: list[tuple[str, str]] = []
    for label_rows in by_label.values():
        shuffled = list(label_rows)
        rng.shuffle(shuffled)
        if len(shuffled) <= 1:
            train_rows.extend(shuffled)
            continue
        n_eval = max(1, round(len(shuffled) * eval_ratio))
        if n_eval >= len(shuffled):
            n_eval = len(shuffled) - 1
        eval_rows.extend(shuffled[:n_eval])
        train_rows.extend(shuffled[n_eval:])
    rng.shuffle(train_rows)
    rng.shuffle(eval_rows)
    return train_rows, eval_rows


def train_klue_roberta(
    *,
    train_path: Path,
    eval_path: Path | None,
    output_dir: Path,
    base_model: str,
    epochs: int,
    batch_size: int,
    lr: float,
) -> None:
    try:
        import numpy as np
        import torch
        from torch.utils.data import Dataset
        from transformers import (
            AutoModelForSequenceClassification,
            AutoTokenizer,
            Trainer,
            TrainingArguments,
        )
    except ImportError as exc:
        raise SystemExit(
            "KLUE-RoBERTa 학습에는 GPU/PyTorch 와 transformers 패키지가 필요합니다.\n"
            "설치: pip install torch transformers accelerate"
        ) from exc

    all_train = load_jsonl(train_path)
    if eval_path is not None:
        train_samples = all_train
        eval_samples = load_jsonl(eval_path)
    else:
        train_samples, eval_samples = stratified_split(all_train, eval_ratio=0.2, seed=42)
        if not eval_samples:
            raise SystemExit(
                "계층적 80/20 검증 분할을 만들 표본이 부족합니다. "
                "라벨당 2건 이상 확보하거나 --eval-dataset 을 별도로 지정하세요."
            )
    label2id = {label: i for i, label in enumerate(LABELS)}
    id2label = {i: label for label, i in label2id.items()}

    tokenizer = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForSequenceClassification.from_pretrained(
        base_model,
        num_labels=len(LABELS),
        label2id=label2id,
        id2label=id2label,
    )

    class UtteranceDataset(Dataset):
        def __init__(self, rows: list[tuple[str, str]]) -> None:
            self.encodings = tokenizer(
                [t for t, _ in rows],
                truncation=True,
                padding=True,
                max_length=256,
            )
            self.labels = [label2id[y] for _, y in rows]

        def __len__(self) -> int:
            return len(self.labels)

        def __getitem__(self, idx: int) -> dict[str, torch.Tensor]:
            item = {k: torch.tensor(v[idx]) for k, v in self.encodings.items()}
            item["labels"] = torch.tensor(self.labels[idx], dtype=torch.long)
            return item

    def compute_metrics(eval_pred) -> dict[str, float]:
        logits, labels = eval_pred
        preds = np.argmax(logits, axis=-1)
        f1s: list[float] = []
        for cls_id in range(len(LABELS)):
            tp = int(np.sum((preds == cls_id) & (labels == cls_id)))
            fp = int(np.sum((preds == cls_id) & (labels != cls_id)))
            fn = int(np.sum((preds != cls_id) & (labels == cls_id)))
            denom = 2 * tp + fp + fn
            if denom > 0:
                f1s.append((2.0 * tp) / denom)
        acc = float(np.mean(preds == labels)) if len(labels) else 0.0
        macro_f1 = float(sum(f1s) / len(f1s)) if f1s else 0.0
        return {"accuracy": acc, "macro_f1": macro_f1}

    args = TrainingArguments(
        output_dir=str(output_dir),
        num_train_epochs=epochs,
        per_device_train_batch_size=batch_size,
        per_device_eval_batch_size=batch_size,
        learning_rate=lr,
        eval_strategy="epoch",
        save_strategy="epoch",
        save_total_limit=2,
        load_best_model_at_end=True,
        metric_for_best_model="macro_f1",
        greater_is_better=True,
        logging_steps=10,
    )
    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=UtteranceDataset(train_samples),
        eval_dataset=UtteranceDataset(eval_samples),
        compute_metrics=compute_metrics,
    )
    trainer.train()
    output_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(output_dir)
    tokenizer.save_pretrained(output_dir)
    print(f"학습 완료 및 저장: {output_dir}")


def main() -> int:
    parser = argparse.ArgumentParser(description="발언 유형 분류기 평가 및 KLUE-RoBERTa 학습")
    parser.add_argument("--eval-rules-only", action="store_true", help="규칙 기준선만 평가")
    parser.add_argument("--train", action="store_true", help="KLUE-RoBERTa 파인튜닝 실행")
    parser.add_argument("--dataset", type=Path, default=None, help="JSONL 데이터셋 경로")
    parser.add_argument("--eval-dataset", type=Path, default=None, help="검증 JSONL 경로")
    parser.add_argument("--output", type=Path, default=Path("models/klue-roberta-utterance"))
    parser.add_argument("--base-model", default="klue/roberta-base")
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--lr", type=float, default=2e-5)
    args = parser.parse_args()

    if args.train:
        if args.dataset is None:
            raise SystemExit("--train 실행 시 --dataset <train.jsonl> 이 필요합니다")
        train_klue_roberta(
            train_path=args.dataset,
            eval_path=args.eval_dataset,
            output_dir=args.output,
            base_model=args.base_model,
            epochs=args.epochs,
            batch_size=args.batch_size,
            lr=args.lr,
        )
        return 0

    samples = load_jsonl(args.dataset) if args.dataset else BUILTIN_BENCHMARK
    print_report("규칙 기준선 (classify_by_rules + apply_floor)", samples)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
