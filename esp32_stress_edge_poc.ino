/*
  esp32_stress_edge_poc.ino

  POC Edge workflow (UART):
  - Receive model_blob_v1.bin over Serial in a framed packet.
  - Parse blob header + TLVs; extract:
      weights[12], bias, threshold, feature list (optional), normalization JSON (optional)
  - Then receive feature rows as CSV:
      worker_id,f1,f2,...,f12
    Maintain per-worker running normalization (Welford) and run logistic regression.

  Serial protocol (simple, robust):
  A) Model upload:
     PC -> ESP32:  "MODEL <N>\n"      (ASCII header, N = number of bytes)
                  then N raw bytes (the model blob)
     ESP32 -> PC: "OK MODEL\n"  or "ERR ...\n"

  B) Streaming features:
     PC -> ESP32:  "X <worker_id>,<f1>,...,<f12>\n"
     ESP32 -> PC:  "Y <worker_id>,<prob>,<pred>,<lat_us>\n"

  Notes:
  - Designed for 2 workers simultaneously: worker_id must be 0 or 1.
  - Uses online z-score (running mean/std) per worker, since offline subject z-score
    was important in your pipeline. [file:1]
*/

#include <Arduino.h>
#include <math.h>
#include <stdint.h>

// ---------- Configuration ----------
static const uint32_t SERIAL_BAUD = 115200;
static const int N_FEATURES_MAX = 12;
static const int N_WORKERS = 2;

static const uint8_t MAGIC_STRS[4] = {'S','T','R','S'};
static const uint8_t BLOB_VERSION = 1;

// TLV types (must match your export_model_blob.py)
static const uint8_t TYPE_FEATURES  = 0x01;
static const uint8_t TYPE_NORM_JSON = 0x02;
static const uint8_t TYPE_WEIGHTS   = 0x10;
static const uint8_t TYPE_BIAS      = 0x11;
static const uint8_t TYPE_THRESHOLD = 0x12;

// ---------- FORWARD STRUCTS ----------
struct Model;  // Forward decl
struct RunningNorm;  // Forward decl

// ---------- Little-endian helpers  ----------
static uint16_t read_u16_le(const uint8_t* p);
static uint32_t read_u32_le(const uint8_t* p);
static float read_f32_le(const uint8_t* p);

// ---------- Math ----------
static float sigmoid_fast(float x);
static float lr_predict_proba(const Model* m, const float* z);

// ---------- Little-endian helpers ----------
static uint16_t read_u16_le(const uint8_t* p) {
  return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}
static uint32_t read_u32_le(const uint8_t* p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static float read_f32_le(const uint8_t* p) {
  float v;
  memcpy(&v, p, sizeof(float));
  return v;
}

// ---------- Model state ----------
struct Model {
  bool loaded = false;
  uint8_t n_features = 0;
  float w[N_FEATURES_MAX];
  float b = 0.0f;
  float threshold = 0.5f;
};

static Model g_model;

// ---------- Per-worker running normalization (Welford) ----------
struct RunningNorm {
  uint32_t n = 0;
  float mean[N_FEATURES_MAX];
  float m2[N_FEATURES_MAX];

  void reset(uint8_t nf) {
    n = 0;
    for (int i = 0; i < nf; i++) {
      mean[i] = 0.0f;
      m2[i] = 0.0f;
    }
  }

  void update_and_zscore(const float* x, float* z, uint8_t nf, float eps=1e-8f) {
    n += 1;
    for (int i = 0; i < nf; i++) {
      float delta = x[i] - mean[i];
      mean[i] += delta / (float)n;
      float delta2 = x[i] - mean[i];
      m2[i] += delta * delta2;

      if (n < 2) {
        z[i] = 0.0f;
      } else {
        float var = m2[i] / (float)n;         // ddof=0
        float std = sqrtf(var + eps);
        z[i] = (x[i] - mean[i]) / std;
      }
    }
  }
};

static RunningNorm g_norm[N_WORKERS];

// ---------- Math ----------
static float sigmoidf_fast(float x) {
  return 1.0f / (1.0f + expf(-x));
}

static float lr_predict_proba(const Model& m, const float* z) {
  float s = m.b;
  for (int i = 0; i < m.n_features; i++) s += m.w[i] * z[i];
  return sigmoidf_fast(s);
}


// ---------- Parsing the model blob ----------
static bool parse_model_blob(const uint8_t* buf, size_t len, String& err) {
  if (len < 32) { err = "blob too small"; return false; }

  // Header layout per exporter:
  // 0..3 magic
  // 4 version
  // 5 flags
  // 6 n_features
  // 7 reserved
  // 8 seq (u32)
  // 12 timestamp (u32)
  // 16 payload_len (u32)
  // 20 crc32_payload (u32)   (ignored in POC; you can add CRC later)
  // 24 crc32_header (u32)    (ignored in POC)
  // 28 reserved2 (u32)

  if (memcmp(buf + 0, MAGIC_STRS, 4) != 0) { err = "bad magic"; return false; }
  uint8_t version = buf[4];
  if (version != BLOB_VERSION) { err = "bad version"; return false; }
  uint8_t nf = buf[6];
  if (nf == 0 || nf > N_FEATURES_MAX) { err = "bad n_features"; return false; }

  uint32_t payload_len = read_u32_le(buf + 16);
  if (32 + payload_len > len) { err = "payload_len exceeds buffer"; return false; }

  // Parse TLVs
  size_t p = 32;
  size_t end = 32 + payload_len;

  bool gotW=false, gotB=false, gotT=false;
  float wtmp[N_FEATURES_MAX];
  float btmp=0.0f, ttmp=0.5f;

  while (p + 3 <= end) {
    uint8_t t = buf[p];
    uint16_t L = read_u16_le(buf + p + 1);
    p += 3;
    if (p + L > end) { err = "tlv length overflow"; return false; }

    if (t == TYPE_WEIGHTS) {
      if (L != (uint16_t)(nf * 4)) { err = "weights wrong length"; return false; }
      for (int i = 0; i < nf; i++) wtmp[i] = read_f32_le(buf + p + i*4);
      gotW = true;
    } else if (t == TYPE_BIAS) {
      if (L != 4) { err = "bias wrong length"; return false; }
      btmp = read_f32_le(buf + p);
      gotB = true;
    } else if (t == TYPE_THRESHOLD) {
      if (L != 4) { err = "threshold wrong length"; return false; }
      ttmp = read_f32_le(buf + p);
      gotT = true;
    } else {
      // Ignore unknown TLVs for forward compatibility (features, norm_json, etc.)
    }

    p += L;
  }

  if (!(gotW && gotB && gotT)) { err = "missing W/B/T"; return false; }

  // Commit to global model
  g_model.n_features = nf;
  for (int i = 0; i < nf; i++) g_model.w[i] = wtmp[i];
  g_model.b = btmp;
  g_model.threshold = ttmp;
  g_model.loaded = true;

  // Reset worker normalizers
  for (int k = 0; k < N_WORKERS; k++) g_norm[k].reset(nf);

  return true;
}

// ---------- Serial receive helpers ----------
static bool read_line(String& line, uint32_t timeout_ms=5000) {
  uint32_t start = millis();
  line = "";
  while (millis() - start < timeout_ms) {
    while (Serial.available()) {
      char c = (char)Serial.read();
      if (c == '\n') return true;
      if (c != '\r') line += c;
    }
    delay(1);
  }
  return false;
}

static bool read_exact(uint8_t* dst, size_t n, uint32_t timeout_ms=5000) {
  uint32_t start = millis();
  size_t got = 0;
  while (got < n && (millis() - start < timeout_ms)) {
    int a = Serial.available();
    if (a > 0) {
      int r = Serial.readBytes((char*)(dst + got), n - got);
      got += (size_t)r;
    } else {
      delay(1);
    }
  }
  return got == n;
}

// ---------- Setup / Loop ----------
void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(200);
  Serial.println("READY");
  Serial.println("Send: MODEL <N> then N raw bytes");
  Serial.println("Then: X <worker_id>,f1..f12");
}

