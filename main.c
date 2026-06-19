// ============================================================
//   LIR425 — TCS230 | MQTT + NTP + Detección de Color
//   Lógica de Precision Basada en Tiempos de Pulso (Inversa)
//   Calibración Remota por MQTT y Almacenamiento en Flash (NVS)
// ============================================================

#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <time.h>
#include <math.h>
#include <Preferences.h>
#include <ESP32Servo.h>

// ── Credenciales ─────────────────────────────────────────────────
const char* SSID      = "iPhoneMar";
const char* PASS      = "mar88888";
const char* MQTT_HOST = "172.20.10.3";
const int   MQTT_PORT = 1883;

const char* TOPIC_PUB = "lab/lir425/color";
const char* TOPIC_SUB = "lab/lir425/color/cmd";

const long  GMT_OFFSET = -21600;
const int   DST_OFFSET = 0;
const char* NTP_SERVER = "pool.ntp.org";

// ── Pines TCS230 ──────────────────────────────────────────────────
#define S0_PIN  25
#define S1_PIN  26
#define S2_PIN  27
#define S3_PIN  14
#define OUT_PIN 34

#define SAMPLES 15

// ── Pines del servo ───────────────────────────────────────────────
#define SERVO_PIN 13

// ── Pines del motorreductor (driver tipo L298N) ────────────────────
#define MOTOR_IN1_PIN 4
#define MOTOR_IN2_PIN 5
#define MOTOR_PWM_PIN  2

// ── Parámetros del ciclo servo + motor ─────────────────────────────
const int   SERVO_MOVE_DELAY_MS = 700;   // Espera para que el servo complete el giro

// Configuración del motor: MÁXIMA VELOCIDAD y duración de 500ms
unsigned long MOTOR_ON_MS     = 500;   
const int     MOTOR_SPEED_PWM = 180;   // ¡Velocidad al máximo (0-255)!

// ── Modo de calibración aislado de servo y motor ───────────────────
#define MODO_CALIBRACION_ACTUADORES 0

// ── Configuración del canal PWM (LEDC) del motorreductor ───────────
const int MOTOR_PWM_CHANNEL    = 2;
const int MOTOR_PWM_FREQ       = 5000;   
const int MOTOR_PWM_RESOLUTION = 8;      

// ── Límites de calibración por tiempo de pulso (µs) ──────────────
long R_WHITE = 15,  R_BLACK = 130;
long G_WHITE = 18,  G_BLACK = 140;
long B_WHITE = 12,  B_BLACK = 110;

// ── Objetos globales ──────────────────────────────────────────────
WiFiClient   wifiClient;
PubSubClient mqttClient(wifiClient);
Preferences  preferences;
Servo        cubeServo;

// Variable global para controlar los pasos del servo
int posicionActualServo = 0; 

struct ColorRef { const char* name; uint8_t r, g, b; };

// ── PALETA — 6 colores Cubo Rubik ────────────────────────────────
const ColorRef PALETTE[] = {
  { "BLANCO",   230, 225, 230 },  
  { "ROJO",     225,  25,  25 },  
  { "NARANJA",  225, 105,  20 },  
  { "AMARILLO", 230, 220,  15 },  
  { "VERDE",     35, 200,  45 },  
  { "AZUL",      25,  55, 215 },  
};
const int PALETTE_SIZE = 6;

// ============================================================
//   Medición de ancho de pulso (µs)
// ============================================================
long measurePulseWidth() {
  long s[SAMPLES];
  for (int i = 0; i < SAMPLES; i++) {
    long period = pulseIn(OUT_PIN, LOW, 50000);
    s[i] = (period > 0) ? period : 50000L;
  }
  for (int i = 0; i < SAMPLES - 1; i++)
    for (int j = 0; j < SAMPLES - i - 1; j++)
      if (s[j] > s[j+1]) { long t = s[j]; s[j] = s[j+1]; s[j+1] = t; }
  return s[SAMPLES / 2];
}

long readChannel(int s2, int s3) {
  digitalWrite(S2_PIN, s2);
  digitalWrite(S3_PIN, s3);
  delay(20);
  return measurePulseWidth();
}

// ============================================================
//   Normalización inversa
// ============================================================
uint8_t normChannel(long v, long w, long b) {
  if (v <= w) return 255;
  if (v >= b) return 0;
  return (uint8_t)((float)(b - v) * 255.0f / (float)(b - w));
}

// ============================================================
//   Detección de Color (Distancia Euclidiana)
// ============================================================
const ColorRef* detectColor(uint8_t r, uint8_t g, uint8_t b) {
  const ColorRef* best = &PALETTE[0];
  float minDist = 1e9;
  
  for (int i = 0; i < PALETTE_SIZE; i++) {
    float dr = (r - PALETTE[i].r);
    float dg = (g - PALETTE[i].g);
    float db = (b - PALETTE[i].b);
    
    float dist = (dr * dr) + (dg * dg) + (db * db);
    
    if (dist < minDist) { 
      minDist = dist; 
      best = &PALETTE[i]; 
    }
  }
  return best;
}

