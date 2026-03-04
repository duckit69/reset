# Exports a compact, card-friendly binary blob from:
# - generic_stress_model.joblib
# - generic_stress_model_metadata.json
#
# Output:
# - model_blob_v1.bin  (binary blob to write to DESFire EV3)
# - model_blob_v1.json (human-readable summary + offsets)
#
# Blob v1 format (little-endian):
#   Header (fixed 32 bytes):
#     0  : 4   magic = b"STRS"
#     4  : 1   version = 1
#     5  : 1   flags (bit0=subjectwise_zscore)
#     6  : 1   n_features (uint8)
#     7  : 1   reserved
#     8  : 4   seq (uint32) monotonically increasing
#     12 : 4   timestamp_unix (uint32) (0 if unknown)
#     16 : 4   payload_len (uint32)
#     20 : 4   crc32_payload (uint32)
#     24 : 4   crc32_header (uint32) (crc of bytes 0..23)
#     28 : 4   reserved2
#
#   Payload (TLV sequence):
#     TLV: [type:uint8][len:uint16][value:len bytes]
#     type 0x01: feature name list, UTF-8, joined by '\n'
#     type 0x02: normalization JSON (utf-8)
#     type 0x10: weights float32 little-endian, length = n_features
#     type 0x11: bias float32 little-endian, length = 1
#     type 0x12: threshold float32 little-endian, length = 1
#
# Notes:
# - We keep JSON strings for schema/normalization for POC simplicity.
# - Model math lives in weights/bias/threshold, so inference does not need sklearn.

import json
import time
import zlib
import struct
from pathlib import Path

import numpy as np
import joblib


MAGIC = b"STRS"
VERSION = 1

TYPE_FEATURES = 0x01
TYPE_NORM_JSON = 0x02
TYPE_WEIGHTS = 0x10
TYPE_BIAS = 0x11
TYPE_THRESHOLD = 0x12


def tlv(t: int, value: bytes) -> bytes:
    if not (0 <= t <= 255):
        raise ValueError("TLV type must fit in uint8")
    if len(value) > 65535:
        raise ValueError("TLV value too large for uint16 length")
    return struct.pack("<BH", t, len(value)) + value


