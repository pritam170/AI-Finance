import csv
from collections import defaultdict
from pathlib import Path

from finance_rules import is_unusual_amount


DATASET = Path(__file__).parent / "data" / "synthetic_transactions.csv"


def evaluate():
    with DATASET.open(newline="", encoding="utf-8") as file:
        rows = sorted(csv.DictReader(file), key=lambda row: (row["date"], row["transaction_id"]))

    history = defaultdict(list)
    counts = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    for row in rows:
        actual = row["is_anomaly"] == "1"
        predicted = row["type"] == "expense" and is_unusual_amount(
            float(row["amount"]), history[row["category"]])
        history[row["category"]].append(float(row["amount"]))

        if predicted and actual:
            counts["tp"] += 1
        elif predicted:
            counts["fp"] += 1
        elif actual:
            counts["fn"] += 1
        else:
            counts["tn"] += 1

    total = sum(counts.values())
    accuracy = (counts["tp"] + counts["tn"]) / total if total else 0
    precision = counts["tp"] / (counts["tp"] + counts["fp"]) if counts["tp"] + counts["fp"] else 0
    recall = counts["tp"] / (counts["tp"] + counts["fn"]) if counts["tp"] + counts["fn"] else 0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0
    return {
        "records": total,
        "confusion_matrix": counts,
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


if __name__ == "__main__":
    results = evaluate()
    print(f"Dataset: {DATASET.name} ({results['records']} records; synthetic demo only)")
    print("Confusion matrix:", results["confusion_matrix"])
    for metric in ("accuracy", "precision", "recall", "f1"):
        print(f"{metric.title()}: {results[metric]:.3f} ({results[metric] * 100:.1f}%)")
