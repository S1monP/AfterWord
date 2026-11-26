// =============================================================================
//  AfterWord recorder firmware (ESP-IDF, ESP32-S3 N16R8)
//
//  Record -> encode AAC live -> 5-minute chunks on SD -> upload to the
//  server when on WiFi -> delete only after the server confirms.
//
//  Button:
//    IDLE       long press   start a session (aborts an upload in progress)
//    RECORDING  short press  pause          long press  end session
//    PAUSED     short press  resume         long press  end session
//    ERROR      long press   restart
//    power-on   hold         open the WiFi setup portal
//
//  LED: blue blink = booting / uploading, solid blue = setup portal,
//  solid green = idle, red blink = recording, orange blink = paused,
//  magenta = error, green flash = session uploaded.
//
//  Recording never needs WiFi.  Without NTP time a session is named
//  rec_nt<boot>_<n> instead of rec_YYYY-MM-DDTHHMMSS.
// =============================================================================
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

#include "app.h"
#include "audio.h"
#include "config.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "storage.h"
#include "sync.h"
#include "timesync.h"
#include "ui.h"
#include "wifi_mgr.h"

static const char *TAG = "app";

typedef enum { ST_IDLE, ST_RECORDING, ST_PAUSED, ST_ERROR } app_state_t;

static app_state_t s_state = ST_IDLE;
static uint32_t    s_boot_id;
static uint16_t    s_untimed_seq;
static char        s_folder[64];
static int64_t     s_segment_start_us;      // for the MAX_RECORDING_MS auto-stop

uint32_t app_boot_id(void) { return s_boot_id; }

static uint32_t next_boot_id(void) {
    // Same NVS layout the Arduino firmware used ("ai_nt_sys" / "boots").
    nvs_handle_t h;
    uint32_t id = 0;
    if (nvs_open("ai_nt_sys", NVS_READWRITE, &h) == ESP_OK) {
        nvs_get_u32(h, "boots", &id);
        id++;
        nvs_set_u32(h, "boots", id);
        nvs_commit(h);
        nvs_close(h);
    }
    return id;
}

static void enter_error(const char *why) {
    ESP_LOGE(TAG, "ERROR: %s (long press to restart)", why);
    s_state = ST_ERROR;
    ui_set_mode(UI_ERROR);
}

// -----------------------------------------------------------------------------
//  Sessions
// -----------------------------------------------------------------------------
static bool make_session_folder(void) {
    char base[48];
    bool timed = time_valid();
    time_t now = time(NULL);
    if (timed) {
        // Seconds in the name: a second recording in the same minute gets
        // its own id even after the first was uploaded and its folder
        // removed (the server keeps the first under that id).
        struct tm t;
        localtime_r(&now, &t);
        strftime(base, sizeof(base), SD_MOUNT "/rec_%Y-%m-%dT%H%M%S", &t);
    } else {
        snprintf(base, sizeof(base), SD_MOUNT "/rec_nt%lu_%u",
                 (unsigned long)s_boot_id, (unsigned)++s_untimed_seq);
        ESP_LOGW(TAG, "clock not set yet -- untimed session");
    }
    // A second session in the same second gets _2, _3, ...
    snprintf(s_folder, sizeof(s_folder), "%s", base);
    for (int n = 2; storage_exists(s_folder) && n <= 9; n++) {
        snprintf(s_folder, sizeof(s_folder), "%s_%d", base, n);
    }
    if (storage_exists(s_folder) || mkdir(s_folder, 0777) != 0) {
        ESP_LOGE(TAG, "cannot create %s", s_folder);
        return false;
    }
    char p[96];
    snprintf(p, sizeof(p), "%s/" SESSION_START_FILE, s_folder);
    FILE *f = fopen(p, "w");
    if (f) {
        if (timed) {
            // The start in UTC, so the server needs no time zone (and the
            // repeated hour in October is not ambiguous).
            struct tm u;
            gmtime_r(&now, &u);
            char iso[24];
            strftime(iso, sizeof(iso), "%Y-%m-%dT%H:%M:%SZ", &u);
            fprintf(f, "T %s\n", iso);
        } else {
            fprintf(f, "%lu %lld\n", (unsigned long)s_boot_id, esp_timer_get_time());
        }
        fclose(f);
    }
    return true;
}

