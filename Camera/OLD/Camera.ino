#include "esp_camera.h"

// Freenove ESP32-WROVER (CAMERA_MODEL_WROVER_KIT) pins
#define PWDN_GPIO_NUM  -1
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM  21
#define SIOD_GPIO_NUM  26
#define SIOC_GPIO_NUM  27
#define Y9_GPIO_NUM    35
#define Y8_GPIO_NUM    34
#define Y7_GPIO_NUM    39
#define Y6_GPIO_NUM    36
#define Y5_GPIO_NUM    19
#define Y4_GPIO_NUM    18
#define Y3_GPIO_NUM     5
#define Y2_GPIO_NUM     4
#define VSYNC_GPIO_NUM 25
#define HREF_GPIO_NUM  23
#define PCLK_GPIO_NUM  22

void camera_init() {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0       = Y2_GPIO_NUM;
  config.pin_d1       = Y3_GPIO_NUM;
  config.pin_d2       = Y4_GPIO_NUM;
  config.pin_d3       = Y5_GPIO_NUM;
  config.pin_d4       = Y6_GPIO_NUM;
  config.pin_d5       = Y7_GPIO_NUM;
  config.pin_d6       = Y8_GPIO_NUM;
  config.pin_d7       = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = 10000000;
  config.frame_size   = FRAMESIZE_XGA;
  config.pixel_format = PIXFORMAT_YUV422; // OV3660 native format; frame2jpg converts to JPEG
  config.grab_mode    = CAMERA_GRAB_WHEN_EMPTY;
  config.fb_location  = psramFound() ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
  config.jpeg_quality = 12;
  config.fb_count     = 1;

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("ERR:Camera init failed 0x%x\n", err);
    return;
  }

  sensor_t* s = esp_camera_sensor_get();
  Serial.print("Sensor PID: 0x");
  Serial.println(s->id.PID, HEX);

  Serial.println("Camera init OK");
}

void setup() {
  Serial.begin(460800);

  camera_init();

  delay(1000);
  Serial.println("READY");
}

void loop() {
  if (!Serial.available()) return;

  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd != "CAPTURE") return;

  // Discard frames to let auto-exposure and white balance settle
  for (int i = 0; i < 10; i++) {
    camera_fb_t* warmup = esp_camera_fb_get();
    if (warmup) esp_camera_fb_return(warmup);
  }

  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) {
    Serial.println("ERR:Capture failed");
    return;
  }

  uint8_t* jpg_buf = nullptr;
  size_t   jpg_len = 0;
  if (!frame2jpg(fb, 80, &jpg_buf, &jpg_len)) {
    esp_camera_fb_return(fb);
    Serial.println("ERR:JPEG conversion failed");
    return;
  }
  esp_camera_fb_return(fb);

  Serial.print("IMG_SIZE:");
  Serial.println(jpg_len);
  Serial.write(jpg_buf, jpg_len);
  Serial.flush();
  free(jpg_buf);
}
