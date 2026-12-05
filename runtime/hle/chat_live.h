// \\\\\Matroskin///:
#pragma once
#include <stdint.h>
typedef struct { float x0,y0,x1,y1; } LumioseChatRect;
typedef struct {
    uint32_t sequence;
    LumioseChatRect panel,field,send,close,tabs[9];
    uint32_t draft_hash;
    float caret_x[121];
} LumioseChatLayout;
typedef struct { uint32_t sequence,flags,cursor,draft_hash; } LumioseChatInput;
typedef struct { LumioseChatLayout layout; LumioseChatInput input; } LumioseChatLive;
enum { LUMIOSE_INLINE_READY=1, LUMIOSE_INLINE_EDITING=2, LUMIOSE_INLINE_SELECT_ALL=4, LUMIOSE_INLINE_RECIPIENT_HOVER=8 };
// [Matroskin] Match the guest draft hash before mapping a pointer click to a byte offset.
static inline uint32_t lumiose_chat_hash(const char *text) {
    uint32_t hash=2166136261u;
    for (const unsigned char *p=(const unsigned char*)text; *p; ++p) hash=(hash^*p)*16777619u;
    return hash;
}
