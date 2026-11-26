// =============================================================================
//  session_info.c
// =============================================================================
#include "session_info.h"

#include <stdio.h>
#include <string.h>

void session_info_parse(const char *text, start_info_t *si) {
    memset(si, 0, sizeof(*si));
    while (text && *text) {
        const char *end = strchr(text, '\n');
        size_t len = end ? (size_t)(end - text) : strlen(text);
        char line[64];
        if (len >= sizeof(line)) len = sizeof(line) - 1;
        memcpy(line, text, len);
        line[len] = '\0';
        unsigned long n;
        long long us;
        char iso[32];
        if (sscanf(line, "T %31s", iso) == 1) {
            memcpy(si->iso, iso, sizeof(si->iso));
        } else if (sscanf(line, "D %lu", &n) == 1) {
            si->dropped = n;
        } else if (sscanf(line, "%lu %lld", &n, &us) == 2) {
            si->has_boot = true;
            si->boot = n;
            si->start_us = us;
        }
        text = end ? end + 1 : NULL;
    }
}

void session_info_format(const start_info_t *si, char *out, size_t cap) {
    size_t used = 0;
    out[0] = '\0';
    if (si->iso[0]) {
        used += snprintf(out + used, cap - used, "T %s\n", si->iso);
    } else if (si->has_boot) {
        used += snprintf(out + used, cap - used, "%lu %lld\n", si->boot, si->start_us);
    }
    if (si->dropped && used < cap) snprintf(out + used, cap - used, "D %lu\n", si->dropped);
}

bool session_name_time(const char *name, char *out, size_t cap) {
    int Y, Mo, D, H, Mi, S = 0;
    int got = sscanf(name, "rec_%4d-%2d-%2dT%2d%2d%2d", &Y, &Mo, &D, &H, &Mi, &S);
    if (got < 5) return false;
    snprintf(out, cap, "%04d-%02d-%02dT%02d:%02d:%02d", Y, Mo, D, H, Mi, S);
    return true;
}
