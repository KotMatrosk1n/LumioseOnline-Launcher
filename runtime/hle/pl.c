// nn::pl shared system fonts. The Switch's system fonts are not part of the game, so every SharedFontType the game
// asks for is filled from, in order of preference:
//  1. LARECOMP_FONT=<file> (.ttf / .otf / .ttc face 0 / .bfttf)
//  2. a dump from the user's own console in fonts/, under the console's own names (plain .ttf versions work too):
//     nintendo_udsg-r_std_003 (Standard, Morisawa UD Shin Go), nintendo_udsg-r_org_zh-cn_003 (Chinese Simplified),
//     nintendo_udsg-r_ext_zh-cn_003 (its Ext), nintendo_udjxh-db_zh-tw_003 (Chinese Traditional),
//     nintendo_udsg-r_ko_003 (Korean), nintendo_ext_003 (NintendoExt button glyphs)
//  3. a substitute of that same language where the OS has one - a gothic like UD Shin Go is much closer to the
//     game's look than Arial. Without one (a Linux without a CJK font, say) the type serves Standard, which is
//     what a game asking for a language whose font is missing gets on the console too - but then that language's
//     characters are the substitute's, so Chinese / Korean text can show missing glyphs.
//     Standard's Japanese gothics are skipped when the game plays in Russian: Japanese fonts carry Cyrillic as
//     full-width characters (JIS X 0208), every letter a square apart (issue #32) - Arial / DejaVu Sans then.
//  4. Standard only, on Linux and any other platform without a known system font (not macOS / Windows), ahead of
//     the OS's own: BIZ UDPGothic shipped with the app (third_party/fonts/BIZUDPGothic, SIL OFL), Morisawa's free
//     font from the same universal-design gothic family as UD Shin Go. (Skipped for Russian like the other Japanese
//     gothics.)
//  5. Standard only: DejaVu Sans shipped with the app (third_party/fonts/DejaVu, free license), for systems with none
//     of the above (Bazzite / Fedora Atomic have no DejaVu - issue #37).
// On those same platforms a substitute (anything but the console's own files) gets the console font's OS/2 Windows
// metrics, which the game sizes text by (match_switch_metrics): without that every substitute draws about 1.5x too
// large. macOS and Windows keep Hiragino / Yu Gothic exactly as they are, at their current size (OS_FONTS_KNOWN).
// .bfttf is the console's obfuscated TTF: 8-byte header (magic, size) then every u32 XORed with a fixed key (bfttf_decode).
// .ttc collections get face 0 copied out as a standalone font (the game's font engine wants one sfnt).
#include <stdlib.h>
#include <SDL3/SDL_timer.h>
#include <string.h>
#include <strings.h>

#include "../hle.h"
#include "../settings.h"
#include <SDL3/SDL_gamepad.h>
#include <SDL3/SDL_filesystem.h>
#include "../paths.h"

// macOS and Windows have system fonts known to work well (Hiragino / Yu Gothic): the OS's fonts first, untouched.
// Everywhere else the bundled BIZ UDPGothic serves ahead of them and every substitute gets the console's metrics.
#if defined(__APPLE__) || defined(_WIN32)
#define OS_FONTS_KNOWN 1
#else
#define OS_FONTS_KNOWN 0
#endif

#include "lumiose_ui_atlas.h"

typedef struct { uint64_t addr, size; } Font;
// SharedFontType: 0 Standard, 1 ChineseSimple, 2 ChineseSimpleExt, 3 ChineseTraditional, 4 Korean, 5 NintendoExt
enum { F_STD, F_ZH_CN, F_ZH_CN_EXT, F_ZH_TW, F_KO, F_EXT, N_FONT_TYPES };
static Font fonts[N_FONT_TYPES];

static uint32_t be32(const uint8_t *p) { return (uint32_t)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3]; }
static void put32(uint8_t *p, uint32_t v) { p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v; }

static uint8_t *read_file(const char *path, size_t *len) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    *len = (size_t)ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *p = malloc(*len + 4);
    if (fread(p, 1, *len, f) != *len) { free(p); p = NULL; }
    fclose(f);
    return p;
}

// .bfttf -> TTF in place (returns the new length, 0 if it isn't one). Read as little-endian words: the first is
// 0x7F9A0218 ^ key, the second the font's size ^ key, then the font itself, each word XORed with the key. The words
// come in either byte order: swapped (issue #48's files; decoded without the swap they never matched), or in the
// font's own order (the font archives of a firmware dump, e.g. from an emulator's installed firmware). The magic word
// says which.
static size_t bfttf_decode(uint8_t *d, size_t len) {
    static const uint32_t KEY = 0x49621806, MAGIC = 0x7F9A0218;
    if (len < 12) return 0;
    uint32_t w0, w1;
    memcpy(&w0, d, 4);
    memcpy(&w1, d + 4, 4);
    bool swap;
    if ((w0 ^ KEY) == MAGIC) swap = true;
    else if ((w0 ^ __builtin_bswap32(KEY)) == __builtin_bswap32(MAGIC)) swap = false;
    else return 0;
    uint32_t key = swap ? KEY : __builtin_bswap32(KEY);
    uint32_t size = w1 ^ key;
    if (!swap) size = __builtin_bswap32(size);
    size_t words = ((size_t)size + 3) & ~(size_t)3;  // (the last word is padded)
    if (size < 4 || words > len - 8) return 0;
    for (size_t i = 0; i < words; i += 4) {
        uint32_t w;
        memcpy(&w, d + 8 + i, 4);
        w ^= key;
        if (swap) put32(d + i, w);  // (big-endian: the font's own byte order)
        else memcpy(d + i, &w, 4);
    }
    uint32_t ver = be32(d);
    return ver == 0x00010000u || ver == 0x4F54544Fu || ver == 0x74727565u ? size : 0;  // TrueType / 'OTTO' / 'true'
}

