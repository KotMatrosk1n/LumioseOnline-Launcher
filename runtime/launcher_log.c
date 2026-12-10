// logs/launcher.log: what the start screen did, kept across starts. logs/play.log only exists once the game is set up and
// is rewritten at every start (an update's relaunch alone takes the previous one away), and helpers' own logs sit in
// hidden folders, so a failed setup or build could leave nothing to send (#99). Here: appended, opened and closed per line
// (a crash loses nothing), the old part moved to launcher-anterior.log past 1 MB. Only events: system, paths, helpers that
// failed or didn't start, what the start screen showed, crashes. rt_launcher_log also writes the line to stderr.
#include <pthread.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#ifdef _WIN32
#include <io.h>
#include <windows.h>
#else
#include <sys/file.h>
#endif

#include "rt.h"

static char g_path[1200];
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;

static bool lock_log(FILE *f) {
#ifdef _WIN32
    OVERLAPPED at = {0};
    return LockFileEx((HANDLE)_get_osfhandle(fileno(f)), LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, &at);
#else
    int status;
    do { status = flock(fileno(f), LOCK_EX); } while (status < 0 && errno == EINTR);
    return status == 0;
#endif
}

static void rotate_log(FILE *current, const char *old) {
    struct stat status;
    if (!lock_log(current) || fstat(fileno(current), &status) != 0 ||
        !S_ISREG(status.st_mode) || status.st_size <= 1024 * 1024) return;
    char tmp[1240];
    int fd = -1;
    for (unsigned i = 0; i < 10; i++) {
        int n = snprintf(tmp, sizeof tmp, "%s.%u.tmp", old, i);
        if (n < 0 || (size_t)n >= sizeof tmp) return;
        fd = open(tmp, O_CREAT | O_EXCL | O_WRONLY
#ifdef _WIN32
                  | O_BINARY
#endif
                  , 0600);
        if (fd >= 0) break;
        if (errno != EEXIST) return;
    }
    if (fd < 0) return;
    FILE *backup = fdopen(fd, "wb");
    bool ok = false;
    if (backup) {
        char buffer[8192];
        rewind(current);
        size_t bytes;
        ok = true;
        while ((bytes = fread(buffer, 1, sizeof buffer, current)) != 0) {
            if (fwrite(buffer, 1, bytes, backup) != bytes) { ok = false; break; }
        }
        ok = ok && !ferror(current) && fflush(backup) == 0;
#ifdef _WIN32
        ok = ok && _commit(fd) == 0;
#else
        ok = ok && fsync(fd) == 0;
#endif
        if (fclose(backup) != 0) ok = false;
    } else close(fd);
#ifdef _WIN32
    if (ok) ok = MoveFileExA(tmp, old, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH);
#else
    if (ok) ok = rename(tmp, old) == 0;
#endif
    if (ok) (void)ftruncate(fileno(current), 0);
    else unlink(tmp);
}

static void put(const char *line) {
    if (!g_path[0]) return;
    pthread_mutex_lock(&g_lock);
    FILE *f = fopen(g_path, "ab");
    if (f) {
        lock_log(f);  // [Matroskin] Closing the stream releases the lock after its last write.
        char at[32] = "";
        time_t now = time(NULL);
        struct tm *t = localtime(&now);
        if (t) strftime(at, sizeof at, "%H:%M:%S ", t);
        fputs(at, f);
        fputs(line, f);
        if (line[0] && line[strlen(line) - 1] != '\n') fputc('\n', f);
        fclose(f);
    }
    pthread_mutex_unlock(&g_lock);
}

void launcher_log_file(const char *fmt, ...) {
    char line[1400];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof line, fmt, ap);
    va_end(ap);
    put(line);
}

void rt_launcher_log(const char *fmt, ...) {
    char line[1400];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof line, fmt, ap);
    va_end(ap);
    fputs(line, stderr);
    put(line);
}

// (the data root is the working directory by now: runtime/paths.c)
void launcher_log_open(void) {
    char dir[1024];
    if (!getcwd(dir, sizeof dir)) return;
#ifdef _WIN32
    CreateDirectoryA("logs", NULL);
#else
    mkdir("logs", 0755);
#endif
    char path[1200], old[1200];
    snprintf(path, sizeof path, "%s/logs/launcher.log", dir);
    snprintf(old, sizeof old, "%s/logs/launcher-anterior.log", dir);
    FILE *current = fopen(path, "ab+");
    if (current) { rotate_log(current, old); fclose(current); }
    snprintf(g_path, sizeof g_path, "%s", path);
    char date[40] = "";
    time_t now = time(NULL);
    struct tm *t = localtime(&now);
    if (t) strftime(date, sizeof date, "%Y-%m-%d %H:%M:%S", t);
    launcher_log_file("======== start %s, data folder %s\n", date, dir);
#ifdef _WIN32
    char exe[MAX_PATH] = "";
    GetModuleFileNameA(NULL, exe, sizeof exe);
    ULARGE_INTEGER avail;
    if (GetDiskFreeSpaceExA(dir, &avail, NULL, NULL))
        launcher_log_file("program %s, %.1f GB free on the data folder's drive\n", exe, (double)avail.QuadPart / (1024.0 * 1024.0 * 1024.0));
#endif
}
