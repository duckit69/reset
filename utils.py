import numpy as np
import neurokit2 as nk
import pickle
import os


SUBJECTS = ['S2','S3','S4','S5','S6','S7','S8','S9','S10','S11','S13','S14','S15','S16','S17']
DATA_ROOT = r"./data"

def map_to_binary(label_array):
    """
    Map WESAD labels to binary stress (1) / non-stress (0)
    while preserving full timeline alignment.

    WESAD labels:
        0 = undefined / transition
        1 = baseline
        2 = stress
        3 = amusement

    Output:
        y_binary (same length as input)
            1 = stress
            0 = non-stress
           -1 = invalid / undefined
    """

    y_binary = np.full_like(label_array, fill_value=-1, dtype=np.int32)

    # Non-stress
    y_binary[np.isin(label_array, [1, 3])] = 0

    # Stress
    y_binary[label_array == 2] = 1

    print("-" * 50)
    print("WESAD Binary Mapping Summary")
    print(f"Total samples: {len(label_array)}")
    print(f"Valid samples: {np.sum(y_binary != -1)} "
          f"({100*np.mean(y_binary != -1):.1f}%)")
    print(f"Stress samples: {np.sum(y_binary == 1)} "
          f"({100*np.mean(y_binary == 1):.1f}%)")
    print("-" * 50)

    return y_binary

def sync_signal_to_labels(signal, signal_rate_hz, y_binary, label_rate_hz=700):
    """
    Synchronize lower-frequency signal to 700 Hz WESAD labels.

    Parameters:
        signal            : (N,) physiological signal
        signal_rate_hz    : sampling rate of signal (e.g., 64 Hz BVP, 4 Hz EDA)
        y_binary          : binary labels at label_rate_hz
        label_rate_hz     : default 700 Hz (WESAD chest reference)

    Returns:
        signal_labels     : (N,) aligned labels
    """
    # Time (seconds) of each signal sample
    time_indices = np.arange(len(signal)) / signal_rate_hz
    
    # Map to label index
    label_indices = np.round(time_indices * label_rate_hz).astype(int)
    
    # Ensure indices are valid
    label_indices = np.clip(label_indices, 0, len(y_binary) - 1)
    
    # Assign labels
    signal_labels = y_binary[label_indices]
    
    return signal_labels

def create_windows(signal, labels,  window_sec=30, step_sec=15, fs=64, purity_threshold=0.6):
    """
    Create sliding windows with optional purity filtering.

    Parameters:
        signal            : physiological signal
        labels            : aligned binary labels (-1,0,1)
        window_sec        : window length in seconds
        step_sec          : step size in seconds
        fs                : sampling frequency
        purity_threshold  : minimum class ratio required

    Returns:
        X_windows         : (num_windows, window_samples)
        y_windows         : (num_windows,)
    """

    window_samples = int(window_sec * fs)
    step_samples = int(step_sec * fs)

    X_windows = []
    y_windows = []

    for start in range(0, len(signal) - window_samples + 1, step_samples):
        end = start + window_samples

        window_signal = signal[start:end]
        window_labels = labels[start:end]

        # Skip if contains invalid labels
        if np.any(window_labels == -1):
            continue

        stress_ratio = np.mean(window_labels)

        if stress_ratio >= purity_threshold:
            window_label = 1
        elif stress_ratio <= (1 - purity_threshold):
            window_label = 0
        else:
            continue  # ambiguous window → discard

        X_windows.append(window_signal)
        y_windows.append(window_label)

    return np.array(X_windows), np.array(y_windows)

