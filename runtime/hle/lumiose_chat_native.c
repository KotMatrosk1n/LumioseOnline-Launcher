#include "lumiose_chat_native.h"
#include "lumiose_chat_bridge.h"
#include "../input_bind.h"
#include <string.h>
#include <math.h>
#include <float.h>
#include <pthread.h>

extern void menu_notice(const char *text, int seconds);
extern void input_release_keyboard_for_chat(void);
extern uint64_t input_gamepad_button_bits(int host);
extern bool input_lumiose_queue_direction(int direction);
static char draft[121];
static size_t cursor;
static bool focused, owns_draft, dirty, select_all, send_pending, close_pending, window_edit;
static uint8_t active_field;
static bool recipient_hover;
static uint8_t click_target;
static uint64_t click_deadline;
static bool key_owned[SDL_SCANCODE_COUNT];
static bool pad_owned[SDL_GAMEPAD_BUTTON_COUNT];
static pthread_mutex_t pad_lock=PTHREAD_MUTEX_INITIALIZER;
static bool pad_keyboard,pad_changed;
static uint32_t pad_generation;
static int pad_action,pending_tab=-1;
static char pad_text[121];

bool lumiose_chat_native_pad_active(void) { return __atomic_load_n(&pad_keyboard,__ATOMIC_ACQUIRE); }
uint32_t lumiose_chat_native_pad_generation(void) { return __atomic_load_n(&pad_generation,__ATOMIC_ACQUIRE); }
bool lumiose_chat_native_pad_copy(char out[121]) {
    pthread_mutex_lock(&pad_lock);
    bool active=lumiose_chat_native_pad_active();
    if(active)memcpy(out,pad_text,121);
    pthread_mutex_unlock(&pad_lock);return active;
}
void lumiose_chat_native_pad_change(const char *text,int action) {
    pthread_mutex_lock(&pad_lock);
    if(lumiose_chat_native_pad_active()) {
        if(text && strlen(text)<=120) { memcpy(pad_text,text,strlen(text)+1);pad_changed=true; }
        pad_action=action;
        if(action)__atomic_store_n(&pad_keyboard,false,__ATOMIC_RELEASE);
    }
    pthread_mutex_unlock(&pad_lock);
}
static void pad_updates(void) {
    // [Matroskin] The controller keyboard hands edits back to the native composer through this locked mailbox.
    pthread_mutex_lock(&pad_lock);
    if(pad_changed) { memcpy(draft,pad_text,121);cursor=strlen(draft);owns_draft=true;dirty=true;select_all=false;pad_changed=false; }
    if(pad_action>0)send_pending=true;
    pad_action=0;
    pthread_mutex_unlock(&pad_lock);
}

static size_t previous(size_t p) {
    // [Matroskin] Caret indices are byte offsets. Move over a whole UTF-8 code point before editing.
    if (p) { --p; while (p && ((unsigned char)draft[p] & 0xc0) == 0x80) --p; }
    return p;
}
static size_t next(size_t p) {
    if (draft[p]) { ++p; while (draft[p] && ((unsigned char)draft[p] & 0xc0) == 0x80) ++p; }
    return p;
}
static void clear_draft(void) { draft[0] = 0; cursor = 0; select_all = false; dirty = true; }

// Reject invalid UTF-8 and control characters rather than silently altering a message.
static bool valid_input(const unsigned char *p) {
    while (*p) {
        unsigned c = *p, n = c < 0x80 ? 1 : c >= 0xc2 && c <= 0xdf ? 2 :
                        c >= 0xe0 && c <= 0xef ? 3 : c >= 0xf0 && c <= 0xf4 ? 4 : 0;
        if (!n || c < 0x20 || c == 0x7f) return false;
        for (unsigned i = 1; i < n; ++i) if (!p[i] || (p[i] & 0xc0) != 0x80) return false;
        if ((n == 2 && c == 0xc2 && p[1] < 0xa0) ||
            (n > 2 && ((c == 0xe0 && p[1] < 0xa0) || (c == 0xed && p[1] > 0x9f) ||
                       (c == 0xf0 && p[1] < 0x90) || (c == 0xf4 && p[1] > 0x8f)))) return false;
        p += n;
    }
    return true;
}
static void insert(const char *s) {
    if (!s || !valid_input((const unsigned char *)s)) { menu_notice("Chat text contains unsupported characters", 3); return; }
    size_t n = strlen(s), used = select_all ? 0 : strlen(draft);
    size_t limit = active_field == 2 || active_field == 3 || active_field == 7 || active_field == 13 ? 24 :
                   active_field == 4 || active_field == 5 || active_field == 6 || active_field == 9 || active_field == 12 ? 8 :
                   active_field == 10 ? 60 : 120;
    if (n > limit - used) { menu_notice("Text is too long for this field", 3); return; }
    if (select_all) clear_draft();
    memmove(draft + cursor + n, draft + cursor, used - cursor + 1);
    memcpy(draft + cursor, s, n); cursor += n; dirty = true;
}

