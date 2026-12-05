#pragma once
#include <SDL3/SDL.h>
#include <stdbool.h>

// [Matroskin] The SDL event thread owns editing. The render thread uses the guarded key grid mailbox.
void lumiose_chat_native_tick(void);
bool lumiose_chat_native_event(const SDL_Event *event);
bool lumiose_chat_native_wants_text(void);
bool lumiose_chat_native_click(bool send);
bool lumiose_chat_native_window_click(unsigned field);
bool lumiose_chat_native_pointer(float x, float y, float wheel, bool click);
bool lumiose_chat_native_pad_active(void);
uint32_t lumiose_chat_native_pad_generation(void);
bool lumiose_chat_native_pad_copy(char out[121]);
void lumiose_chat_native_pad_change(const char *text, int action);