static void handle_model_upload(const String& line) {
  // Expect: "MODEL <N>"
  int sp = line.indexOf(' ');
  if (sp < 0) { Serial.println("ERR MODEL header"); return; }
  String nstr = line.substring(sp + 1);
  uint32_t N = (uint32_t)nstr.toInt();
  if (N < 32 || N > 4096) { Serial.println("ERR MODEL size"); return; } // 4KB limit for POC

  static uint8_t blob[4096];
  if (!read_exact(blob, N, 8000)) { Serial.println("ERR MODEL bytes"); return; }

  String err;
  bool ok = parse_model_blob(blob, N, err);
  if (!ok) {
    Serial.print("ERR ");
    Serial.println(err);
    return;
  }
  Serial.println("OK MODEL");
}

static void handle_feature_line(const String& line) {
  if (!g_model.loaded) { Serial.println("ERR no_model"); return; }

  // Expect: "X <worker_id>,f1,...,f12"
  if (!line.startsWith("X ")) { Serial.println("ERR bad_X"); return; }
  String csv = line.substring(2);

  // Parse worker_id
  int comma = csv.indexOf(',');
  if (comma < 0) { Serial.println("ERR csv"); return; }
  int worker_id = csv.substring(0, comma).toInt();
  if (worker_id < 0 || worker_id >= N_WORKERS) { Serial.println("ERR worker_id"); return; }

  float x[N_FEATURES_MAX];
  float z[N_FEATURES_MAX];

  // Parse 12 floats
  int idx = comma + 1;
  for (int i = 0; i < g_model.n_features; i++) {
    int next = csv.indexOf(',', idx);
    String token;
    if (next < 0) {
      token = csv.substring(idx);
    } else {
      token = csv.substring(idx, next);
    }
    x[i] = token.toFloat();
    if (next < 0 && i != g_model.n_features - 1) { Serial.println("ERR nf"); return; }
    idx = next + 1;
  }

  uint32_t t0 = micros();
  g_norm[worker_id].update_and_zscore(x, z, g_model.n_features, 1e-8f);
  float p = lr_predict_proba(g_model, z);
  int pred = (p >= g_model.threshold) ? 1 : 0;
  uint32_t dt = micros() - t0;

  Serial.print("Y ");
  Serial.print(worker_id);
  Serial.print(",");
  Serial.print(p, 6);
  Serial.print(",");
  Serial.print(pred);
  Serial.print(",");
  Serial.println(dt);
}

void loop() {
  String line;
  if (!read_line(line, 600000)) return; // wait up to 10 minutes

  if (line.startsWith("MODEL ")) {
    handle_model_upload(line);
  } else if (line.startsWith("X ")) {
    handle_feature_line(line);
  } else {
    Serial.println("ERR unknown_cmd");
  }
}