static bool in_rect(LumioseChatRect r,float x,float y) {
    return isfinite(r.x0)&&isfinite(r.y0)&&isfinite(r.x1)&&isfinite(r.y1)&&r.x1>r.x0&&r.y1>r.y0&&
        x>=r.x0 && x<=r.x1 && y>=r.y0 && y<=r.y1;
}
bool lumiose_chat_native_pointer(float x,float y,float wheel,bool click) {
    __atomic_store_n(&recipient_hover,false,__ATOMIC_RELEASE);
    LumioseChatSnapshot state; LumioseChatLayout layout;
    if(!isfinite(x)||!isfinite(y)||!isfinite(wheel)||!lumiose_chat_bridge_snapshot(&state)||state.version<4||
       !(state.state&LUMIOSE_CHAT_SHOWN)||(state.state&(LUMIOSE_CHAT_KEYBOARD|LUMIOSE_CHAT_OTHER_WINDOW))||
       !lumiose_chat_bridge_layout(&layout)||!in_rect(layout.panel,x,y))return false;
    __atomic_store_n(&recipient_hover,x<layout.field.x0 && y>=layout.field.y0 && y<=layout.field.y1,__ATOMIC_RELEASE);
    if(wheel) {
        int lines=(int)roundf(fmaxf(-200,fminf(200,wheel*3))); if(!lines)lines=wheel>0?1:-1;
        if(lines>200)lines=200;if(lines< -200)lines=-200;
        // [Matroskin] Consume a hovered wheel even while the command queue is busy.
        lumiose_chat_bridge_command(LUMIOSE_CHAT_HOVER_SCROLL,(int16_t)lines,NULL);return true;
    }
    if(!click)return true;
    if(in_rect(layout.close,x,y)) { send_pending=false;close_pending=true;__atomic_store_n(&pad_keyboard,false,__ATOMIC_RELEASE);return true; }
    for(int i=0;i<9;++i)if(in_rect(layout.tabs[i],x,y)) {
        if(state.state&LUMIOSE_CHAT_FOCUSED)lumiose_chat_bridge_command(LUMIOSE_CHAT_TAB_SET,i,NULL);
        else if(lumiose_chat_bridge_command(LUMIOSE_CHAT_FOCUS,0,NULL))pending_tab=i;
        return true;
    }
    if(in_rect(layout.send,x,y))return lumiose_chat_native_click(true);
    if(in_rect(layout.field,x,y)) {
        if(!lumiose_chat_native_click(false))return false;
        // [Matroskin] A previously rendered draft cannot supply caret offsets for newer text.
        if(focused&&owns_draft&&layout.draft_hash==lumiose_chat_hash(draft)) {
            float nearest=FLT_MAX;
            for(size_t i=0;i<=strlen(draft);++i) {
                float at=layout.caret_x[i]; if(!isfinite(at)||fabsf(at)>1000000)continue;
                float distance=fabsf(at-x); if(distance<nearest) { nearest=distance;cursor=i; }
            }
            select_all=false;
        }
        return true;
    }
    return false;
}