// .ttc -> face 0 as its own sfnt (table data copied, offsets rewritten)
static uint8_t *ttc_face0(const uint8_t *f, size_t len, size_t *out_len) {
    if (len < 16 || memcmp(f, "ttcf", 4)) return NULL;
    uint32_t o = be32(f + 12);
    if (o + 12 > len) return NULL;
    uint32_t nt = (uint32_t)f[o + 4] << 8 | f[o + 5];
    size_t total = 12 + 16 * nt;
    for (uint32_t i = 0; i < nt; i++) total += (be32(f + o + 12 + 16 * i + 12) + 3) & ~3u;
    uint8_t *out = calloc(1, total);
    memcpy(out, f + o, 12);
    size_t pos = 12 + 16 * nt;
    for (uint32_t i = 0; i < nt; i++) {
        const uint8_t *e = f + o + 12 + 16 * i;
        uint32_t off = be32(e + 8), n = be32(e + 12);
        if ((size_t)off + n > len) { free(out); return NULL; }
        memcpy(out + 12 + 16 * i, e, 8);  // tag, checksum
        put32(out + 12 + 16 * i + 8, (uint32_t)pos);
        put32(out + 12 + 16 * i + 12, n);
        memcpy(out + pos, f + off, n);
        pos += (n + 3) & ~3u;
    }
    *out_len = total;
    return out;
}

// Does the font map this character to a glyph? (its cmap: format 4 or 12 subtables, Unicode encodings)
static bool font_has(const uint8_t *f, size_t len, uint32_t cp) {
    if (len < 12) return false;
    uint32_t nt = (uint32_t)f[4] << 8 | f[5], cmap = 0, cmap_len = 0;
    for (uint32_t i = 0; i < nt && 12 + 16 * (i + 1) <= len; i++)
        if (!memcmp(f + 12 + 16 * i, "cmap", 4)) { cmap = be32(f + 12 + 16 * i + 8); cmap_len = be32(f + 12 + 16 * i + 12); }
    if (!cmap || (size_t)cmap + cmap_len > len || cmap_len < 4) return false;
    const uint8_t *c = f + cmap, *end = f + cmap + cmap_len;
    uint32_t ns = (uint32_t)c[2] << 8 | c[3];
    for (uint32_t i = 0; i < ns && c + 4 + 8 * (i + 1) <= end; i++) {
        uint32_t plat = (uint32_t)c[4 + 8 * i] << 8 | c[5 + 8 * i], enc = (uint32_t)c[6 + 8 * i] << 8 | c[7 + 8 * i];
        if (!(plat == 0 || (plat == 3 && (enc == 1 || enc == 10)))) continue;  // (Unicode subtables only)
        const uint8_t *t = c + be32(c + 8 + 8 * i);
        if (t + 4 > end) continue;
        uint32_t fmt = (uint32_t)t[0] << 8 | t[1];
        if (fmt == 4 && cp <= 0xFFFF && t + 14 <= end) {
            uint32_t segs = ((uint32_t)t[6] << 8 | t[7]) / 2;
            const uint8_t *ends = t + 14, *starts = ends + 2 * segs + 2, *deltas = starts + 2 * segs, *ranges = deltas + 2 * segs;
            if (ranges + 2 * segs > end) continue;
            for (uint32_t k = 0; k < segs; k++) {
                uint32_t e = (uint32_t)ends[2 * k] << 8 | ends[2 * k + 1], st = (uint32_t)starts[2 * k] << 8 | starts[2 * k + 1];
                if (cp > e) continue;
                if (cp < st) break;
                uint32_t ro = (uint32_t)ranges[2 * k] << 8 | ranges[2 * k + 1], d = (uint32_t)deltas[2 * k] << 8 | deltas[2 * k + 1];
                if (!ro) return ((cp + d) & 0xFFFF) != 0;
                const uint8_t *g = ranges + 2 * k + ro + 2 * (cp - st);
                return g + 2 <= end && ((((uint32_t)g[0] << 8 | g[1]) + (g[0] | g[1] ? d : 0)) & 0xFFFF) != 0;
            }
        } else if (fmt == 12 && t + 16 <= end) {
            uint32_t ng = be32(t + 12);
            for (uint32_t k = 0; k < ng && t + 16 + 12 * (k + 1) <= end; k++) {
                const uint8_t *gr = t + 16 + 12 * k;
                if (cp >= be32(gr) && cp <= be32(gr + 4)) return be32(gr + 8) + (cp - be32(gr)) != 0;
            }
        }
    }
    return false;
}