// Notes audio lost while recording in the session's start file ("D <n>"),
// so the upload can tell the server.
static void note_dropped_frames(const char *folder) {
    uint32_t n = audio_dropped_frames();
    if (n == 0) return;
    ESP_LOGW(TAG, "%s: %lu audio frame(s) lost (the card fell behind)", folder,
             (unsigned long)n);
    char p[96];
    snprintf(p, sizeof(p), "%s/" SESSION_START_FILE, folder);
    FILE *f = fopen(p, "a");
    if (f) {
        fprintf(f, "D %lu\n", (unsigned long)n);
        fclose(f);
    }
}

// Waits up to `ms` for an aborted upload to let go of the card.
static bool wait_sync_idle(uint32_t ms) {
    for (uint32_t t = 0; sync_busy() && t < ms; t += 50) vTaskDelay(pdMS_TO_TICKS(50));
    return !sync_busy();
}

// A card read failed during an upload (seen on the breadboard while WiFi
// transmits hard).  If the card no longer answers, a fresh init usually
// brings it back; if not, show the error now rather than an idle green
// that fails at the next recording.
static void check_sd_card(void) {
    if (storage_card_ok()) {
        ESP_LOGW(TAG, "SD card answers; uploads resume at the next retry");
    } else if (storage_remount() == ESP_OK) {
        ESP_LOGW(TAG, "SD card remounted; uploads resume at the next retry");
    } else {
        enter_error("SD card not responding");
        return;                                 // no more sweeps until restart
    }
    sync_clear_sd_error();
}

static void session_start(void) {
    uint32_t free_mb = storage_free_mb();
    if (free_mb < MIN_FREE_MB) {
        enter_error("SD card full: upload or delete recordings first");
        return;
    }
    if (free_mb < LOW_FREE_MB) {
        ESP_LOGW(TAG, "SD card nearly full: %lu MB free", (unsigned long)free_mb);
    }
    sync_set_recording(true);                   // abort any upload, keep SD/radio free
    wifi_mgr_set_recording(true);
    // Creating the folder is the first write since the card was last used;
    // if it fails the card may have dropped out: one fresh init, then retry.
    bool ok = make_session_folder();
    if (!ok && wait_sync_idle(3000) && storage_remount() == ESP_OK) {
        ok = make_session_folder();
    }
    if (!ok) {
        sync_set_recording(false);
        wifi_mgr_set_recording(false);
        enter_error("cannot create session folder");
        return;
    }
    ESP_LOGI(TAG, "session start: %s", s_folder);
    audio_start(s_folder);
    s_segment_start_us = esp_timer_get_time();
    s_state = ST_RECORDING;
    ui_set_mode(UI_RECORDING);
}

static void session_end(void) {
    ESP_LOGI(TAG, "session end: %s", s_folder);
    audio_stop();                               // blocks until the last chunk is closed
    note_dropped_frames(s_folder);
    s_folder[0] = '\0';
    s_state = ST_IDLE;
    ui_set_mode(UI_IDLE);
    wifi_mgr_set_recording(false);
    sync_set_recording(false);
    sync_kick(0);                               // upload straight away if online
}

static void handle_button(btn_event_t ev) {
    switch (s_state) {
    case ST_IDLE:
        if (ev == BTN_LONG) session_start();
        break;
    case ST_RECORDING:
        if (ev == BTN_SHORT) {
            ESP_LOGI(TAG, "pause");
            audio_pause();
            s_state = ST_PAUSED;
            ui_set_mode(UI_PAUSED);
        } else {
            session_end();
        }
        break;
    case ST_PAUSED:
        if (ev == BTN_SHORT) {
            ESP_LOGI(TAG, "resume");
            audio_resume();
            s_segment_start_us = esp_timer_get_time();
            s_state = ST_RECORDING;
            ui_set_mode(UI_RECORDING);
        } else {
            session_end();
        }
        break;
    case ST_ERROR:
        if (ev == BTN_LONG) {
            // BTN_LONG arrives while the button is still held; restarting
            // now would read the hold as the setup-portal gesture.
            while (ui_button_down()) vTaskDelay(pdMS_TO_TICKS(20));
            vTaskDelay(pdMS_TO_TICKS(100));
            esp_restart();
        }
        break;
    }
}

