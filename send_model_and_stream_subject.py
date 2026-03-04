# send_model_and_stream_subject.py
#
# Usage examples:
#   python3 send_model_and_stream_subject.py --port /dev/ttyUSB0 --subject S17 --worker 0
#   python3 send_model_and_stream_subject.py --port /dev/ttyUSB0 --subject S17 --alternate-workers

import argparse
import time
import serial
import pandas as pd

FEATURE_COLS = [
    "mean_tonic", "tonic_slope", "scr_count", "scr_rate",
    "mean_scr_amp", "phasic_auc", "std_tonic", "max_scr_amp",
    "avg_interval", "raw_std", "mean_abs_derivative", "signal_range"
]

def send_model(ser, blob_path="model_blob_v1.bin"):
    blob = open(blob_path, "rb").read()
    ser.write(f"MODEL {len(blob)}\n".encode("ascii"))
    ser.write(blob)
    ser.flush()
    line = ser.readline().decode("utf-8", errors="replace").strip()
    if not line.startswith("OK MODEL"):
        raise RuntimeError(f"Model upload failed: {line}")
    print("Model upload OK")

def stream_subject(ser, parquet_path, subject, worker_id=0, alternate_workers=False, delay=0.05):
    df = pd.read_parquet(parquet_path)
    df = df[df["subject_id"] == subject].reset_index(drop=True)

    # IMPORTANT: This is a POC; we are streaming precomputed features.
    # If you normalized offline, stream the *raw* features here and let ESP32 normalize online.

    for i, row in df.iterrows():
        wid = (i % 2) if alternate_workers else worker_id
        values = [row[c] for c in FEATURE_COLS]
        csv = ",".join([str(wid)] + [f"{v:.8f}" for v in values])
        ser.write(f"X {csv}\n".encode("ascii"))
        ser.flush()

        resp = ser.readline().decode("utf-8", errors="replace").strip()
        print(resp)
        time.sleep(delay)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", required=True)
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--parquet", default="wesad_eda_dataset.parquet")
    ap.add_argument("--subject", default="S17")
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--alternate-workers", action="store_true")
    ap.add_argument("--delay", type=float, default=0.05)
    ap.add_argument("--blob", default="model_blob_v1.bin")
    args = ap.parse_args()

    ser = serial.Serial(args.port, args.baud, timeout=2)
    time.sleep(2.0)

    # Read startup lines
    for _ in range(3):
        line = ser.readline().decode("utf-8", errors="replace").strip()
        if line:
            print(line)

    send_model(ser, args.blob)
    stream_subject(ser, args.parquet, args.subject, args.worker, args.alternate_workers, args.delay)

if __name__ == "__main__":
    main()