// The characters the game counts on in every font it's given: a space and "□" (U+25A1), its box for a missing
// character - it looks the box's glyph up at startup without checking for none, and crashed on a PC whose Yu Gothic
// lacked it (issue #45). A substitute without them is passed over for the next one.
static bool font_usable(const uint8_t *f, size_t len) { return font_has(f, len, 0x20) && font_has(f, len, 0x25A1); }

// The game's font engine sizes a font by its OS/2 usWinAscent + usWinDescent: 1.5 em for the console's UD Shin Go
// (1158 + 378 of 1024 units) against the usual 1.0 em, so a substitute draws about 1.5x too large. Give it the console
// font's values; its text then matches the console's size (checked against the real font on the file select screen).
static void match_switch_metrics(uint8_t *d, size_t len) {
    if (len < 12) return;
    unsigned ntab = (unsigned)d[4] << 8 | d[5];
    if (12 + 16 * (size_t)ntab > len) return;
    const uint8_t *head = NULL;
    uint8_t *os2 = NULL;
    for (unsigned i = 0; i < ntab; i++) {
        const uint8_t *e = d + 12 + 16 * i;
        uint32_t off = be32(e + 8), tlen = be32(e + 12);
        if (off > len || tlen > len - off) continue;
        if (!memcmp(e, "head", 4) && tlen >= 20) head = d + off;
        if (!memcmp(e, "OS/2", 4) && tlen >= 78) os2 = d + off;
    }
    if (!head || !os2) return;
    unsigned upem = (unsigned)head[18] << 8 | head[19];
    if (!upem) return;
    unsigned asc = (1158 * upem + 512) / 1024, desc = (378 * upem + 512) / 1024;
    os2[74] = (uint8_t)(asc >> 8), os2[75] = (uint8_t)asc;    // usWinAscent
    os2[76] = (uint8_t)(desc >> 8), os2[77] = (uint8_t)desc;  // usWinDescent
}

#define LUMIOSE_UI_FONT_TYPE 0x4c554d49ull
#define LUMIOSE_UI_ATLAS_TYPE 0x4c554d4aull
#define LUMIOSE_UI_ITEM_ATLAS_TYPE 0x4c554d4bull
#define LUMIOSE_UI_ITEM_TYPE 0x4c560000ull
#define LUMIOSE_UI_MON_TYPE 0x4c570000ull
#define LUMIOSE_UI_TEST_ANIM_TYPE 0x4c580000ull
#include "lumiose_model_protocol.h"
#define LUMIOSE_UI_MODEL_V2_TYPE LUMIOSE_MODEL_V2_TYPE
#define LUMIOSE_UI_MODEL_V2_CAPABILITY LUMIOSE_MODEL_V2_CAPABILITY
#define LUMIOSE_UI_MARKET_PREF_TYPE 0x4c590000ull
static Font lumiose_ui_font;
static int lumiose_ui_font_tried;
static Font lumiose_ui_atlas;
static int lumiose_ui_atlas_tried;
static Font lumiose_ui_item;
static unsigned lumiose_ui_item_id;
static bool lumiose_ui_item_tried;
static Font lumiose_ui_mon;
static unsigned lumiose_ui_mon_cell;
static bool lumiose_ui_mon_tried;
static int lumiose_ui_market_animated = -1;
static Font lumiose_ui_test_anim;
static unsigned lumiose_ui_test_anim_cell;
static bool lumiose_ui_test_anim_requested;
static unsigned lumiose_ui_test_anim_logged = ~0u;
static Font lumiose_ui_market_pref;
static Font lumiose_ui_model_v2;
static unsigned lumiose_ui_model_v2_key;
static bool lumiose_ui_model_v2_requested;
// Never reset the nonce on an in-place reboot; old session files must not match.
static uint64_t lumiose_ui_model_v2_nonce;
static uint64_t lumiose_ui_model_v2_started;

static int load_one_checked(const char *path, Font *ft, bool check);
static int load_one(const char *path, Font *ft) { return load_one_checked(path, ft, false); }
static int load_lumiose_ui_font(const char *path, Font *ft) {
    size_t len = 0;
    uint8_t *data = read_file(path, &len);
    if (!data) return 0;
    const bool sfnt = len >= 1040 && len <= 0x600000 &&
        (!memcmp(data, "OTTO", 4) || !memcmp(data, "\0\1\0\0", 4));
    if (!sfnt) { free(data); return 0; }
    void *mem = hle_alloc(len + 16);
    if (!mem) { free(data); return 0; }
    memcpy(mem, data, len);
    free(data);
    ft->addr = (uint64_t)mem;
    ft->size = len;
    LOG("[pl] loaded game UI font (%zu bytes)\n", len);
    return 1;
}
static int load_one_checked(const char *path, Font *ft, bool check) {
    size_t len;
    uint8_t *d = read_file(path, &len);
    if (!d) return 0;
    size_t n = strlen(path);
    bool console_font = n > 6 && !strcasecmp(path + n - 6, ".bfttf");
    if (console_font) {
        len = bfttf_decode(d, len);
        if (!len) { LOG("[pl] %s: not a valid .bfttf\n", path); free(d); return 0; }
    } else if (len >= 4 && !memcmp(d, "ttcf", 4)) {
        size_t l2;
        uint8_t *f0 = ttc_face0(d, len, &l2);
        free(d);
        if (!f0) { LOG("[pl] %s: bad font collection\n", path); return 0; }
        d = f0;
        len = l2;
    }
    if (!console_font && !OS_FONTS_KNOWN) match_switch_metrics(d, len);  // (a .ttf of the console's own: already so)
    if (check && !font_usable(d, len)) {
        LOG("[pl] %s: no glyph for a space or \"\u25A1\" (U+25A1) - skipped\n", path);
        free(d);
        return 0;
    }
    void *p = hle_alloc(len + 16);
    memcpy(p, d, len);
    free(d);
    ft->addr = (uint64_t)p;
    ft->size = len;
    LOG("[pl] system font %s (%zu bytes)\n", path, len);
    return 1;
}