static void on_wifi_connected(void) {
    timesync_on_connected();
    sync_kick(WIFI_UP_SYNC_DELAY_MS);           // give NTP a moment first
}

// -----------------------------------------------------------------------------
//  Boot + main loop
// -----------------------------------------------------------------------------
// Gives a known network, then NTP, a moment so the first session gets a real
// timestamp -- but a long press starts recording at once (true), untimed if
// the clock is not set yet.  Other presses are ignored until ready.
static bool boot_wait(QueueHandle_t buttons) {
    int64_t wifi_until = esp_timer_get_time() + (int64_t)WIFI_BOOT_WAIT_MS * 1000;
    int64_t ntp_until = 0;
    for (;;) {
        btn_event_t ev;
        if (xQueueReceive(buttons, &ev, pdMS_TO_TICKS(100)) == pdTRUE && ev == BTN_LONG) {
            ESP_LOGI(TAG, "button during boot: recording now");
            return true;
        }
        int64_t now = esp_timer_get_time();
        if (!wifi_mgr_connected()) {
            if (now >= wifi_until) return false;
            continue;
        }
        if (time_valid()) return false;
        if (ntp_until == 0) ntp_until = now + (int64_t)NTP_BOOT_WAIT_MS * 1000;
        if (now >= ntp_until) {
            ESP_LOGW(TAG, "NTP not answering (no internet?) -- continuing");
            return false;
        }
    }
}

void app_main(void) {
    ESP_LOGI(TAG, "AfterWord " FW_VERSION " -- server %s, token %s",
             SERVER_URL, DEVICE_TOKEN[0] ? "set" : "none");
    if (strncmp(SERVER_URL, "https:", 6) != 0) {
        if (ALLOW_PLAIN_HTTP) {
            ESP_LOGW(TAG, "SERVER_URL is plain http: uploads are not encrypted and the "
                          "server is not verified (fine on a home network)");
        } else {
            ESP_LOGE(TAG, "SERVER_URL is plain http and ALLOW_PLAIN_HTTP is 0: nothing "
                          "will be uploaded");
        }
    }

    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        // Partition unusable as-is (layout change); this loses saved WiFi.
        ESP_LOGW(TAG, "NVS needs erasing (%s)", esp_err_to_name(err));
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    s_boot_id = next_boot_id();
    ESP_LOGI(TAG, "boot #%lu", (unsigned long)s_boot_id);

    ui_init();
    ui_set_mode(UI_BOOT);
    bool force_portal = ui_button_held_at_boot();

    bool ok = true;
    if (storage_mount() != ESP_OK) {
        enter_error("SD card");
        ok = false;
    } else {
        storage_recover();
        if (audio_init() != ESP_OK) {
            enter_error("microphone / encoder");
            ok = false;
        }
    }

    wifi_mgr_on_connected(on_wifi_connected);
    wifi_mgr_start(force_portal);
    timesync_start();
    if (ok) sync_start();

    QueueHandle_t buttons = ui_button_queue();
    bool start_now = false;
    if (ok && !force_portal) start_now = boot_wait(buttons);
    if (ok) {
        ui_set_mode(UI_IDLE);
        if (!start_now) ui_flash_boot_done();
        ESP_LOGI(TAG, "ready%s", wifi_mgr_connected() ? "" : " (offline)");
    }
    if (start_now) session_start();

    for (;;) {
        btn_event_t ev;
        if (xQueueReceive(buttons, &ev, pdMS_TO_TICKS(250)) == pdTRUE) {
            handle_button(ev);
        }
        if (s_state == ST_IDLE && sync_sd_error() && !sync_busy()) {
            check_sd_card();
        }
        if (s_state == ST_RECORDING || s_state == ST_PAUSED) {
            if (audio_has_error()) {
                audio_stop();
                wifi_mgr_set_recording(false);
                sync_set_recording(false);
                enter_error("SD write failed while recording");
            } else if (s_state == ST_RECORDING && MAX_RECORDING_MS > 0 &&
                       esp_timer_get_time() - s_segment_start_us
                           >= (int64_t)MAX_RECORDING_MS * 1000) {
                ESP_LOGW(TAG, "max continuous recording time reached");
                session_end();
            }
        }
    }
}