// ============================================================
//   NVS — Almacenamiento Flash
// ============================================================
void cargarCalibracion() {
  preferences.begin("tcs_pulse", true);
  R_WHITE = preferences.getLong("rw", 15);  R_BLACK = preferences.getLong("rb", 130);
  G_WHITE = preferences.getLong("gw", 18);  G_BLACK = preferences.getLong("gb", 140);
  B_WHITE = preferences.getLong("bw", 12);  B_BLACK = preferences.getLong("bb", 110);
  preferences.end();
  Serial.printf("[NVS] Cal cargada → R[%ld,%ld] G[%ld,%ld] B[%ld,%ld]\n",
                R_WHITE, R_BLACK, G_WHITE, G_BLACK, B_WHITE, B_BLACK);
}

void guardarCalibracion() {
  preferences.begin("tcs_pulse", false);
  preferences.putLong("rw", R_WHITE); preferences.putLong("rb", R_BLACK);
  preferences.putLong("gw", G_WHITE); preferences.putLong("gb", G_BLACK);
  preferences.putLong("bw", B_WHITE); preferences.putLong("bb", B_BLACK);
  preferences.end();
  Serial.println("[NVS] Calibración guardada en Flash.");
}

// ============================================================
//   Callback MQTT
// ============================================================
void mqttCallback(char* topic, byte* payload, unsigned int length) {
  String cmd = "";
  for (unsigned int i = 0; i < length; i++) cmd += (char)payload[i];
  cmd.trim(); cmd.toUpperCase();

  if (cmd == "WHITE") {
    Serial.println("[CAL] Midiendo referencia BLANCA...");
    R_WHITE = readChannel(LOW, LOW);
    G_WHITE = readChannel(HIGH, HIGH);
    B_WHITE = readChannel(LOW, HIGH);
    Serial.printf("[CAL] Blancos (µs): R=%ld  G=%ld  B=%ld\n", R_WHITE, G_WHITE, B_WHITE);
    guardarCalibracion();
  }
  else if (cmd == "BLACK") {
    Serial.println("[CAL] Midiendo referencia NEGRA...");
    R_BLACK = readChannel(LOW, LOW);
    G_BLACK = readChannel(HIGH, HIGH);
    B_BLACK = readChannel(LOW, HIGH);
    Serial.printf("[CAL] Negros (µs): R=%ld  G=%ld  B=%ld\n", R_BLACK, G_BLACK, B_BLACK);
    guardarCalibracion();
  }
}

// ============================================================
//   Reconexión MQTT y WiFi
// ============================================================
void reconnectMQTT() {
  int intentos = 0;
  while (!mqttClient.connected() && intentos < 5) {
    Serial.printf("[MQTT] Intento %d/5...", ++intentos);
    if (mqttClient.connect("ESP32_TCS230_LIR425")) {
      Serial.println(" OK");
      mqttClient.subscribe(TOPIC_SUB);
    } else {
      Serial.printf(" Fallo (estado=%d). Esperando 2 s...\n", mqttClient.state());
      delay(2000);
    }
  }
}

void conectarWiFi() {
  WiFi.begin(SSID, PASS);
  Serial.printf("[WiFi] Conectando a '%s'", SSID);
  int t = 0;
  while (WiFi.status() != WL_CONNECTED) {
    delay(500); Serial.print(".");
    if (++t > 30) {
      ESP.restart();
    }
  }
  Serial.printf("\n[WiFi] Conectado. IP: %s\n", WiFi.localIP().toString().c_str());
}

// ============================================================
//   Control del Motorreductor
// ============================================================
void motorAdelante(int velocidad) {
  digitalWrite(MOTOR_IN1_PIN, HIGH);
  digitalWrite(MOTOR_IN2_PIN, LOW);
  ledcWrite(MOTOR_PWM_CHANNEL, velocidad);
}

void motorDetener() {
  digitalWrite(MOTOR_IN1_PIN, LOW);
  digitalWrite(MOTOR_IN2_PIN, LOW);
  ledcWrite(MOTOR_PWM_CHANNEL, 0);
}

#if MODO_CALIBRACION_ACTUADORES
void calibracionLoop() {
  Serial.println("\n[CAL-SERVO] Avanzando 90 grados...");
  posicionActualServo += 90;
  if (posicionActualServo > 270) posicionActualServo = 0;
  cubeServo.write(posicionActualServo);
  delay(1500);

  Serial.printf("[CAL-MOTOR] Girando motor a PWM=%d durante %lu ms...\n", MOTOR_SPEED_PWM, MOTOR_ON_MS);
  motorAdelante(MOTOR_SPEED_PWM);
  delay(MOTOR_ON_MS);
  motorDetener();
  delay(2000);
}
#endif