def load_model_and_metadata(model_path: str, metadata_path: str):
    model = joblib.load(model_path)
    with open(metadata_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    return model, meta


def extract_lr_params(pipe) -> tuple[np.ndarray, float]:
    # Pipeline can be just ("clf", LogisticRegression) or more steps.
    if hasattr(pipe, "named_steps"):
        if "clf" in pipe.named_steps:
            clf = pipe.named_steps["clf"]
        else:
            clf = list(pipe.named_steps.values())[-1]
    else:
        clf = pipe

    if not hasattr(clf, "coef_") or not hasattr(clf, "intercept_"):
        raise ValueError("Classifier does not look like fitted LogisticRegression (missing coef_/intercept_)")

    w = np.asarray(clf.coef_, dtype=np.float32)
    b = np.asarray(clf.intercept_, dtype=np.float32)

    if w.ndim != 2 or w.shape[0] != 1:
        raise ValueError(f"Expected binary LogisticRegression with coef_.shape=(1,n), got {w.shape}")
    if b.shape != (1,):
        raise ValueError(f"Expected intercept_.shape=(1,), got {b.shape}")

    return w.reshape(-1), float(b[0])


def build_payload(meta: dict, weights: np.ndarray, bias: float, threshold: float) -> tuple[bytes, dict]:
    feature_cols = meta.get("feature_cols")
    if not feature_cols or not isinstance(feature_cols, list):
        raise ValueError("metadata.json must contain feature_cols list")

    n_features = len(feature_cols)
    if weights.shape[0] != n_features:
        raise ValueError(f"Weight length {weights.shape[0]} != n_features {n_features}")

    norm = meta.get("normalization", {})
    features_blob = ("\n".join(feature_cols)).encode("utf-8")
    norm_blob = json.dumps(norm, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    weights_blob = weights.astype("<f4", copy=False).tobytes()
    bias_blob = np.array([bias], dtype="<f4").tobytes()
    thr_blob = np.array([threshold], dtype="<f4").tobytes()

    payload = b"".join([
        tlv(TYPE_FEATURES, features_blob),
        tlv(TYPE_NORM_JSON, norm_blob),
        tlv(TYPE_WEIGHTS, weights_blob),
        tlv(TYPE_BIAS, bias_blob),
        tlv(TYPE_THRESHOLD, thr_blob),
    ])

    info = {
        "n_features": n_features,
        "feature_cols": feature_cols,
        "normalization": norm,
        "payload_tlv_types": [TYPE_FEATURES, TYPE_NORM_JSON, TYPE_WEIGHTS, TYPE_BIAS, TYPE_THRESHOLD],
        "sizes": {
            "features_utf8_bytes": len(features_blob),
            "norm_json_bytes": len(norm_blob),
            "weights_bytes": len(weights_blob),
            "bias_bytes": len(bias_blob),
            "threshold_bytes": len(thr_blob),
            "payload_bytes": len(payload),
        }
    }
    return payload, info


def build_header(flags: int, n_features: int, seq: int, ts_unix: int, payload: bytes) -> bytes:
    payload_len = len(payload)
    crc_payload = zlib.crc32(payload) & 0xFFFFFFFF

    header_0_23 = struct.pack(
        "<4sBBBBIII",
        MAGIC,
        VERSION,
        flags & 0xFF,
        n_features & 0xFF,
        0,              # reserved
        seq & 0xFFFFFFFF,
        ts_unix & 0xFFFFFFFF,
        payload_len & 0xFFFFFFFF,
    )
    # header_0_23 is 4 + 1 + 1 + 1 + 1 + 4 + 4 + 4 = 20 bytes.
    # We still need crc_payload (4 bytes) to reach bytes 0..23.
    header_0_23 += struct.pack("<I", crc_payload)

    crc_header = zlib.crc32(header_0_23) & 0xFFFFFFFF
    header = header_0_23 + struct.pack("<I", crc_header) + struct.pack("<I", 0)

    if len(header) != 32:
        raise RuntimeError(f"Header size mismatch: {len(header)} bytes (expected 32)")
    return header


def main():
    model_path = "generic_stress_model.joblib"
    metadata_path = "generic_stress_model_metadata.json"

    out_bin = Path("model_blob_v1.bin")
    out_json = Path("model_blob_v1.json")

    model, meta = load_model_and_metadata(model_path, metadata_path)

    weights, bias = extract_lr_params(model)
    threshold = float(meta.get("threshold_global"))
    if not np.isfinite(threshold):
        raise ValueError("metadata.json missing/invalid threshold_global")

    norm = meta.get("normalization", {})
    flags = 0
    if norm.get("type") == "subjectwise_zscore":
        flags |= 0x01

    payload, info = build_payload(meta, weights, bias, threshold)

    seq = int(time.time())  # POC: use time as generation counter
    ts_unix = int(time.time())

    header = build_header(flags=flags, n_features=info["n_features"], seq=seq, ts_unix=ts_unix, payload=payload)
    blob = header + payload

    out_bin.write_bytes(blob)

    summary = {
        "format": "model_blob_v1",
        "header_bytes": 32,
        "total_bytes": len(blob),
        "seq": seq,
        "timestamp_unix": ts_unix,
        "flags": flags,
        "threshold_global": threshold,
        "bias": bias,
        "weights": weights.tolist(),
        "info": info,
        "crc32_payload": struct.unpack_from("<I", header, 20)[0],
        "crc32_header": struct.unpack_from("<I", header, 24)[0],
    }
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("Wrote:", str(out_bin), f"({len(blob)} bytes)")
    print("Wrote:", str(out_json))


if __name__ == "__main__":
    main()
