/*
 * IR-Triggered LED Strip Controller
 * Board: Freenove ESP32-WROVER
 *
 * Two IR reflectance sensors (phototransistor + emitter pairs, Q1/Q2)
 * feed analog voltages into GPIO34 and GPIO27. When either sensor
 * detects an object, the addressable LED strip on GPIO13 lights up
 * at 40% white brightness. When both sensors are clear, the strip
 * turns off.
 *
 * ASSUMPTIONS (adjust as needed for your build):
 *  - Standard RGB NeoPixel/WS2812 strip (not RGBW). "70% white" is
 *    approximated as R=G=B=178 (70% of 255). If you're using an
 *    RGBW strip, see the NOTE in the setColor() function below.
 *  - Higher ADC reading = object detected (phototransistor conducts
 *    more when it receives reflected IR, raising the voltage at the
 *    R1/R4 junction). If your sensors behave the opposite way
 *    (voltage drops on detection), flip the comparison in
 *    isObjectDetected() from > to <.
 *  - GPIO27 is safe to use here since WiFi is not active, as you
 *    confirmed. If you add WiFi later, move that sensor to an
 *    ADC1-only pin (32, 33, 35, 36, or 39).
 *
 * Wiring recap:
 *   GPIO34 -> IR sensor 1 (Q1) analog output
 *   GPIO27 -> IR sensor 2 (Q2) analog output
 *   GPIO13 -> level-shifted (via buck to 4.2V) data line -> LED strip(s)
 */

#include <Adafruit_NeoPixel.h>

// ---------------- USER CONFIG ----------------
#define IR1_PIN      34
#define IR2_PIN      27
#define LED_PIN      13
#define NUM_LEDS     30      // <-- set this to your actual total LED count

// Hysteresis thresholds per sensor, based on your calibration data:
//   GPIO34 (IR1): idles ~0,    triggered ~70    (very small swing -- see note below)
//   GPIO27 (IR2): idles ~1940, triggered ~2120  (mid-range swing)
// Each sensor uses two thresholds instead of one: it must cross the
// ON threshold to register "detected", and drop back below the OFF
// threshold to register "clear". This prevents flickering when a
// reading sits near a single threshold and noise pushes it back
// and forth. Re-run CALIBRATE_MODE and adjust these if your sensor
// positioning changes.
//
// NOTE on IR1/GPIO34: its swing (~70 counts out of 4095) is much
// smaller than IR2's (~180 counts) and sits right at the ADC noise
// floor. The thresholds below are set as tight as the data allows,
// but this sensor may trigger less reliably than IR2 until the
// underlying hardware asymmetry (weak signal, alignment, or
// connection) is resolved.
#define IR1_ON_THRESHOLD     45  // GPIO34 must exceed this to trigger detected
#define IR1_OFF_THRESHOLD    25  // GPIO34 must drop below this to trigger cleared
#define IR2_ON_THRESHOLD   2075  // GPIO27 must exceed this to trigger detected
#define IR2_OFF_THRESHOLD  2000  // GPIO27 must drop below this to trigger cleared

#define WHITE_LEVEL    102   // 40% of 255
#define DEBOUNCE_MS    50    // ignore state changes shorter than this
#define CALIBRATE_MODE false // set true to print raw ADC values over Serial
// ------------------------------------------------

Adafruit_NeoPixel strip(NUM_LEDS, LED_PIN, NEO_GRB + NEO_KHZ800);

bool ledsOn = false;
unsigned long lastChangeTime = 0;
bool lastRawState = false;

// Per-sensor latched state, so each sensor independently tracks
// whether it's currently "detected" using its own ON/OFF thresholds.
bool ir1Detected = false;
bool ir2Detected = false;

void setup() {
  Serial.begin(115200);

  pinMode(IR1_PIN, INPUT);
  pinMode(IR2_PIN, INPUT);

  strip.begin();
  strip.show(); // all off initially

  analogReadResolution(12); // ESP32 default is 12-bit (0-4095)

  Serial.println("IR LED controller starting...");
}

void loop() {
  int ir1 = analogRead(IR1_PIN);
  int ir2 = analogRead(IR2_PIN);

  if (CALIBRATE_MODE) {
    Serial.printf("IR1 (GPIO34): %4d    IR2 (GPIO27): %4d\n", ir1, ir2);
    delay(200);
    return; // skip LED logic while calibrating
  }

  // Update each sensor's latched state independently using its own
  // ON/OFF thresholds (hysteresis) instead of a single cutoff.
  if (!ir1Detected && ir1 > IR1_ON_THRESHOLD) {
    ir1Detected = true;
  } else if (ir1Detected && ir1 < IR1_OFF_THRESHOLD) {
    ir1Detected = false;
  }

  if (!ir2Detected && ir2 > IR2_ON_THRESHOLD) {
    ir2Detected = true;
  } else if (ir2Detected && ir2 < IR2_OFF_THRESHOLD) {
    ir2Detected = false;
  }

  bool rawDetected = ir1Detected || ir2Detected;

  // Simple debounce: only act on a state change after it's been
  // stable for DEBOUNCE_MS, to avoid flicker from sensor noise.
  if (rawDetected != lastRawState) {
    lastChangeTime = millis();
    lastRawState = rawDetected;
  }

  if ((millis() - lastChangeTime) > DEBOUNCE_MS) {
    if (rawDetected != ledsOn) {
      ledsOn = rawDetected;
      setStripState(ledsOn);
      if (ledsOn) {
        // Report which sensor(s) actually triggered the detection.
        if (ir1Detected && ir2Detected) {
          Serial.println("Object detected on GPIO34 AND GPIO27 -> LEDs ON");
        } else if (ir1Detected) {
          Serial.println("Object detected on GPIO34 -> LEDs ON");
        } else {
          Serial.println("Object detected on GPIO27 -> LEDs ON");
        }
      } else {
        Serial.println("Clear (GPIO34 & GPIO27) -> LEDs OFF");
      }
    }
  }
}

void setStripState(bool on) {
  if (on) {
    // Ramp up over ~100 ms to avoid inrush current spike that can drop USB supply voltage.
    for (int v = 0; v <= WHITE_LEVEL; v += 5) {
      setColor(v, v, v);
      delay(3);
    }
    setColor(WHITE_LEVEL, WHITE_LEVEL, WHITE_LEVEL); // ensure exact final value
  } else {
    setColor(0, 0, 0);
  }
}

void setColor(uint8_t r, uint8_t g, uint8_t b) {
  // NOTE: If you're using an RGBW strip instead of RGB, switch the
  // Adafruit_NeoPixel constructor above to NEO_GRBW + NEO_KHZ800 and
  // use strip.Color(r, g, b, w) here instead, driving the white
  // channel directly (w = WHITE_LEVEL, r = g = b = 0) for a truer
  // white than mixing R+G+B.
  for (int i = 0; i < NUM_LEDS; i++) {
    strip.setPixelColor(i, strip.Color(r, g, b));
  }
  strip.show();
}