def extract_eda_features(eda_window, fs=4):
    """
    Extract EDA features 
    ------------------------------------------------
    - Window length: 60 seconds
    - Overlap: 50% (30 sec step)
    - Subject-wise normalization (Z-score per subject)
    - Leave-One-Subject-Out (LOSO) validation

    Top Priority Features for Stress Detection:
    -------------------------------------------
    Mean Tonic Level (SCL)
    SCR Count
    Mean SCR Amplitude
    SCR Rate
    Phasic Area (AUC)
    Tonic Slope

    """
    # -----------------------------------------------------------
    # 1. Basic preprocessing
    # -----------------------------------------------------------
    # Ensure 1D numpy array

    eda_window = np.array(eda_window).flatten()

    # Replace NaN and inf values
    eda_window = np.nan_to_num(eda_window, nan=0.0, posinf=0.0, neginf=0.0)

    # -----------------------------------------------------------
    # 2. Decompose into tonic and phasic components
    # -----------------------------------------------------------
    # Tonic  -> slow baseline (Skin Conductance Level)
    # Phasic -> fast SCR responses (sympathetic bursts)
    eda_df = nk.eda_phasic(eda_window, sampling_rate=fs)

    tonic = eda_df["EDA_Tonic"].values
    phasic = eda_df["EDA_Phasic"].values

    # -----------------------------------------------------------
    # 3. Detect SCR peaks from phasic component
    # -----------------------------------------------------------
    peaks, info = nk.eda_peaks(
        phasic,
        sampling_rate=fs,
        method="neurokit",
        amplitude_min=0.01
    )

    scr_binary = peaks.get("SCR_Peaks", None)

    if scr_binary is not None:
        scr_indices = np.where(scr_binary == 1)[0]
        scr_count = len(scr_indices)          # TOP PRIORITY Feature
    else:
        scr_indices = []
        scr_count = 0

    # -----------------------------------------------------------
    # 4. SCR Amplitude Features
    # -----------------------------------------------------------
    # Stress increases amplitude of SCR responses
    scr_amplitudes = info.get("SCR_Amplitude", [])

    if scr_amplitudes is not None and len(scr_amplitudes) > 0:
        scr_amplitudes = np.array(scr_amplitudes)

        # Remove NaNs and inf values
        scr_amplitudes = scr_amplitudes[
            np.isfinite(scr_amplitudes)
        ]

        if len(scr_amplitudes) > 0:
            mean_scr_amp = np.mean(scr_amplitudes)
            max_scr_amp = np.max(scr_amplitudes)
        else:
            mean_scr_amp = 0.0
            max_scr_amp = 0.0
    else:
        mean_scr_amp = 0.0
        max_scr_amp = 0.0

    # SCR rate (peaks per minute)
    window_minutes = len(eda_window) / fs / 60
    scr_rate = scr_count / window_minutes if window_minutes > 0 else 0  # TOP PRIORITY Feature

    # Average interval between SCRs
    if len(scr_indices) > 1:
        avg_interval = np.mean(np.diff(scr_indices)) / fs
    else:
        avg_interval = 0

    # -----------------------------------------------------------
    # 5. Tonic Features
    # -----------------------------------------------------------
    # Mean tonic level reflects overall sympathetic tone
    mean_tonic = np.mean(tonic)               # TOP PRIORITY Feature

    # Tonic variability
    std_tonic = np.std(tonic)

    # Tonic slope (stress often causes upward drift)
    x = np.arange(len(tonic))
    tonic_slope = np.polyfit(x, tonic, 1)[0]  # TOP PRIORITY Feature

    # -----------------------------------------------------------
    # 6. Phasic Energy
    # -----------------------------------------------------------
    # Area under phasic curve = total sympathetic activity
    phasic_auc = np.trapezoid(phasic)             # TOP PRIORITY Feature

    # -----------------------------------------------------------
    # 7. Raw Signal Statistical Features
    # -----------------------------------------------------------
    raw_std = np.std(eda_window)
    mean_abs_derivative = np.mean(np.abs(np.diff(eda_window)))
    signal_range = np.max(eda_window) - np.min(eda_window)

    # -----------------------------------------------------------
    # Final Feature Vector
    # Order chosen by physiological importance
    # -----------------------------------------------------------
    return np.array([
        # ----- Core Stress Features -----
        mean_tonic,
        tonic_slope,
        scr_count,
        scr_rate,
        mean_scr_amp,
        phasic_auc,

        # ----- Secondary Features -----
        std_tonic,
        max_scr_amp,
        avg_interval,

        # ----- Raw Statistical Features -----
        raw_std,
        mean_abs_derivative,
        signal_range
    ])


