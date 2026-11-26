// Host test for main/session_info.c (a session folder's start file and name).
//
//   uv run --no-project --with ziglang python -m ziglang cc -O2 -Wall -Wextra \
//       -I ../main test_session_info.c ../main/session_info.c -o test_session_info.exe
//   ./test_session_info.exe
#include <stdio.h>
#include <string.h>

#include "session_info.h"

static int checks, failures;

#define CHECK(cond)                                                          \
    do {                                                                     \
        checks++;                                                            \
        if (!(cond)) {                                                       \
            failures++;                                                      \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);           \
        }                                                                    \
    } while (0)

static void test_parse(void) {
    start_info_t si;

    session_info_parse("T 2026-10-30T13:10:05Z\n", &si);
    CHECK(strcmp(si.iso, "2026-10-30T13:10:05Z") == 0);
    CHECK(!si.has_boot && si.dropped == 0);

    // Firmware before 0.9: local time, no offset.
    session_info_parse("T 2026-10-30T13:10:05\n", &si);
    CHECK(strcmp(si.iso, "2026-10-30T13:10:05") == 0);

    session_info_parse("25 123456789\n", &si);
    CHECK(si.has_boot && si.boot == 25 && si.start_us == 123456789LL && si.iso[0] == '\0');

    session_info_parse("T 2026-10-30T13:10:05Z\nD 42\n", &si);
    CHECK(si.dropped == 42 && si.iso[0]);

    session_info_parse("D 7\n25 99", &si);           // any order, no final newline
    CHECK(si.dropped == 7 && si.has_boot && si.start_us == 99);

    session_info_parse("", &si);
    CHECK(!si.iso[0] && !si.has_boot && !si.dropped);
    session_info_parse("garbage\n\n", &si);
    CHECK(!si.iso[0] && !si.has_boot && !si.dropped);
}

static void test_round_trip(void) {
    start_info_t a = {0}, b;
    char text[160];
    strcpy(a.iso, "2026-03-29T00:59:59Z");
    a.dropped = 3;
    session_info_format(&a, text, sizeof(text));
    CHECK(strcmp(text, "T 2026-03-29T00:59:59Z\nD 3\n") == 0);
    session_info_parse(text, &b);
    CHECK(strcmp(b.iso, a.iso) == 0 && b.dropped == 3);

    start_info_t c = {.has_boot = true, .boot = 9, .start_us = 5000000};
    session_info_format(&c, text, sizeof(text));
    CHECK(strcmp(text, "9 5000000\n") == 0);

    char tiny[8];
    session_info_format(&a, tiny, sizeof(tiny));      // never overruns
    CHECK(strlen(tiny) < sizeof(tiny));
}

static void test_names(void) {
    char out[32];
    CHECK(session_name_time("rec_2026-10-30T1310", out, sizeof(out)));
    CHECK(strcmp(out, "2026-10-30T13:10:00") == 0);
    CHECK(session_name_time("rec_2026-10-30T131005", out, sizeof(out)));
    CHECK(strcmp(out, "2026-10-30T13:10:05") == 0);
    CHECK(session_name_time("rec_2026-10-30T1310_2", out, sizeof(out)));
    CHECK(strcmp(out, "2026-10-30T13:10:00") == 0);
    CHECK(session_name_time("rec_2026-10-30T131005_4821", out, sizeof(out)));
    CHECK(strcmp(out, "2026-10-30T13:10:05") == 0);
    CHECK(!session_name_time("rec_nt25_1", out, sizeof(out)));
    CHECK(!session_name_time("notes", out, sizeof(out)));
}

int main(void) {
    test_parse();
    test_round_trip();
    test_names();
    printf("%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
