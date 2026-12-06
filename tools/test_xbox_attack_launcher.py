"""Exercise the real launcher scheduling/argv on a scratch filesystem, without ImGui/game."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

ROOT=Path(__file__).resolve().parents[1]
source=(ROOT/'runtime/ui/launcher.mm').read_text(encoding='utf-8')
start=source.index('#define PROMPTS_VERSION')
stop=source.index('// progress (the overlay',start)
code=r'''
#include <assert.h>
#include <atomic>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <vector>
#include <sys/stat.h>
#include <unistd.h>
#include <utime.h>
#ifdef _WIN32
#include <direct.h>
#define mkdir(path,mode) _mkdir(path)
#endif
#include "runtime/xbox_attack_layout.h"
#define PLAT_EXE_SUFFIX ".exe"
typedef int PlatProc;
static std::string g_root;
static int16_t g_bind_pad[16],g_bind_key[24],g_bind_mouse[16];
static struct {bool xbox_attack_layout; int mouse_camera;} g_settings;
static void settings_load(void) {}
static unsigned spawned,waited,killed;
static bool available=true;
static std::vector<std::string> last_args;
static bool file_exists(const std::string &p) {struct stat s;return !stat(p.c_str(),&s);}
static bool is_dir(const std::string &p) {struct stat s;return !stat(p.c_str(),&s)&&S_ISDIR(s.st_mode);}
static void rt_launcher_log(const char *, ...) {}
static bool rt_resource(const char *,const char *,char *p,size_t n) {snprintf(p,n,"packaged-helper.exe");return available;}
static int plat_spawn(const char *const *a,const char *,bool) {
    last_args.clear();for(int i=0;a[i];i++)last_args.push_back(a[i]);return ++spawned;
}
static int plat_proc_wait(int,bool wait) {if(wait)waited++;return wait?0:-1;}
static void plat_proc_kill(int) {killed++;}
''' + source[start:stop] + r'''
static void write(const char *path,const std::string &data) {FILE *f=fopen(path,"wb");assert(f);fwrite(data.data(),1,data.size(),f);fclose(f);}
static std::string stamp() {return prompts_stamp(prompt_romfs(g_root));}
static void marked(const char *path,int ready) {write(path,stamp()+" "+std::to_string(ready));}
static void reset_attempts(void) {unlink("textures/prompts.tried");}
static void put64(uint8_t *p,uint64_t n) {for(int i=0;i<8;i++)p[i]=(uint8_t)(n>>(8*i));}
static void assert_spawned_with(const char *romfs,bool xbox_only) {
    bool input=false,mode=false;
    for(size_t i=0;i<last_args.size();i++) {
        if(last_args[i]=="--romfs" && i+1<last_args.size())input=last_args[i+1]==romfs;
        if(last_args[i]=="--xbox-attack-layout-only")mode=true;
    }
    assert(input && mode==xbox_only);
}
int main(void) {
    mkdir("game",0755);mkdir("game/exefs",0755);g_root="game";
    mkdir("textures",0755);mkdir("textures/prompts",0755);
    mkdir("mods",0755);mkdir(XBOX_ATTACK_BASE,0755);mkdir(XBOX_ATTACK_ROOT,0755);
    mkdir(XBOX_ATTACK_ROOT "/ui",0755);mkdir(XBOX_ATTACK_ROOT "/ui/data",0755);
    mkdir(XBOX_ATTACK_ROOT "/ui/data/btl_app",0755);
    write("game/exefs/main",std::string(128,'x'));
    mkdir("game/romfs",0755);mkdir("game/romfs/arc",0755);
    write("game/romfs/arc/data.trpfs","split data");
    assert(!prompts_wanted() && !make_prompts(true) && spawned==0);
    write("game/romfs/arc/data.trpfd","split index");
    assert(prompt_romfs(g_root)=="game/romfs" && prompts_wanted());
    available=false;assert(!prompts_wanted());available=true;
    marked("textures/prompts/.made",1);assert(!prompts_wanted() && xbox_layout_wanted(stamp()));
    write(XBOX_ATTACK_STATUS,stamp());assert(xbox_layout_wanted(stamp()));
    marked(XBOX_ATTACK_STATUS,2);assert(xbox_layout_wanted(stamp()));
    // A known unsupported source is remembered, so icons are not regenerated forever.
    marked(XBOX_ATTACK_STATUS,0);assert(!xbox_layout_wanted(stamp()));
    // Positive status without assets or with corrupt metadata must be repaired.
    marked(XBOX_ATTACK_STATUS,1);assert(xbox_layout_wanted(stamp()));
    write(XBOX_ATTACK_METADATA,"truncated");assert(xbox_layout_wanted(stamp()));
    uint8_t meta[80]={0};memcpy(meta,"ZAXBOX01",8);
    uint64_t values[]={512,1,0,16,1,32,64,96,128};
    for(int i=0;i<9;i++)put64(meta+8+8*i,values[i]);
    write(XBOX_ATTACK_METADATA,std::string((char *)meta,sizeof meta));
    write(XBOX_ATTACK_HOST,std::string(512,'x'));assert(!xbox_layout_wanted(stamp()));
    std::string before=stamp();write("game/romfs/arc/data.trpfd","new index with another size");
    assert(stamp()!=before && prompts_wanted() && xbox_layout_wanted(stamp()));
    marked("textures/prompts/.made",1);
    before=stamp();write("game/romfs/arc/data.trpfs","new data with another size");
    assert(stamp()!=before && prompts_wanted());
    write("game/romfs.bin","legacy image");
    assert(prompt_romfs(g_root)=="game/romfs.bin");
    before=stamp();write("game/romfs.bin","new image with another size");
    assert(stamp()!=before && prompts_wanted());
    marked("textures/prompts/.made",1);marked(XBOX_ATTACK_STATUS,1);assert(!prompts_wanted());
    before=stamp();struct stat main_stat;assert(!stat("game/exefs/main",&main_stat));
    std::string changed_main(128,'x');changed_main[64]='y';write("game/exefs/main",changed_main);
    struct utimbuf times={main_stat.st_atime,main_stat.st_mtime};assert(!utime("game/exefs/main",&times));
    assert(stamp()!=before && prompts_wanted()); // real game version even if size/mtime were preserved
    marked("textures/prompts/.made",1);marked(XBOX_ATTACK_STATUS,1);
    before=stamp();g_bind_pad[0]=1;assert(stamp()!=before && prompts_wanted());
    marked("textures/prompts/.made",1);marked(XBOX_ATTACK_STATUS,0);assert(!prompts_wanted());
    unlink(XBOX_ATTACK_STATUS);unlink("textures/prompts/.made");
    marked("textures/prompts.tried",3);assert(!prompts_wanted());reset_attempts();
    assert(make_prompts(true) && spawned==1 && waited==1);
    assert_spawned_with("game/romfs.bin",false);
    unlink("game/romfs.bin");
    reset_attempts();
    g_settings.xbox_attack_layout=false;launcher_prompts_kick("game");assert(spawned==2 && waited==1);
    assert_spawned_with("game/romfs",false);
    reset_attempts();g_settings.xbox_attack_layout=true;
    xbox_layout_before_play();
    assert_spawned_with("game/romfs",true);
    assert(make_prompts(true) && spawned==4 && waited==3 && killed==1);
    assert_spawned_with("game/romfs",false);
    puts("PASS: split and image inputs, both split cache identities, missing/corrupt resources, game/binding updates, retry cap and normal helper arguments");
}
'''
with tempfile.TemporaryDirectory(prefix='xbox-launcher-') as td:
    tmp=Path(td);c=tmp/'test.cpp';c.write_text(code,encoding='utf-8')
    exe=tmp/('test.exe' if os.name=='nt' else 'test')
    subprocess.run(shlex.split(os.environ.get('CXX','clang++'))+['-std=c++17','-O2','-I',str(ROOT),str(c),'-o',str(exe)],check=True)
    subprocess.run([str(exe)],cwd=tmp,check=True)
assert 'make_prompts(true);' in source[source.index('check:\n'):source.index('done:\n',source.index('check:\n'))]
assert 'xbox_layout_before_play();' in source[source.index('// play: hand the window to the game'):]
ui=(ROOT/'runtime/ui/controls_ui.mm').read_text(encoding='utf-8')
assert 'TR("Xbox attack layout", "Layout de golpes Xbox")' in ui
packager=(ROOT/'tools/lumiose/package_release.py').read_text(encoding='utf-8')
assert '--prompt-schema' in packager and "n == 'zaprompts' else a.support / n" in packager
print('PASS: setup integration, PT/EN option and Windows release helper inclusion/gate')