static int g_fonts_loaded;
RT_ON_RESET(pl_reset) {
    g_fonts_loaded = 0; memset(fonts, 0, sizeof fonts);
    memset(&lumiose_ui_font, 0, sizeof lumiose_ui_font); lumiose_ui_font_tried = 0;
    memset(&lumiose_ui_atlas, 0, sizeof lumiose_ui_atlas); lumiose_ui_atlas_tried = 0;
    memset(&lumiose_ui_item, 0, sizeof lumiose_ui_item); lumiose_ui_item_tried = false; lumiose_ui_item_id = 0;
    memset(&lumiose_ui_mon, 0, sizeof lumiose_ui_mon); lumiose_ui_mon_tried = false; lumiose_ui_mon_cell = 0;
    memset(&lumiose_ui_test_anim, 0, sizeof lumiose_ui_test_anim);
    memset(&lumiose_ui_model_v2, 0, sizeof lumiose_ui_model_v2);
    lumiose_ui_model_v2_requested = false;
    lumiose_ui_test_anim_cell = 0; lumiose_ui_test_anim_requested = false; lumiose_ui_test_anim_logged = ~0u;
    memset(&lumiose_ui_market_pref, 0, sizeof lumiose_ui_market_pref); lumiose_ui_market_animated = -1;
}  // (they were in the HLE heap)

const char *pl_prompt_set(void);  // (below: the button prompt set)

