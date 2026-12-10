// macOS / Linux session log (included by macos.c and linux.c): lasrecomp.log in the data folder is always the latest
// run; a new start moves the previous one aside as lasrecomp-backup-<YYYYMMDD-HHMMSS>-<pid>.log (its last write, the
// pid from its first line, 0 if unknown) and keeps the five newest of those, as on Windows. Moving instead of
// truncating also means a copy still running or quitting keeps writing to its own (moved) file. Processes started by
// this one (the start screen re-executing itself for the game) get LASRECOMP_LOG_APPEND and append to the same log.
#pragma once
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define SESSION_LOG_BACKUPS 5

static void session_log_backup(const char *dir, const char *name) {
    char from[1100], staged[1200], to[1200];
    int from_len = snprintf(from, sizeof from, "%s/%s", dir, name);
    int staged_len = snprintf(staged, sizeof staged, "%s/lasrecomp-backup-pending-XXXXXX.log", dir);
    if (from_len < 0 || (size_t)from_len >= sizeof from ||
        staged_len < 0 || (size_t)staged_len >= sizeof staged) return;
    // [Matroskin] Move the directory entry before inspecting it. A process still
    // writing the old log keeps its open file after this move.
    int reserve = mkstemps(staged, 4);
    if (reserve < 0) return;
    close(reserve);
    if (rename(from, staged) != 0) { unlink(staged); return; }

    struct stat st;
    int fd = open(staged, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0 || fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        if (fd >= 0) close(fd);
        if (link(staged, from) == 0) unlink(staged);
        return;
    }
    int pid = 0;
    FILE *f = fdopen(fd, "r");
    if (f) {
        char line[128];
        if (!fgets(line, sizeof line, f) || sscanf(line, "[log] %*[^,], pid %d", &pid) != 1 || pid < 0) pid = 0;
        fclose(f);
    } else close(fd);
    char when[32];
    strftime(when, sizeof when, "%Y%m%d-%H%M%S", localtime(&st.st_mtime));
    for (int i = 0; i < 100; i++) {
        int n = i ? snprintf(to, sizeof to, "%s/lasrecomp-backup-%s-%d-%d.log", dir, when, pid, i)
                  : snprintf(to, sizeof to, "%s/lasrecomp-backup-%s-%d.log", dir, when, pid);
        if (n < 0 || (size_t)n >= sizeof to) break;
        // [Matroskin] link creates the backup name exclusively. On filesystems without links,
        // the staged name already belongs to the retained backup set.
        if (link(staged, to) == 0) { unlink(staged); break; }
        if (errno != EEXIST) break;
    }
}

typedef struct { char name[256]; time_t mtime; } SessionLogBackup;
static int session_log_newest(const void *a, const void *b) {
    const SessionLogBackup *x = a, *y = b;
    if (x->mtime != y->mtime) return x->mtime < y->mtime ? 1 : -1;
    return strcmp(y->name, x->name);
}

static void session_log_prune(const char *dir) {
    DIR *d = opendir(dir);
    if (!d) return;
    SessionLogBackup *logs = NULL;
    size_t n = 0, cap = 0;
    char path[1400];
    for (struct dirent *e; (e = readdir(d));) {
        size_t len = strlen(e->d_name);
        if (strncmp(e->d_name, "lasrecomp-backup-", 17) || len < 22 || len >= sizeof logs->name ||
            strcmp(e->d_name + len - 4, ".log")) continue;
        struct stat st;
        snprintf(path, sizeof path, "%s/%s", dir, e->d_name);
        if (lstat(path, &st) != 0 || !S_ISREG(st.st_mode)) continue;
        if (n == cap) {
            SessionLogBackup *more = realloc(logs, (cap = cap ? cap * 2 : 16) * sizeof *logs);
            if (!more) break;
            logs = more;
        }
        snprintf(logs[n].name, sizeof logs[n].name, "%s", e->d_name);
        logs[n++].mtime = st.st_mtime;
    }
    closedir(d);
    if (n > 1) qsort(logs, n, sizeof *logs, session_log_newest);
    for (size_t i = SESSION_LOG_BACKUPS; i < n; i++) {
        snprintf(path, sizeof path, "%s/%s", dir, logs[i].name);
        unlink(path);
    }
    free(logs);
}

// stdout / stderr -> <dir>/lasrecomp.log (path_out: its path, emptied on failure).
static void session_log_open(const char *dir, char *path_out, size_t n) {
    int count = snprintf(path_out, n, "%s/lasrecomp.log", dir);
    if (count < 0 || (size_t)count >= n) { if (n) path_out[0] = 0; return; }
    char guard[1200];
    count = snprintf(guard, sizeof guard, "%s/.lasrecomp-log.lock", dir);
    int lock = count >= 0 && (size_t)count < sizeof guard
             ? open(guard, O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0600) : -1;
    bool locked = lock >= 0 && flock(lock, LOCK_EX) == 0;
    bool append = getenv("LASRECOMP_LOG_APPEND") != NULL;
    if (locked && !append) {
        session_log_backup(dir, "lasrecomp.prev.log");  // (the earlier macOS scheme's one backup)
        session_log_backup(dir, "lasrecomp.log");
        session_log_prune(dir);
    }
    int fd = open(path_out, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0644);
    struct stat status;
    bool opened = fd >= 0 && fstat(fd, &status) == 0 && S_ISREG(status.st_mode) && dup2(fd, STDERR_FILENO) >= 0;
    if (fd >= 0 && fd != STDERR_FILENO) close(fd);
    if (lock >= 0) close(lock);
    if (!opened) { path_out[0] = 0; return; }
    setvbuf(stderr, NULL, _IONBF, 0);
    dup2(STDERR_FILENO, STDOUT_FILENO);
    setenv("LASRECOMP_LOG_APPEND", "1", 1);
    // (a first line: an empty log then means writing failed - e.g. a full disk - not another start; its pid names
    // the backup later)
    time_t now = time(NULL);
    char when[64];
    strftime(when, sizeof when, "%Y-%m-%d %H:%M:%S", localtime(&now));
    fprintf(stderr, "[log] %s, pid %d%s\n", when, (int)getpid(), append ? " (restarted)" : "");
}

// The open-file limit: a macOS app starts with 256 (Linux usually 1024). Raised toward the hard limit (at most
// 10240, macOS's OPEN_MAX) so a long session never runs out - running out fails saves ("could not be saved") and
// game file reads. Called first thing (plat_init), after the log is set up.
#include <errno.h>
#include <sys/resource.h>
static void raise_open_file_limit(void) {
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl)) {
        fprintf(stderr, "[fd] open-file limit unknown (%s)\n", strerror(errno));
        return;
    }
    rlim_t before = rl.rlim_cur, want = 10240;
    if (rl.rlim_max != RLIM_INFINITY && rl.rlim_max < want) want = rl.rlim_max;
    if (before != RLIM_INFINITY && before < want) {
        rl.rlim_cur = want;
        if (setrlimit(RLIMIT_NOFILE, &rl)) {
            fprintf(stderr, "[fd] open-file limit %llu, could not raise it to %llu (%s)\n", (unsigned long long)before,
                    (unsigned long long)want, strerror(errno));
            return;
        }
    }
    getrlimit(RLIMIT_NOFILE, &rl);
    char hard[32] = "unlimited";
    if (rl.rlim_max != RLIM_INFINITY) snprintf(hard, sizeof hard, "%llu", (unsigned long long)rl.rlim_max);
    fprintf(stderr, "[fd] open-file limit %llu (was %llu, hard limit %s)\n", (unsigned long long)rl.rlim_cur,
            (unsigned long long)before, hard);
}
