import numpy as np
import pandas as pd

from sklearn.model_selection import LeaveOneGroupOut, GroupKFold, cross_val_predict
from sklearn.pipeline import Pipeline
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score


def best_threshold_for_f1(y_true, proba, grid=np.linspace(0.05, 0.95, 91)):
    scores = []
    for t in grid:
        y_pred = (proba >= t).astype(int)
        scores.append(f1_score(y_true, y_pred, zero_division=0))
    best_i = int(np.argmax(scores))
    return float(grid[best_i]), float(scores[best_i])


# Load dataset (one row = one window)
df = pd.read_parquet("wesad_eda_dataset.parquet")

feature_cols = [
    "mean_tonic", "tonic_slope", "scr_count", "scr_rate",
    "mean_scr_amp", "phasic_auc", "std_tonic", "max_scr_amp",
    "avg_interval", "raw_std", "mean_abs_derivative", "signal_range"
]

# -----------------------------
# SUBJECT-WISE NORMALIZATION
# -----------------------------
# Z-score each feature within each subject_id (unsupervised; no labels used)
eps = 1e-8
df_norm = df.copy()

for c in feature_cols:
    mu = df_norm.groupby("subject_id")[c].transform("mean")
    sd = df_norm.groupby("subject_id")[c].transform(lambda x: x.std(ddof=0))
    df_norm[c] = (df_norm[c] - mu) / (sd + eps)

# Build arrays from normalized dataframe
X = df_norm[feature_cols].to_numpy(dtype=np.float32)
y = df_norm["label"].to_numpy(dtype=np.int32)
groups = df_norm["subject_id"].to_numpy()

# Model: remove StandardScaler because we already normalized per subject
pipe = Pipeline([
    ("clf", LogisticRegression(
        solver="liblinear",
        class_weight="balanced",
        max_iter=2000,
        random_state=0
    ))
])

logo = LeaveOneGroupOut()
fold_f1 = []
per_subject = {}
per_subject_threshold = {}

for train_idx, test_idx in logo.split(X, y, groups=groups):
    X_train, X_test = X[train_idx], X[test_idx]
    y_train, y_test = y[train_idx], y[test_idx]
    groups_train = groups[train_idx]
    subj = groups[test_idx][0]

    # Inner CV (on TRAIN subjects only) to choose threshold for F1
    n_train_subjects = len(np.unique(groups_train))
    if n_train_subjects < 2:
        t_star = 0.5
    else:
        inner = GroupKFold(n_splits=min(5, n_train_subjects))
        train_proba_cv = cross_val_predict(
            pipe,
            X_train, y_train,
            cv=inner.split(X_train, y_train, groups_train),
            method="predict_proba"
        )[:, 1]
        t_star, _ = best_threshold_for_f1(y_train, train_proba_cv)

    per_subject_threshold[subj] = t_star

    pipe.fit(X_train, y_train)
    test_proba = pipe.predict_proba(X_test)[:, 1]
    y_pred = (test_proba >= t_star).astype(np.int32)

    f1 = f1_score(y_test, y_pred, zero_division=0)
    fold_f1.append(f1)
    per_subject[subj] = f1

    if subj == "S14":
        proba_stress = test_proba[y_test == 1]
        proba_non = test_proba[y_test == 0]
        print("S14 threshold:", t_star)
        print("S14 proba stress:  mean/min/max",
              float(proba_stress.mean()), float(proba_stress.min()), float(proba_stress.max()))
        print("S14 proba nonstr: mean/min/max",
              float(proba_non.mean()), float(proba_non.min()), float(proba_non.max()))

print("LOSO mean F1:", float(np.mean(fold_f1)))
print("LOSO median F1:", float(np.median(fold_f1)))
print("Per-subject F1:", dict(sorted(per_subject.items())))
print("Per-subject threshold:", dict(sorted(per_subject_threshold.items())))