static void load_fonts(void) {
    if (g_fonts_loaded) return;
    g_fonts_loaded = 1;
    const char *env = getenv("LARECOMP_FONT");
    // per type: the console's own file(s), then a substitute of that same language
    static const char *const std[] = {"fonts/nintendo_udsg-r_std_003.bfttf", "fonts/nintendo_udsg-r_std_003.ttf",
                                     "fonts/nintendo_udsgr_std_003.ttf", "fonts/nintendo_udsgr_std_003.bfttf",
                                     "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc", "C:/Windows/Fonts/YuGothR.ttc",
                                     "C:/Windows/Fonts/YuGothM.ttc",
                                     "/System/Library/Fonts/Supplemental/Arial.ttf", "C:/Windows/Fonts/arial.ttf",
                                     // Linux: DejaVu Sans (Debian / Ubuntu, Arch, Fedora). Not Noto Sans CJK: CFF
                                     // outlines, which the game's font engine crashes on (it wants TrueType)
                                     "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                                     "/usr/share/fonts/TTF/DejaVuSans.ttf",
                                     "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf", NULL};
    static const char *const zh_cn[] = {"fonts/nintendo_udsg-r_org_zh-cn_003.bfttf",
                                        "fonts/nintendo_udsg-r_org_zh-cn_003.ttf",
                                        "/System/Library/Fonts/Hiragino Sans GB.ttc",
                                        "/System/Library/Fonts/Supplemental/Hiragino Sans GB.ttc",
                                        "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
                                        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                                        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", NULL};
    static const char *const zh_cn_ext[] = {"fonts/nintendo_udsg-r_ext_zh-cn_003.bfttf",
                                            "fonts/nintendo_udsg-r_ext_zh-cn_003.ttf", NULL};
    static const char *const zh_tw[] = {"fonts/nintendo_udjxh-db_zh-tw_003.bfttf",
                                        "fonts/nintendo_udjxh-db_zh-tw_003.ttf", "C:/Windows/Fonts/msjh.ttc",
                                        // (PingFang carries both, but a collection copies only face 0 out: Simplified)
                                        "/System/Library/Fonts/PingFang.ttc",
                                        "/System/Library/Fonts/Supplemental/Songti.ttc",
                                        "/usr/share/fonts/truetype/arphic/uming.ttc", NULL};
    static const char *const ko[] = {"fonts/nintendo_udsg-r_ko_003.bfttf", "fonts/nintendo_udsg-r_ko_003.ttf",
                                     "/System/Library/Fonts/AppleSDGothicNeo.ttc", "C:/Windows/Fonts/malgun.ttf",
                                     "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
                                     "/usr/share/fonts/nanum/NanumGothic.ttf", NULL};
    static const char *const ext[] = {"fonts/nintendo_ext_003.bfttf", "fonts/nintendo_ext_003.ttf", NULL};
    static const char *const *const chains[N_FONT_TYPES] = {std, zh_cn, zh_cn_ext, zh_tw, ko, ext};
    extern const char *settings_language(void);
    bool cyrillic = !strcmp(settings_language(), "ru");
    char bundled[1100];
    // Xbox / PlayStation / keyboard prompts (setting prompts, or auto by the controller): the button glyphs relabelled
    // (tools/za/xbox_font.py, keyboard_font.py) - Nintendo Ext from that set's file when there is one
    const char *set = pl_prompt_set();
    LOG("[pl] button prompts: %s\n", set ? set : "Nintendo");
    if (set) {
        char path[64];
        snprintf(path, sizeof path, "fonts/nintendo_ext_003_%s.ttf", set);
        load_one(path, &fonts[F_EXT]);
    }
    for (int t = 0; t < N_FONT_TYPES; t++) {
        if (env) load_one(env, &fonts[t]);  // (a forced font: it is what the player asked for, in any language)
        for (size_t i = 0; !fonts[t].addr && chains[t][i]; i++) {
            const char *f = chains[t][i];
            bool own = strncmp(f, "fonts/", 6) == 0;  // (the console's own files: as they are)
            // Standard, before the OS's fonts where none is known: the bundled BIZ UDPGothic (a Japanese gothic
            // too: not for Russian)
            if (!OS_FONTS_KNOWN && t == F_STD && !own && !cyrillic && i && strncmp(chains[t][i - 1], "fonts/", 6) == 0 &&
                rt_resource("BIZUDPGothic-Regular.ttf", "third_party/fonts/BIZUDPGothic/BIZUDPGothic-Regular.ttf", bundled, sizeof bundled) &&
                load_one_checked(bundled, &fonts[t], true))
                break;
            if (t == F_STD && cyrillic && (strstr(f, "/System/Library/Fonts/ヒラギノ") || strstr(f, "YuGoth"))) continue;
            load_one_checked(f, &fonts[t], !own);
        }
    }
    if (!fonts[F_STD].addr && rt_resource("DejaVuSans.ttf", "third_party/fonts/DejaVu/DejaVuSans.ttf", bundled, sizeof bundled))
        load_one_checked(bundled, &fonts[F_STD], true);
    if (!fonts[F_STD].addr)  // (only a broken install: the app ships DejaVu Sans)
        FATAL("no font for the game's text: import the Switch fonts in Settings (Game font), or reinstall %s\n",
              g_game_is_la ? "LAS Recomp" : "ZA Recomp");
}

// [Matroskin] Resolve the current style for fallback assets. The live font selects its glyph bank at draw time.
const char *pl_prompt_set(void) {
    extern int input_prompt_style(void);
    switch (input_prompt_style()) {
    case PROMPTS_KEYBOARD: return "keyboard";
    case PROMPTS_XBOX: return "xbox";
    case PROMPTS_PLAYSTATION: return "playstation";
    case PROMPTS_STEAMDECK: return "steamdeck";
    case PROMPTS_NINTENDO: return "nintendo";
    default: return NULL;
    }
}

// SharedFontType: 0 Standard, 1 ChineseSimple, 2 ChineseSimpleExt, 3 ChineseTraditional, 4 Korean, 5 NintendoExt
// Full-identity model requests do not reverse-map ambiguous atlas cells.
static const Font *lumiose_model_v2(uint64_t type) {
    lumiose_ui_model_v2.size = 0;
    LumioseModelIdentity identity;
    if (!lumiose_model_decode(type, &identity)) return &lumiose_ui_model_v2;
    const unsigned key = identity.key, species = identity.species, form = identity.form;
    const unsigned gender = identity.gender, shiny = identity.shiny;
    const int model = lumiose_icon_model(species);
    const char *root = getenv("LUMIOSE_UI_MODEL_ROOT");
    if (model < 0 || !root || !*root) return &lumiose_ui_model_v2;
    char path[4096], pending[4096], marker[64] = {0};
    int n = snprintf(path, sizeof path, "%s/ready.txt", root);
    if (n < 0 || (size_t)n >= sizeof path) return &lumiose_ui_model_v2;
    FILE *f = fopen(path, "rb");
    if (!f) return &lumiose_ui_model_v2;
    bool capable = fgets(marker, sizeof marker, f) != NULL;
    marker[strcspn(marker, "\r\n")] = 0;
    capable = capable && !strcmp(marker, "model-preview-v2");
    fclose(f);
    if (!capable) return &lumiose_ui_model_v2;
    if (!lumiose_ui_model_v2_requested || lumiose_ui_model_v2_key != key) {
        if (lumiose_ui_model_v2_nonce == UINT64_MAX) return &lumiose_ui_model_v2;
        ++lumiose_ui_model_v2_nonce;
        int a = snprintf(path, sizeof path, "%s/request.txt", root);
        int b = snprintf(pending, sizeof pending, "%s/request.pending", root);
        if (a < 0 || b < 0 || (size_t)a >= sizeof path || (size_t)b >= sizeof pending) return &lumiose_ui_model_v2;
        f = fopen(pending, "wb");
        bool ok = f && fprintf(f, "v2 %u %llu %d %u %u %u\n", key,
            (unsigned long long)lumiose_ui_model_v2_nonce, model, form, gender, shiny) > 0;
        if (f && fclose(f)) ok = false;
        if (ok) ok = SDL_RenamePath(pending, path);
        if (!ok) { SDL_RemovePath(pending); return &lumiose_ui_model_v2; }
        lumiose_ui_model_v2_requested = true;
        lumiose_ui_model_v2_key = key;
        lumiose_ui_model_v2_started = SDL_GetTicks();
        lumiose_ui_test_anim_requested = false;
        LOG("[pl] model v2 species %u model %d form %u gender %u shiny %u nonce %llu\n",
            species, model, form, gender, shiny, (unsigned long long)lumiose_ui_model_v2_nonce);
    }
    // A bounded loading period cannot leave an unavailable model blank forever.
    lumiose_ui_model_v2.size = SDL_GetTicks() - lumiose_ui_model_v2_started < 60000 ? 1 : 0;
    n = snprintf(path, sizeof path, "%s/v2-%u/status.txt", root, key);
    if (n < 0 || (size_t)n >= sizeof path) return &lumiose_ui_model_v2;
    f = fopen(path, "rb");
    if (!f) return &lumiose_ui_model_v2;
    unsigned status_key = 0; unsigned long long nonce = 0; char status[16] = {0};
    int count = fscanf(f, "%u %llu %15s", &status_key, &nonce, status); fclose(f);
    if (count != 3 || status_key != key || nonce != lumiose_ui_model_v2_nonce) return &lumiose_ui_model_v2;
    if (!strcmp(status, "error")) { lumiose_ui_model_v2.size = 0; return &lumiose_ui_model_v2; }
    if (strcmp(status, "ready")) return &lumiose_ui_model_v2;
    n = snprintf(path, sizeof path, "%s/v2-%u/frame.rgba", root, key);
    if (n < 0 || (size_t)n >= sizeof path) return &lumiose_ui_model_v2;
    const size_t length = 192u * 192u * 4u;
    uint8_t *data = malloc(length);
    f = data ? fopen(path, "rb") : NULL;
    bool complete = f && fread(data, 1, length, f) == length && fgetc(f) == EOF;
    if (f) fclose(f);
    if (complete) {
        if (!lumiose_ui_model_v2.addr) lumiose_ui_model_v2.addr = (uint64_t)hle_alloc(length);
        if (lumiose_ui_model_v2.addr) {
            memcpy((void *)(uintptr_t)lumiose_ui_model_v2.addr, data, length);
            lumiose_ui_model_v2.size = length;
        }
    }
    free(data);
    return &lumiose_ui_model_v2;
}

// \\\Matroskin///:
static const char *lumiose_item_directory(void) {
    const char *directory = getenv("LUMIOSE_UI_ITEMS");
    return directory && *directory ? directory : getenv("LUMIOSE_UI_ICONS");
}

static const Font *lumiose_item_atlas(void) {
    static Font payload;
    static bool tried;
    if (tried) return &payload;
    tried = true;
    uint16_t cells[LUMIOSE_ITEM_IDS];
    SDL_Surface *atlas = lumiose_build_item_atlas(lumiose_item_directory(), cells);
    if (!atlas) return &payload;
    const uint16_t *aliases = lumiose_item_aliases(lumiose_item_directory());
    for (unsigned item = 1; item < LUMIOSE_ITEM_IDS; ++item)
        if (cells[item] == UINT16_MAX && aliases[item]) cells[item] = cells[aliases[item]];
    const size_t row = (size_t)atlas->w * 4;
    const size_t size = sizeof(cells) + row * (size_t)atlas->h;
    uint8_t *mem = hle_alloc(size);
    if (mem) {
        memcpy(mem, cells, sizeof(cells));
        for (int y = 0; y < atlas->h; ++y)
            memcpy(mem + sizeof(cells) + y * row, (const uint8_t *)atlas->pixels + y * (size_t)atlas->pitch, row);
        payload.addr = (uint64_t)mem;
        payload.size = size;
    }
    SDL_DestroySurface(atlas);
    return &payload;
}

// [Matroskin] Chat font types leave all existing game font requests intact.
static const Font *font_for(uint64_t type) {
    if (type == 0x43485443u) {
        static const Font capability = {.addr = 0, .size = 1};
        return &capability;
    }
    if (type == 0x43485452u || type == 0x43485442u) {
        static Font chat[2];
        static bool tried[2];
        const int weight = type == 0x43485442u;
        if (!tried[weight]) {
            tried[weight] = true;
            char path[4096];
            const char *windows = getenv("WINDIR");
            const int n = snprintf(path,sizeof path,"%s/Fonts/%s",windows ? windows : "C:/Windows",weight ? "seguisb.ttf" : "segoeui.ttf");
            if (n > 0 && (size_t)n < sizeof path) load_lumiose_ui_font(path,&chat[weight]);
            // [Matroskin] Other hosts use the existing bundled regular and bold faces.
            if (!chat[weight].addr && rt_resource(weight ? "DejaVuSans-Bold.ttf" : "DejaVuSans.ttf",
                    weight ? "third_party/fonts/DejaVu/DejaVuSans-Bold.ttf" : "third_party/fonts/DejaVu/DejaVuSans.ttf",path,sizeof path))
                load_lumiose_ui_font(path,&chat[weight]);
        }
        return &chat[weight];
    }

    if (type == LUMIOSE_UI_MODEL_V2_TYPE) {
        static const Font capability = {.addr = 0, .size = LUMIOSE_UI_MODEL_V2_CAPABILITY};
        return &capability;
    }
    if ((type & 0xff000000ull) == LUMIOSE_UI_MODEL_V2_TYPE) return lumiose_model_v2(type);
    load_fonts();
    if ((type & 0xffffff00ull) == LUMIOSE_UI_MARKET_PREF_TYPE) {
        char path[4096], temp[4096];
        const char *root = rt_data_root();
        int n = root ? snprintf(path, sizeof path, "%s/lumiose-market-cards.txt", root) : -1;
        bool valid_path = n >= 0 && (size_t)n < sizeof path;
        if (lumiose_ui_market_animated < 0) {
            lumiose_ui_market_animated = 0;
            FILE *in = valid_path ? fopen(path, "rb") : NULL;
            if (in) { int c = fgetc(in); if (c == '1') lumiose_ui_market_animated = 1; fclose(in); }
        }
        unsigned action = (unsigned)(type & 0xffu);
        if (action == 1 || action == 2) {
            lumiose_ui_market_animated = action == 2;
            n = valid_path ? snprintf(temp, sizeof temp, "%s.tmp", path) : -1;
            if (n >= 0 && (size_t)n < sizeof temp) {
                FILE *out = fopen(temp, "wb");
                bool ok = out && fputs(lumiose_ui_market_animated ? "1\n" : "0\n", out) >= 0;
                if (out && fclose(out) != 0) ok = false;
                if (ok) ok = SDL_RenamePath(temp, path);
                if (!ok) { SDL_RemovePath(temp); LOG("[pl] could not save market-card preference\n"); }
            }
        }
        lumiose_ui_market_pref.size = lumiose_ui_market_animated ? 2 : 1;
        return &lumiose_ui_market_pref;
    }
    // Local renderer service; no model or texture assets are distributed.
    if ((type & 0xffff0000ull) == LUMIOSE_UI_TEST_ANIM_TYPE) {
        const char *path = NULL;
        const char *root = getenv("LUMIOSE_UI_MODEL_ROOT");
        char ready_path[4096];
        if (root && *root) {
            const int n = snprintf(ready_path, sizeof ready_path, "%s/ready.txt", root);
            FILE *ready = n >= 0 && (size_t)n < sizeof ready_path ? fopen(ready_path, "rb") : NULL;
            if (ready) fclose(ready); else root = NULL;
        }
        const unsigned cell = (unsigned)(type & 0xffffu);
        char path_buffer[4096];
        if (cell == 0xffffu) {
            if (root && *root && (lumiose_ui_test_anim_requested || lumiose_ui_model_v2_requested)) {
                const int n = snprintf(path_buffer, sizeof path_buffer, "%s/request.txt", root);
                if (n >= 0 && (size_t)n < sizeof path_buffer) {
                    FILE *request = fopen(path_buffer, "wb");
                    if (request) fclose(request);
                }
                LOG("[pl] animated model preview stopped\n");
            }
            lumiose_ui_test_anim_requested = false;
            lumiose_ui_model_v2_requested = false; lumiose_ui_model_v2.size = 0;
            lumiose_ui_test_anim_logged = ~0u;
            lumiose_ui_test_anim.size = 0;
            return &lumiose_ui_test_anim;
        }
        if (root && *root) {
            if (!lumiose_ui_test_anim_requested || lumiose_ui_test_anim_cell != cell) {
                lumiose_ui_test_anim_requested = true;
                lumiose_ui_test_anim_cell = cell;
                lumiose_ui_test_anim.size = 0;
                int model = -1;
                unsigned form = 0;
                for (uint32_t i = 0; i < kIconIndexCount; ++i) {
                    const struct IconIndex *entry = &kIconIndex[i];
                    if (entry->cell != (cell & 0x7fffu)) continue;
                    model = lumiose_icon_model(entry->species);
                    form = entry->form;
                    break;
                }
                const int n = snprintf(path_buffer, sizeof path_buffer, "%s/request.txt", root);
                if (n >= 0 && (size_t)n < sizeof path_buffer) {
                    FILE *request = fopen(path_buffer, "wb");
                    if (request) { if (model >= 0) fprintf(request, "%u %d %u %u\n", cell, model, form, (cell & 0x8000u) != 0); fclose(request); }
                }
                // One byte denotes a valid selection whose model is loading.
                if (model >= 0) lumiose_ui_test_anim.size = 1;
                LOG("[pl] animated model request: cell %u model %d form %u\n", cell, model, form);
            }
            const int n = snprintf(path_buffer, sizeof path_buffer, "%s/cell-%u/frame.rgba", root, cell);
            path = n >= 0 && (size_t)n < sizeof path_buffer ? path_buffer : NULL;
        } else if (cell != 0) path = NULL;
        if (path) {
            size_t length = 0;
            uint8_t *data = read_file(path, &length);
            if (data && length == 192u * 192u * 4u) {
                if (!lumiose_ui_test_anim.addr) lumiose_ui_test_anim.addr = (uint64_t)hle_alloc(length);
                if (lumiose_ui_test_anim.addr) {
                    memcpy((void *)(uintptr_t)lumiose_ui_test_anim.addr, data, length);
                    lumiose_ui_test_anim.size = length;
                    if (root && lumiose_ui_test_anim_logged != cell) {
                        LOG("[pl] animated model frame loaded for cell %u\n", cell);
                        lumiose_ui_test_anim_logged = cell;
                    }
                }
            }
            free(data);
        } else lumiose_ui_test_anim.size = 0;
        return &lumiose_ui_test_anim;
    }
    if ((type & 0xffff0000ull) == LUMIOSE_UI_MON_TYPE) {
        const unsigned cell = (unsigned)(type & 0xffffu);
        if (!lumiose_ui_mon_tried || lumiose_ui_mon_cell != cell) {
            lumiose_ui_mon_tried = true;
            lumiose_ui_mon_cell = cell;
            lumiose_ui_mon.size = 0;
            SDL_Surface *image = lumiose_build_mon_detail(getenv("LUMIOSE_UI_ICONS"), cell & 0x7fffu, (cell & 0x8000u) != 0);
            if (image) {
                if (!lumiose_ui_mon.addr) lumiose_ui_mon.addr = (uint64_t)hle_alloc(160 * 160 * 4);
                if (lumiose_ui_mon.addr) {
                    for (int y = 0; y < 160; ++y)
                        memcpy((void *)(uintptr_t)(lumiose_ui_mon.addr + (uint64_t)y * 160 * 4),
                               (const uint8_t *)image->pixels + (size_t)y * image->pitch, 160 * 4);
                    lumiose_ui_mon.size = 160 * 160 * 4;
                }
                SDL_DestroySurface(image);
            }
        }
        return &lumiose_ui_mon;
    }
    if (type == LUMIOSE_UI_ITEM_ATLAS_TYPE) return lumiose_item_atlas();
    if ((type & 0xffff0000ull) == LUMIOSE_UI_ITEM_TYPE) {
        const unsigned item = (unsigned)(type & 0xffffu);
        if (!lumiose_ui_item_tried || lumiose_ui_item_id != item) {
            lumiose_ui_item_tried = true;
            lumiose_ui_item_id = item;
            lumiose_ui_item.size = 0;
            SDL_Surface *image = lumiose_build_item_detail(lumiose_item_directory(), item);
            if (image) {
                if (!lumiose_ui_item.addr) lumiose_ui_item.addr = (uint64_t)hle_alloc(160 * 160 * 4);
                if (lumiose_ui_item.addr) {
                for (int y = 0; y < 160; ++y)
                    memcpy((void *)(uintptr_t)(lumiose_ui_item.addr + (uint64_t)y * 160 * 4),
                           (const uint8_t *)image->pixels + (size_t)y * image->pitch, 160 * 4);
                lumiose_ui_item.size = 160 * 160 * 4;
                }
                SDL_DestroySurface(image);
            }
        }
        return &lumiose_ui_item;
    }
    if (type == LUMIOSE_UI_ATLAS_TYPE) {
        if (!lumiose_ui_atlas_tried) {
            lumiose_ui_atlas_tried = 1;
            SDL_Surface *atlas = lumiose_build_icon_atlas(getenv("LUMIOSE_UI_ICONS"));
            if (atlas) {
                const size_t row = (size_t)atlas->w * 4, len = row * (size_t)atlas->h;
                uint8_t *mem = hle_alloc(len);
                if (mem) {
                for (int y = 0; y < atlas->h; ++y)
                    memcpy(mem + (size_t)y * row, (const uint8_t *)atlas->pixels + (size_t)y * atlas->pitch, row);
                lumiose_ui_atlas.addr = (uint64_t)mem;
                lumiose_ui_atlas.size = len;
                }
                SDL_DestroySurface(atlas);
                LOG("[pl] loaded game-derived UI icon atlas (%zu bytes)\n", len);
            }
        }
        return &lumiose_ui_atlas;
    }
    if (type == LUMIOSE_UI_FONT_TYPE) {
        if (!lumiose_ui_font_tried) {
            lumiose_ui_font_tried = 1;
            const char *path = getenv("LUMIOSE_UI_FONT");
            if (path && *path) load_lumiose_ui_font(path, &lumiose_ui_font);
        }
        return lumiose_ui_font.addr ? &lumiose_ui_font : &fonts[F_STD];
    }

    // a type this OS gave us no font for (a Linux without a CJK font, say): Standard, as a missing dump does too
    if (type >= N_FONT_TYPES || !fonts[type].addr) return &fonts[F_STD];
    return &fonts[type];
}

HLE_FUNC("_ZN2nn2pl22GetSharedFontLoadStateENS0_14SharedFontTypeE", pl_get_load_state) { c->x[0] = 1; }
HLE_FUNC("_ZN2nn2pl20GetSharedFontAddressENS0_14SharedFontTypeE", pl_get_address) { c->x[0] = font_for(c->x[0])->addr; }
HLE_FUNC("_ZN2nn2pl17GetSharedFontSizeENS0_14SharedFontTypeE", pl_get_size) { c->x[0] = font_for(c->x[0])->size; }
