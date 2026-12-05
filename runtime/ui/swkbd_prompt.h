// \\\\\Matroskin///:
#pragma once

#include <stddef.h>
#include <string.h>

enum { SWKBD_PROMPT_CAP = 64 * 3 };

static inline void swkbd_read_prompt(const char *line, size_t length, char out[SWKBD_PROMPT_CAP]) {
    const char prefix[] = "[ui] swkbd: prompt ";
    const size_t start = sizeof prefix - 1;
    if (length < start || memcmp(line, prefix, start) != 0) return;

    size_t count = 0;
    while (start + count < length) {
        const unsigned char ch = (unsigned char)line[start + count];
        if (ch < 32 || ch == 127) break;
        // [Matroskin] The guest sends at most 63 UTF-16 code units encoded as UTF-8.
        if (count == SWKBD_PROMPT_CAP - 1) {
            out[0] = '\0';
            return;
        }
        out[count++] = (char)ch;
    }
    out[count] = '\0';
}

static inline const char *swkbd_prompt_or_default(const char *prompt, const char *text, const char *name) {
    return prompt ? (*prompt ? prompt : text) : name;
}
