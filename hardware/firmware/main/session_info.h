// =============================================================================
//  session_info.h  --  what a session folder says about its recording
//
//  Pure C (no ESP-IDF), so it has a host test (test/test_session_info.c).
//
//  A session's start file (SESSION_START_FILE), line by line:
//    "T <time>"     when it started: UTC with a Z from firmware 0.9 on; older
//                   folders have local time without an offset, which the
//                   server reads as its local time
//    "<boot> <us>"  recorded before the clock was set: the boot and the
//                   microseconds since boot it started at
//    "D <n>"        audio frames lost while recording
// =============================================================================
#pragma once

#include <stdbool.h>
#include <stddef.h>

typedef struct {
    char iso[32];               // "" when not known
    bool has_boot;
    unsigned long boot;
    long long start_us;
    unsigned long dropped;
} start_info_t;

// Reads a start file's text (any of the lines above, in any order).
void session_info_parse(const char *text, start_info_t *si);

// Writes `si` as start-file text into `out` (NUL-terminated).
void session_info_format(const start_info_t *si, char *out, size_t cap);

// The local start time in a folder name from before firmware 0.9 onwards:
// "rec_2026-10-30T1310" or "rec_2026-10-30T131005" (plus any "_<n>"
// suffix) -> "2026-10-30T13:10:00" / "2026-10-30T13:10:05".  False for
// other names (rec_nt...).
bool session_name_time(const char *name, char *out, size_t cap);
