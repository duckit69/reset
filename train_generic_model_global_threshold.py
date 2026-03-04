import json
import numpy as np
import pandas as pd
import joblib

from sklearn.model_selection import LeaveOneGroupOut, cross_val_predict
from sklearn.pipeline import Pipeline
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, confusion_matrix


FEATURE_COLS = [
    "mean_tonic", "tonic_slope", "scr_count", "scr_rate",
    "mean_scr_amp", "phasic_auc", "std_tonic", "max_scr_amp",
    "avg_interval", "raw_std", "mean_abs_derivative", "signal_range"
]


def subjectwise_zscore(df: pd.DataFrame, group_col: str, feature_cols: list, eps: float = 1e-8) -> pd.DataFrame:
    """
    Subject-wise Z-score normalization:
    For each subject_id and each feature: (x - mean_subject) / (std_subject + eps)

    Notes:
    - This is unsupervised (does not use labels).
    - For strict real-time simulation compute mean/std from a running buffer,
      but for building a generic model offline this is a common first step.
    """
    out = df.copy()
    for c in feature_cols:
        mu = out.groupby(group_col)[c].transform("mean")
        sd = out.groupby(group_col)[c].transform(lambda x: x.std(ddof=0))
        out[c] = (out[c] - mu) / (sd + eps)
    return out


def best_threshold_for_f1(y_true: np.ndarray, proba: np.ndarray, grid: np.ndarray | None = None) -> dict:
    """
    Find a single threshold t that maximizes F1 on (y_true, proba).
    """
    if grid is None:
        grid = np.linspace(0.05, 0.95, 91)

    best_t = 0.5
    best_f1 = -1.0
    for t in grid:
        y_pred = (proba >= t).astype(int)
        f1 = f1_score(y_true, y_pred, zero_division=0)
        if f1 > best_f1:
            best_f1 = f1
            best_t = float(t)

    return {"threshold": float(best_t), "f1": float(best_f1)}


def evaluate_with_threshold(y_true: np.ndarray, proba: np.ndarray, threshold: float) -> dict:
    """
    Compute F1 and confusion matrix using a fixed threshold.
    """
    y_pred = (proba >= threshold).astype(int)
    f1 = f1_score(y_true, y_pred, zero_division=0)
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred).ravel()
    return {
        "f1": float(f1),
        "tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn),
    }


def main():
    # 1) Load dataset (windows)
    df = pd.read_parquet("wesad_eda_dataset.parquet")

    # 2) Subject-wise normalization (AFTER feature extraction)
    df = subjectwise_zscore(df, group_col="subject_id", feature_cols=FEATURE_COLS, eps=1e-8)

    X = df[FEATURE_COLS].to_numpy(dtype=np.float32)
    y = df["label"].to_numpy(dtype=np.int32)
    groups = df["subject_id"].to_numpy()

    # 3) Define small, portable base model
    pipe = Pipeline([
        ("clf", LogisticRegression(
            solver="liblinear",
            class_weight="balanced",
            max_iter=2000,
            random_state=0
        ))
    ])

    # 4) Get OUT-OF-FOLD probabilities using LOSO
    # Each sample's probability is produced by a model that did NOT train on that subject.
    logo = LeaveOneGroupOut()
    oof_proba = cross_val_predict(
        pipe,
        X, y,
        cv=logo.split(X, y, groups),
        method="predict_proba"
    )[:, 1]

    # 5) Choose ONE global threshold using OOF predictions (leakage-safe)
    th = best_threshold_for_f1(y_true=y, proba=oof_proba)
    threshold = th["threshold"]

    oof_metrics = evaluate_with_threshold(y_true=y, proba=oof_proba, threshold=threshold)

    print("Global threshold (OOF-optimized):", threshold)
    print("OOF F1 using global threshold:", oof_metrics["f1"])
    print("OOF confusion (tp,fp,fn,tn):", oof_metrics["tp"], oof_metrics["fp"], oof_metrics["fn"], oof_metrics["tn"])

    # 6) Fit final model on ALL data (normalized)
    pipe.fit(X, y)

    # 7) Save model + metadata (portable bundle)
    bundle = {
        "feature_cols": FEATURE_COLS,
        "normalization": {
            "type": "subjectwise_zscore",
            "group_col": "subject_id",
            "eps": 1e-8,
            "std_ddof": 0
        },
        "threshold_global": threshold,
        "oof_metrics": oof_metrics,
        "model_type": "LogisticRegression(liblinear, class_weight=balanced)"
    }

    joblib.dump(pipe, "generic_stress_model.joblib")
    with open("generic_stress_model_metadata.json", "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)

    print("Saved: generic_stress_model.joblib")
    print("Saved: generic_stress_model_metadata.json")


if __name__ == "__main__":
    main()
