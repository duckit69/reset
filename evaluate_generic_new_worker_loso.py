# evaluate_generic_new_worker_loso.py
#
# "New worker arrives" evaluation = LOSO (Leave-One-Subject-Out).
# We compute out-of-fold (OOF) probabilities with cross_val_predict + LeaveOneGroupOut,
# then apply the ONE global threshold that you froze in generic_stress_model_metadata.json.
#
# Outputs:
# - Overall: Accuracy, F1, Precision, Recall, Confusion matrix
# - Per-subject: Accuracy + F1 (so you see who is hard)

import json
import numpy as np
import pandas as pd

from sklearn.model_selection import LeaveOneGroupOut, cross_val_predict
from sklearn.pipeline import Pipeline
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score, f1_score, precision_score, recall_score, confusion_matrix
)

FEATURE_COLS = [
    "mean_tonic", "tonic_slope", "scr_count", "scr_rate",
    "mean_scr_amp", "phasic_auc", "std_tonic", "max_scr_amp",
    "avg_interval", "raw_std", "mean_abs_derivative", "signal_range"
]


def subjectwise_zscore(df: pd.DataFrame, group_col: str, feature_cols: list, eps: float) -> pd.DataFrame:
    out = df.copy()
    for c in feature_cols:
        mu = out.groupby(group_col)[c].transform("mean")
        sd = out.groupby(group_col)[c].transform(lambda x: x.std(ddof=0))
        out[c] = (out[c] - mu) / (sd + eps)
    return out


def metrics(y_true: np.ndarray, proba: np.ndarray, threshold: float) -> dict:
    y_pred = (proba >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred).ravel()
    return {
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "precision": float(precision_score(y_true, y_pred, zero_division=0)),
        "recall": float(recall_score(y_true, y_pred, zero_division=0)),
        "tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn),
    }


def main():
    df = pd.read_parquet("wesad_eda_dataset.parquet")

    with open("generic_stress_model_metadata.json", "r", encoding="utf-8") as f:
        meta = json.load(f)

    threshold = float(meta["threshold_global"])
    eps = float(meta.get("normalization", {}).get("eps", 1e-8))

    # Must match your training definition for the generic model
    df = subjectwise_zscore(df, group_col="subject_id", feature_cols=FEATURE_COLS, eps=eps)

    X = df[FEATURE_COLS].to_numpy(np.float32)
    y = df["label"].to_numpy(np.int32)
    groups = df["subject_id"].to_numpy()

    pipe = Pipeline([
        ("clf", LogisticRegression(
            solver="liblinear",
            class_weight="balanced",
            max_iter=2000,
            random_state=0
        ))
    ])

    logo = LeaveOneGroupOut()
    oof_proba = cross_val_predict(
        pipe,
        X, y,
        cv=logo.split(X, y, groups),
        method="predict_proba"
    )[:, 1]

    overall = metrics(y, oof_proba, threshold)
    print("Generic (new-worker) evaluation = LOSO OOF")
    print("Threshold:", threshold)
    print("Overall metrics:", overall)

    print("\nPer-subject metrics:")
    for subj in sorted(df["subject_id"].unique()):
        idx = (groups == subj)
        m = metrics(y[idx], oof_proba[idx], threshold)
        print(subj, {"n": int(idx.sum()), "accuracy": m["accuracy"], "f1": m["f1"],
                     "precision": m["precision"], "recall": m["recall"]})


if __name__ == "__main__":
    main()