def process_subject(subject_id):
    """
    Process a single WESAD subject for EDA-based stress classification.

    Pipeline:
    ---------
    1. Load subject .pkl file
    2. Extract wrist EDA signal (4 Hz)
    3. Convert raw labels → binary stress labels
    4. Synchronize 700 Hz labels to 4 Hz EDA timeline
    5. Create sliding windows (RECOMMENDED: 60s window, 30s overlap)
    6. Extract physiological EDA features per window

    IMPORTANT EXPERIMENTAL NOTES (WESAD):
    -------------------------------------
    - Use 60-second windows for stable SCR detection
    - Use 50% overlap (30s step)
    - Apply subject-wise normalization AFTER feature extraction
    - Use Leave-One-Subject-Out (LOSO) validation
    - NEVER randomly split windows across subjects

    Returns:
        X_features : (num_windows, num_features)
        y_labels   : (num_windows,)
    """

    # -----------------------------------------------------------
    # 1. Locate subject directory
    # -----------------------------------------------------------
    subject_dir = os.path.join(DATA_ROOT, subject_id)
    print(f"\nProcessing subject: {subject_id}")
    print(f"Directory: {subject_dir}")

    if not os.path.exists(subject_dir):
        raise FileNotFoundError(f"Subject directory not found: {subject_dir}")

    # -----------------------------------------------------------
    # 2. Find subject .pkl file
    # -----------------------------------------------------------
    subject_pkl = None
    for fname in os.listdir(subject_dir):
        if fname == f"{subject_id}.pkl":
            subject_pkl = os.path.join(subject_dir, fname)
            break

    if subject_pkl is None:
        raise FileNotFoundError(f"{subject_id}.pkl not found in {subject_dir}")

    # -----------------------------------------------------------
    # 3. Load subject data
    # -----------------------------------------------------------
    with open(subject_pkl, "rb") as f:
        data = pickle.load(f, encoding="latin1")

    # -----------------------------------------------------------
    # 4. Extract wrist EDA signal (4 Hz)
    # -----------------------------------------------------------
    # Wrist EDA is recommended for wearable stress detection
    wrist_eda_data = data['signal']['wrist']['EDA']
    wrist_eda_data = np.array(wrist_eda_data).flatten()

    print(f"EDA samples: {len(wrist_eda_data)}")
    print("Sampling rate: 4 Hz (WESAD wrist EDA)")

    # -----------------------------------------------------------
    # 5. Load and convert labels to binary stress/non-stress
    # -----------------------------------------------------------
    # WESAD labels:
    # 0 = undefined
    # 1 = baseline
    # 2 = stress
    # 3 = amusement
    data_labels = data['label']

    # Convert to:
    # 1 = stress | label 2
    # 0 = non-stress | labels 1 and 3
    # -1 = invalid | rest
    cleaned_labels = map_to_binary(data_labels)

    # -----------------------------------------------------------
    # 6. Synchronize 700 Hz labels to 4 Hz EDA timeline
    # -----------------------------------------------------------
    y_label = sync_signal_to_labels(
        signal=wrist_eda_data,
        signal_rate_hz=4,
        y_binary=cleaned_labels
    )

    # -----------------------------------------------------------
    # 7. Create Sliding Windows
    # -----------------------------------------------------------
    # RECOMMENDED FOR WESAD EDA:
    # Window = 60 seconds
    # Step   = 30 seconds (50% overlap)
    # Why?
    # - SCR detection is unstable in short windows
    # - 60s improves physiological reliability

    x_eda_windows, y_eda_labels = create_windows(
        wrist_eda_data,
        y_label,
        window_sec=60,
        step_sec=30,
        fs=4
    )

    print(f"Total windows created: {len(x_eda_windows)}")

    if len(y_eda_labels) > 0:
        stress_ratio = 100 * np.mean(y_eda_labels)
        print(f"Stress windows: {np.sum(y_eda_labels)} / {len(y_eda_labels)} "
              f"({stress_ratio:.1f}%)")

    # Check for single-class problem
    if len(np.unique(y_eda_labels)) < 2:
        print("⚠ Warning: Only one class present in this subject.")

    # -----------------------------------------------------------
    # 8. Extract Features from Each Window
    # -----------------------------------------------------------
    X_features = []

    for window in x_eda_windows:
        feats = extract_eda_features(window)
        X_features.append(feats)

    X_features = np.array(X_features)

    print("Feature matrix shape:", X_features.shape)
    print("Features per window:", X_features.shape[1])

    # -----------------------------------------------------------
    # 9. IMPORTANT: Normalization (DO NOT DO HERE FOR LOSO)
    # -----------------------------------------------------------
    # For proper WESAD evaluation:
    #
    # - When using Leave-One-Subject-Out:
    #     Fit scaler on TRAIN subjects only
    #     Transform test subject separately
    #
    # Example (to be done outside this function):
    #
    # scaler = StandardScaler()
    # X_train = scaler.fit_transform(X_train)
    # X_test  = scaler.transform(X_test)
    #
    # Do NOT fit scaler on test subject!

    return X_features, y_eda_labels