// ============================================================
//   CICLO ACTUALIZADO: Avance de 90° + Motor 500ms
// ============================================================
void cicloServoMotor() {
  Serial.println("[CICLO] Iniciando secuencia de giro...");

  // 1) Incrementar la posición en pasos de 90 grados
  posicionActualServo += 90;

  // Si pasa de 270 grados, regresa a la posición inicial (0°)
  // NOTA: Si tu servo es de 180° estándar, cambia el límite de abajo a '180'
  if (posicionActualServo > 270) { 
    posicionActualServo = 0;
  }

  Serial.printf("[SERVO] Moviendo a %d°\n", posicionActualServo);
  cubeServo.write(posicionActualServo);
  delay(SERVO_MOVE_DELAY_MS);

  // 2) Activar el motorreductor exactamente 500 ms a velocidad máxima
  Serial.printf("[MOTOR] Girando durante %lu ms a velocidad %d/255...\n", MOTOR_ON_MS, MOTOR_SPEED_PWM);
  motorAdelante(MOTOR_SPEED_PWM);
  delay(MOTOR_ON_MS);
  motorDetener();
  Serial.println("[MOTOR] Motorreductor detenido.\n");
}

// ============================================================
//   setup()
// ============================================================
void setup() {
  Serial.begin(115200);
  delay(500);

  pinMode(S0_PIN, OUTPUT); pinMode(S1_PIN, OUTPUT);
  pinMode(S2_PIN, OUTPUT); pinMode(S3_PIN, OUTPUT);
  pinMode(OUT_PIN, INPUT);

  digitalWrite(S0_PIN, HIGH);
  digitalWrite(S1_PIN, LOW); 

  // Inicialización del servo con un rango de pulsos más estable (1000-2000)
  ESP32PWM::allocateTimer(0);
  cubeServo.setPeriodHertz(50);          
  cubeServo.attach(SERVO_PIN, 1000, 2000); // Rango seguro para mitigar cascabaleo
  cubeServo.write(posicionActualServo);                    

  // Inicialización del motorreductor
  pinMode(MOTOR_IN1_PIN, OUTPUT);
  pinMode(MOTOR_IN2_PIN, OUTPUT);
  ledcSetup(MOTOR_PWM_CHANNEL, MOTOR_PWM_FREQ, MOTOR_PWM_RESOLUTION);
  ledcAttachPin(MOTOR_PWM_PIN, MOTOR_PWM_CHANNEL);
  motorDetener();

#if MODO_CALIBRACION_ACTUADORES
  Serial.println("\n=== MODO CALIBRACIÓN DE ACTUADORES ACTIVO ===");
  return;
#endif

  cargarCalibracion();
  conectarWiFi();

  configTime(GMT_OFFSET, DST_OFFSET, NTP_SERVER);
  struct tm ti;
  Serial.print("[NTP] Sincronizando");
  while (!getLocalTime(&ti)) { delay(500); Serial.print("."); }
  Serial.println(" OK");

  mqttClient.setServer(MQTT_HOST, MQTT_PORT);
  mqttClient.setCallback(mqttCallback);
  reconnectMQTT();

  Serial.println("\n=== Dispositivo listo — TCS230 LIR425 ===\n");
}

// ============================================================
//   loop()
// ============================================================
void loop() {
#if MODO_CALIBRACION_ACTUADORES
  calibracionLoop();
  return;
#endif

  if (!mqttClient.connected()) reconnectMQTT();
  mqttClient.loop();

  long pulseR = readChannel(LOW,  LOW);
  long pulseG = readChannel(HIGH, HIGH);
  long pulseB = readChannel(LOW,  HIGH);

  uint8_t R = normChannel(pulseR, R_WHITE, R_BLACK);
  uint8_t G = normChannel(pulseG, G_WHITE, G_BLACK);
  uint8_t B = normChannel(pulseB, B_WHITE, B_BLACK);

  const ColorRef* color = detectColor(R, G, B);

  time_t now = time(nullptr);
  char ts[25];
  strftime(ts, sizeof(ts), "%Y-%m-%dT%H:%M:%SZ", gmtime(&now));

  Serial.printf("[PULSO µs] R=%-6ld G=%-6ld B=%-6ld\n", pulseR, pulseG, pulseB);
  Serial.printf("[RGB      ] R=%-3d G=%-3d B=%-3d → %s\n\n", R, G, B, color->name);

  JsonDocument doc;
  doc["sensor"] = "TCS230";
  doc["R"]      = R;
  doc["G"]      = G;
  doc["B"]      = B;
  doc["freqR"]  = pulseR;
  doc["freqG"]  = pulseG;
  doc["freqB"]  = pulseB;
  doc["label"]  = color->name;
  doc["ts"]     = ts;

  char payload[256];
  serializeJson(doc, payload);

  if (mqttClient.connected()) {
    mqttClient.publish(TOPIC_PUB, payload);
  }

  // Ejecuta el movimiento secuencial de los actuadores
  cicloServoMotor();

  for (int i = 0; i < 30; i++) {
    mqttClient.loop();
    delay(100);
  }
}