void lumiose_chat_native_tick(void) {
    pad_updates();
    LumioseChatSnapshot s;
    bool bridge = lumiose_chat_bridge_snapshot(&s);
    if (click_target) {
        if (!bridge || SDL_GetTicks() >= click_deadline || (s.state & (LUMIOSE_CHAT_KEYBOARD | LUMIOSE_CHAT_FIELD_EDIT)))
            click_target = 0;
        else if (s.focus_field == click_target && lumiose_chat_bridge_command(LUMIOSE_CHAT_EDIT, click_target, NULL))
            click_target = 0;
    }
    bool edit = bridge && s.version >= 2 && (s.state & LUMIOSE_CHAT_FIELD_EDIT) && s.focus_field >= 2 && s.focus_field <= 13;
    bool chat = bridge && (s.state & LUMIOSE_CHAT_FOCUSED) && !(s.state & LUMIOSE_CHAT_OTHER_WINDOW);
    if ((!chat && !edit) || (s.state & LUMIOSE_CHAT_KEYBOARD)) {
        if(bridge && s.version>=4)lumiose_chat_bridge_input(LUMIOSE_INLINE_READY|(__atomic_load_n(&recipient_hover,__ATOMIC_ACQUIRE)?LUMIOSE_INLINE_RECIPIENT_HOVER:0),0,0);
        focused = owns_draft = dirty = select_all = send_pending = close_pending = window_edit = false;
        active_field = 0;
        draft[0] = 0; cursor = 0;
        __atomic_store_n(&pad_keyboard,false,__ATOMIC_RELEASE);
        if(!bridge || !(s.state&LUMIOSE_CHAT_SHOWN) || (s.state&LUMIOSE_CHAT_OTHER_WINDOW))pending_tab=-1;
        return;
    }
    uint8_t field = edit ? s.focus_field : 1;
    if (!focused || active_field != field || window_edit != edit) {
        input_release_keyboard_for_chat();
        focused = true; window_edit = edit; active_field = field;
        owns_draft = s.draft_len == 0; draft[0] = 0; cursor = 0;
        dirty = select_all = send_pending = close_pending = false;
    }
    char canonical[128];
    if (!window_edit && !dirty && !send_pending && !close_pending && lumiose_chat_bridge_canonical(canonical) &&
        strcmp(draft,canonical)) {
        memcpy(draft,canonical,121); draft[120]=0; cursor=strlen(draft);
        owns_draft=true; select_all=false;
    }
    {
        if (dirty && lumiose_chat_bridge_command(LUMIOSE_CHAT_SET_DRAFT, 0, draft)) dirty = false;
        if(close_pending && !dirty && lumiose_chat_bridge_command(LUMIOSE_CHAT_CLOSE,0,NULL))close_pending=false;
        else if (send_pending && !dirty && lumiose_chat_bridge_command(LUMIOSE_CHAT_SEND, 0, NULL)) {
            send_pending = false; owns_draft = false; draft[0] = 0; cursor = 0;
        }
    }
    if(pending_tab>=0 && lumiose_chat_bridge_command(LUMIOSE_CHAT_TAB_SET,pending_tab,NULL))pending_tab=-1;
    if(s.version>=4)lumiose_chat_bridge_input(LUMIOSE_INLINE_READY | ((!window_edit && s.selection==1 && owns_draft && !close_pending)?LUMIOSE_INLINE_EDITING:0) |
        (select_all?LUMIOSE_INLINE_SELECT_ALL:0)|(__atomic_load_n(&recipient_hover,__ATOMIC_ACQUIRE)?LUMIOSE_INLINE_RECIPIENT_HOVER:0),(uint32_t)cursor,lumiose_chat_hash(draft));
    pthread_mutex_lock(&pad_lock);
    if(lumiose_chat_native_pad_active() && !pad_changed)memcpy(pad_text,draft,121);
    pthread_mutex_unlock(&pad_lock);
}
bool lumiose_chat_native_window_click(unsigned field) {
    LumioseChatSnapshot s;
    if (!lumiose_chat_bridge_snapshot(&s) || s.version < 2 ||
        !(s.state & LUMIOSE_CHAT_OTHER_WINDOW) || (s.state & (LUMIOSE_CHAT_KEYBOARD | LUMIOSE_CHAT_FIELD_EDIT))) return false;
    if (s.focus_field == field) return lumiose_chat_bridge_command(LUMIOSE_CHAT_EDIT, (int16_t)field, NULL);
    if (field < 7 || field > 9 || s.focus_field < 7 || s.focus_field > 9) return false;
    int delta = (int)field - (int)s.focus_field;
    for (int i = 0; i < (delta < 0 ? -delta : delta); i++)
        if (!input_lumiose_queue_direction(delta)) return false;
    click_target = (uint8_t)field;
    click_deadline = SDL_GetTicks() + 2500;
    return true;
}
bool lumiose_chat_native_wants_text(void) {
    LumioseChatSnapshot s;
    return focused && !send_pending && !close_pending && lumiose_chat_bridge_snapshot(&s) &&
           !(s.state & LUMIOSE_CHAT_KEYBOARD) && ((window_edit && (s.state & LUMIOSE_CHAT_FIELD_EDIT)) ||
           (!window_edit && (s.state & LUMIOSE_CHAT_FOCUSED) && !(s.state & LUMIOSE_CHAT_OTHER_WINDOW) && s.selection == 1));
}
bool lumiose_chat_native_click(bool send) {
    LumioseChatSnapshot s;
    if (!lumiose_chat_bridge_snapshot(&s) || !(s.state & LUMIOSE_CHAT_SHOWN) ||
        (s.state & (LUMIOSE_CHAT_KEYBOARD | LUMIOSE_CHAT_OTHER_WINDOW))) return false;
    if (!(s.state & LUMIOSE_CHAT_FOCUSED))
        return !send && lumiose_chat_bridge_command(LUMIOSE_CHAT_FOCUS, 0, NULL);
    if (s.selection != 1 && !send) return lumiose_chat_bridge_command(LUMIOSE_CHAT_OPEN_KEYBOARD,0,NULL);
    if (send) {
        if (!focused || !owns_draft || close_pending) return false;
        send_pending = true;
    }
    return true;
}
bool lumiose_chat_native_event(const SDL_Event *e) {
    pad_updates();
    LumioseChatSnapshot s;
    if (!lumiose_chat_bridge_snapshot(&s)) return false;
    bool can_focus = (s.state & LUMIOSE_CHAT_SHOWN) && !(s.state & (LUMIOSE_CHAT_KEYBOARD | LUMIOSE_CHAT_OTHER_WINDOW));
    bool has_edit = s.version >= 2 && (s.state & LUMIOSE_CHAT_FIELD_EDIT) && !(s.state & LUMIOSE_CHAT_KEYBOARD);
    bool has_chat = (s.state & LUMIOSE_CHAT_FOCUSED) && can_focus;
    if ((e->type == SDL_EVENT_GAMEPAD_BUTTON_DOWN || e->type == SDL_EVENT_GAMEPAD_BUTTON_UP) &&
        e->gbutton.button < SDL_GAMEPAD_BUTTON_COUNT) {
        int button = e->gbutton.button;
        if (e->type == SDL_EVENT_GAMEPAD_BUTTON_UP && pad_owned[button]) { pad_owned[button] = false; return true; }
        if (e->type == SDL_EVENT_GAMEPAD_BUTTON_DOWN) {
            uint64_t bits = input_gamepad_button_bits(button);
            if(has_chat && s.version>=4 && s.selection==1 && (bits&(1ull<<BIND_A))) {
                if(!focused || !owns_draft)return true;
                pthread_mutex_lock(&pad_lock);
                memcpy(pad_text,draft,121);pad_changed=false;pad_action=0;
                __atomic_add_fetch(&pad_generation,1,__ATOMIC_ACQ_REL);
                __atomic_store_n(&pad_keyboard,true,__ATOMIC_RELEASE);
                pthread_mutex_unlock(&pad_lock);return true;
            }
            if (has_edit && (bits & ((1ull << BIND_B) | (1ull << BIND_A)))) {
                if (bits & (1ull << BIND_B)) { dirty = send_pending = false; close_pending = true; }
                else send_pending = true;
                pad_owned[button] = true; return true;
            }
            if (s.version >= 2 && !has_edit && !(s.state & LUMIOSE_CHAT_KEYBOARD) &&
                s.focus_field >= 2 && s.focus_field <= 13) {
                int slot = s.focus_field == 2 ? BIND_PLUS :
                           s.focus_field == 7 || s.focus_field == 10 || s.focus_field == 11 ? BIND_Y : BIND_A;
                if ((bits & (1ull << slot)) && lumiose_chat_bridge_command(LUMIOSE_CHAT_EDIT, s.focus_field, NULL)) {
                    pad_owned[button] = true; return true;
                }
            }
        }
        return false;
    }
    if (e->type == SDL_EVENT_KEY_UP && e->key.scancode < SDL_SCANCODE_COUNT && key_owned[e->key.scancode]) {
        key_owned[e->key.scancode] = false; return true;
    }
    if (e->type == SDL_EVENT_TEXT_INPUT) {
        if ((!has_chat && !has_edit) || !lumiose_chat_native_wants_text()) return false;
        if (!owns_draft) { menu_notice("Press Ctrl+A before replacing existing text", 3); return true; }
        insert(e->text.text); return true;
    }
    if (e->type != SDL_EVENT_KEY_DOWN) return false;
    SDL_Scancode k = e->key.scancode;
    if (!has_chat && !has_edit) {
        if (s.version >= 2 && s.focus_field >= 2 && s.focus_field <= 13 &&
            !(s.state & (LUMIOSE_CHAT_KEYBOARD | LUMIOSE_CHAT_FIELD_EDIT)) && !e->key.repeat) {
            int slot = s.focus_field == 2 ? BIND_PLUS :
                       s.focus_field == 7 || s.focus_field == 10 || s.focus_field == 11 ? BIND_Y : BIND_A;
            if (k == g_bind_key[slot] && lumiose_chat_bridge_command(LUMIOSE_CHAT_EDIT, s.focus_field, NULL)) {
                if (k < SDL_SCANCODE_COUNT) key_owned[k] = true;
                return true;
            }
        }
        if (can_focus && !e->key.repeat && (k == SDL_SCANCODE_RETURN || k == SDL_SCANCODE_KP_ENTER) &&
            !(e->key.mod & (SDL_KMOD_ALT | SDL_KMOD_GUI | SDL_KMOD_CTRL)) &&
            lumiose_chat_bridge_command(LUMIOSE_CHAT_FOCUS, 0, NULL)) {
            key_owned[k] = true; return true;
        }
        return false;
    }
    // F1 remains the launcher shortcut even when chat is focused.
    if (k == SDL_SCANCODE_F1) return false;
    if (k < SDL_SCANCODE_COUNT) key_owned[k] = true;
    if (e->key.repeat && (k == SDL_SCANCODE_RETURN || k == SDL_SCANCODE_KP_ENTER || k == SDL_SCANCODE_ESCAPE || k == SDL_SCANCODE_TAB)) return true;
    if (k == SDL_SCANCODE_ESCAPE) { if(has_edit)dirty=false; send_pending=false;close_pending=true;return true; }
    if (has_edit && (k == SDL_SCANCODE_RETURN || k == SDL_SCANCODE_KP_ENTER)) { send_pending = true; return true; }
    if (has_edit && (k == SDL_SCANCODE_TAB || k == SDL_SCANCODE_UP || k == SDL_SCANCODE_DOWN ||
                     k == SDL_SCANCODE_PAGEUP || k == SDL_SCANCODE_PAGEDOWN)) return true;
    if (!has_edit && k == SDL_SCANCODE_END && s.selection!=1) { lumiose_chat_bridge_command(LUMIOSE_CHAT_NEWEST, 0, NULL); return true; }
    if (k == SDL_SCANCODE_TAB) { lumiose_chat_bridge_command(LUMIOSE_CHAT_TAB, (e->key.mod & SDL_KMOD_SHIFT) ? -1 : 1, NULL); return true; }
    if (k == SDL_SCANCODE_PAGEUP || k == SDL_SCANCODE_PAGEDOWN) { lumiose_chat_bridge_command(LUMIOSE_CHAT_PAGE, k == SDL_SCANCODE_PAGEUP ? 1 : -1, NULL); return true; }
    if (k == SDL_SCANCODE_UP || k == SDL_SCANCODE_DOWN) { lumiose_chat_bridge_command(LUMIOSE_CHAT_SCROLL, k == SDL_SCANCODE_UP ? 1 : -1, NULL); return true; }
    if (k == SDL_SCANCODE_RETURN || k == SDL_SCANCODE_KP_ENTER) {
        if (s.selection == 1 && owns_draft) send_pending = true;
        else if (s.selection == 1) lumiose_chat_bridge_command(LUMIOSE_CHAT_OPEN_KEYBOARD, 0, NULL);
        return true;
    }
    if (!lumiose_chat_native_wants_text()) return true;
    bool ctrl = (e->key.mod & (SDL_KMOD_CTRL | SDL_KMOD_GUI)) != 0;
    if (ctrl && k == SDL_SCANCODE_A) { owns_draft = true; select_all = true; }
    else if (ctrl && k == SDL_SCANCODE_C) { if (select_all) SDL_SetClipboardText(draft); }
    else if (ctrl && k == SDL_SCANCODE_X) { if (select_all) { SDL_SetClipboardText(draft); clear_draft(); } }
    else if (ctrl && k == SDL_SCANCODE_V) {
        if (!owns_draft) menu_notice("Press Ctrl+A before replacing existing text", 3);
        else { char *s = SDL_GetClipboardText(); if (s) { insert(s); SDL_free(s); } }
    }
    else if (k == SDL_SCANCODE_HOME) { cursor = 0; select_all = false; }
    else if (k == SDL_SCANCODE_END) { cursor = strlen(draft); select_all = false; }
    else if (k == SDL_SCANCODE_LEFT) { cursor = previous(cursor); select_all = false; }
    else if (k == SDL_SCANCODE_RIGHT) { cursor = next(cursor); select_all = false; }
    else if (k == SDL_SCANCODE_BACKSPACE || k == SDL_SCANCODE_DELETE) {
        if (select_all) clear_draft();
        else { size_t start = k == SDL_SCANCODE_BACKSPACE ? previous(cursor) : cursor;
               size_t end = k == SDL_SCANCODE_BACKSPACE ? cursor : next(cursor);
               if (end > start) { memmove(draft + start, draft + end, strlen(draft + end) + 1); cursor = start; dirty = true; } }
    }
    return true;
}