def build_wesad_eda_dataset_parquet(output_path="wesad_eda_dataset.parquet"):
    """
    Build the final WESAD EDA dataset (window-level) and save it in Parquet format.

    Dataset definition:
    -------------------
    - One row = one 60s EDA window
    - Columns:
        * subject_id : subject identifier (for LOSO)
        * 12 EDA feature columns
        * label      : binary stress label (0 = non-stress, 1 = stress)

    IMPORTANT:
    ----------
    - No normalization is applied here (required for LOSO)
    - Feature extraction is done per subject via process_subject()
    - Subject identity is preserved for correct evaluation

    Parameters:
    -----------
    subjects : list
        List of subject IDs (e.g. ['S2', 'S3', ...])
    output_path : str
        Path where the Parquet file will be saved

    Returns:
    --------
    df : pandas.DataFrame
        Final dataset dataframe (also saved to disk)
    """

    # ------------------------------------------------------------------
    # Feature names MUST match extract_eda_features() order exactly
    # ------------------------------------------------------------------
    feature_names = [
        "mean_tonic",
        "tonic_slope",
        "scr_count",
        "scr_rate",
        "mean_scr_amp",
        "phasic_auc",
        "std_tonic",
        "max_scr_amp",
        "avg_interval",
        "raw_std",
        "mean_abs_derivative",
        "signal_range"
    ]

    all_rows = []  # will store one dict per window

    # ------------------------------------------------------------------
    # Iterate over subjects
    # ------------------------------------------------------------------
    for subject_id in SUBJECTS:
        print(f"\nBuilding dataset → Subject {subject_id}")

        # Extract features and labels for this subject
        X_features, y_labels = process_subject(subject_id)

        # Sanity check
        assert X_features.shape[0] == len(y_labels), \
            "Mismatch between features and labels"

        # ------------------------------------------------------------------
        # Convert each window into one dataframe row
        # ------------------------------------------------------------------
        for i in range(X_features.shape[0]):
            row = {
                "subject_id": subject_id,
                "label": int(y_labels[i])
            }

            # Add feature columns
            for j, feat_name in enumerate(feature_names):
                row[feat_name] = float(X_features[i, j])

            all_rows.append(row)

    # ------------------------------------------------------------------
    # Create final dataframe
    # ------------------------------------------------------------------
    import pandas as pd
    df = pd.DataFrame(all_rows)

    # Reorder columns (clean & explicit)
    df = df[["subject_id"] + feature_names + ["label"]]

    # ------------------------------------------------------------------
    # Save to Parquet (lossless, fast, reproducible)
    # ------------------------------------------------------------------
    df.to_parquet(output_path, index=False)

    print("\n✅ Dataset successfully built")
    print(f"Total windows: {len(df)}")
    print(f"Subjects: {df['subject_id'].nunique()}")
    print(f"Saved to: {output_path}")

    return df

def validate_wesad_dataset(df):
    """
    Perform sanity checks on the final WESAD EDA dataset.

    Checks:
    -------
    1. Missing values (NaN)
    2. Infinite values
    3. Constant (zero-variance) features
    4. Near-zero variance features
    5. Basic descriptive statistics

    Assumes:
    --------
    - 'subject_id' column exists
    - 'label' column exists
    """

    print("=" * 60)
    print("DATASET VALIDATION REPORT")
    print("=" * 60)

    # ---------------------------------------------------------
    # Separate feature columns
    # ---------------------------------------------------------
    feature_cols = [
        col for col in df.columns
        if col not in ["subject_id", "label"]
    ]

    X = df[feature_cols]

    # ---------------------------------------------------------
    # 1. Check NaNs
    # ---------------------------------------------------------
    nan_counts = X.isna().sum()
    total_nans = nan_counts.sum()

    print("\n[1] Missing Values (NaN)")
    print("Total NaNs:", total_nans)

    if total_nans > 0:
        print("NaNs per feature:")
        print(nan_counts[nan_counts > 0])
    else:
        print("No NaN values detected.")

    # ---------------------------------------------------------
    # 2. Check Infinite values
    # ---------------------------------------------------------
    inf_mask = np.isinf(X.values)
    total_infs = np.sum(inf_mask)

    print("\n[2] Infinite Values")
    print("Total infinite values:", total_infs)

    if total_infs > 0:
        print("⚠ Infinite values detected.")
    else:
        print("No infinite values detected.")

    # ---------------------------------------------------------
    # 3. Zero-variance (constant) features
    # ---------------------------------------------------------
    variances = X.var()
    constant_features = variances[variances == 0].index.tolist()

    print("\n[3] Constant Features (Zero Variance)")
    if len(constant_features) > 0:
        print("⚠ Constant features found:")
        print(constant_features)
    else:
        print("No constant features detected.")

    # ---------------------------------------------------------
    # 4. Near-zero variance features
    # ---------------------------------------------------------
    near_zero_features = variances[variances < 1e-6].index.tolist()

    print("\n[4] Near-Zero Variance Features")
    if len(near_zero_features) > 0:
        print("⚠ Near-zero variance features:")
        print(near_zero_features)
    else:
        print("No near-zero variance features detected.")

    # ---------------------------------------------------------
    # 5. Descriptive statistics
    # ---------------------------------------------------------
    print("\n[5] Feature Distribution Summary")
    print(X.describe())

    print("\nValidation Complete.")
    print("=" * 60)

def print_labels_per_subject(df):
    labels_per_subject = {
        subj: df.loc[df["subject_id"] == subj, "label"].to_numpy()
        for subj in df["subject_id"].unique()
    }

    for subj, labels in labels_per_subject.items():   # iterate over both key and value
        print(f"Subject: {subj}")
        print(f'All labels: {len(labels)}')
        print(f'Stress: {np.sum(labels)}')
        print(f'Non-Stress: {len(labels) - np.sum(labels)}')
        print()  # blank line for readability