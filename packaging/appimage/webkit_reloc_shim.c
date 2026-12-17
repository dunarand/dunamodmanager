#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const char OLD_PREFIX[] = "/usr/lib/x86_64-linux-gnu/webkitgtk-6.0";
static const size_t OLD_PREFIX_LEN = sizeof(OLD_PREFIX) - 1;

static const char *get_new_prefix(void) {
    const char *v = getenv("DMM_WEBKIT_EXEC_DIR");
    return (v && v[0] != '\0') ? v : NULL;
}

static int is_debug(void) {
    const char *v = getenv("DMM_WEBKIT_SHIM_DEBUG");
    return v && v[0] == '1';
}

static int matches_prefix(const char *path) {
    if (!path) return 0;
    if (strncmp(path, OLD_PREFIX, OLD_PREFIX_LEN) != 0) return 0;
    char next = path[OLD_PREFIX_LEN];
    return next == '\0' || next == '/';
}

static char *rewrite_path(const char *path, const char *new_prefix) {
    if (!matches_prefix(path)) return NULL;
    const char *suffix = path + OLD_PREFIX_LEN;
    size_t new_len = strlen(new_prefix) + strlen(suffix) + 1;
    char *out = malloc(new_len);
    if (!out) return NULL;
    memcpy(out, new_prefix, strlen(new_prefix));
    strcpy(out + strlen(new_prefix), suffix);
    return out;
}

static void rewrite_bwrap_args_fd(int fd, const char *new_prefix) {
    if (fd < 0) return;
    off_t size = lseek(fd, 0, SEEK_END);
    if (size <= 0 || size > 4 * 1024 * 1024) {
        lseek(fd, 0, SEEK_SET);
        return;
    }
    if (lseek(fd, 0, SEEK_SET) < 0) return;

    char *buf = malloc((size_t)size);
    if (!buf) return;
    ssize_t nread = read(fd, buf, (size_t)size);
    if (nread != size) {
        free(buf);
        lseek(fd, 0, SEEK_SET);
        return;
    }

    size_t out_cap = (size_t)size + 4096;
    char *out = malloc(out_cap);
    if (!out) {
        free(buf);
        lseek(fd, 0, SEEK_SET);
        return;
    }

    size_t out_len = 0;
    size_t pos = 0;
    int changed = 0;
    int debug = is_debug();

    while (pos < (size_t)size) {
        const char *tok = buf + pos;
        size_t tok_len = strnlen(tok, (size_t)size - pos);
        char *rewritten = NULL;
        const char *emit = tok;
        size_t emit_len = tok_len;

        if (pos + tok_len < (size_t)size && matches_prefix(tok)) {
            rewritten = rewrite_path(tok, new_prefix);
            if (rewritten) {
                emit = rewritten;
                emit_len = strlen(rewritten);
                changed = 1;
                if (debug) {
                    fprintf(stderr, "[webkit-reloc] bwrap --args: %s -> %s\n", tok, rewritten);
                }
            }
        }

        size_t need = out_len + emit_len + 1;
        if (need > out_cap) {
            out_cap = need * 2;
            char *grown = realloc(out, out_cap);
            if (!grown) {
                free(rewritten);
                free(out);
                free(buf);
                lseek(fd, 0, SEEK_SET);
                return;
            }
            out = grown;
        }
        memcpy(out + out_len, emit, emit_len);
        out_len += emit_len;
        if (pos + tok_len < (size_t)size) {
            out[out_len++] = '\0';
        }
        free(rewritten);
        pos += tok_len + 1;
    }

    if (changed) {
        if (ftruncate(fd, 0) == 0 && lseek(fd, 0, SEEK_SET) == 0) {
            size_t written = 0;
            while (written < out_len) {
                ssize_t w = write(fd, out + written, out_len - written);
                if (w <= 0) break;
                written += (size_t)w;
            }
        }
    }
    lseek(fd, 0, SEEK_SET);
    free(out);
    free(buf);
}

void *g_subprocess_launcher_spawnv(void *launcher, const char *const *argv, void **error) {
    typedef void *(*fn_t)(void *, const char *const *, void **);
    static fn_t real_fn = NULL;
    if (!real_fn) {
        real_fn = (fn_t)dlsym(RTLD_NEXT, "g_subprocess_launcher_spawnv");
    }

    const char *new_prefix = get_new_prefix();
    if (!new_prefix || !argv) {
        return real_fn(launcher, argv, error);
    }

    size_t argc = 0;
    while (argv[argc] != NULL) argc++;

    const char **new_argv = calloc(argc + 1, sizeof(char *));
    char **owned = calloc(argc + 1, sizeof(char *));
    if (!new_argv || !owned) {
        free(new_argv);
        free(owned);
        return real_fn(launcher, argv, error);
    }

    int debug = is_debug();
    for (size_t i = 0; i < argc; i++) {
        char *rw = rewrite_path(argv[i], new_prefix);
        if (rw) {
            owned[i] = rw;
            new_argv[i] = rw;
            if (debug) {
                fprintf(stderr, "[webkit-reloc] spawnv[%zu]: %s -> %s\n", i, argv[i], rw);
            }
        } else {
            new_argv[i] = argv[i];
        }
        if (strcmp(argv[i], "--args") == 0 && i + 1 < argc) {
            char *endp = NULL;
            long fd = strtol(argv[i + 1], &endp, 10);
            if (endp && *endp == '\0' && fd >= 0 && fd < 100000) {
                rewrite_bwrap_args_fd((int)fd, new_prefix);
            }
        }
    }

    if (debug) {
        fprintf(stderr, "[webkit-reloc] spawnv exec: %s\n", argc > 0 ? new_argv[0] : "(empty)");
    }

    /* Strip LD_PRELOAD from spawned child processes (such as bwrap and xdg-dbus-proxy)
     * so sandboxed helpers that do not mount the AppImage library dir do not emit
     * harmless ld.so preload warnings. */
    typedef void (*unsetenv_fn_t)(void *, const char *);
    static unsetenv_fn_t real_unsetenv = NULL;
    if (!real_unsetenv) {
        real_unsetenv = (unsetenv_fn_t)dlsym(RTLD_NEXT, "g_subprocess_launcher_unsetenv");
    }
    if (real_unsetenv && launcher) {
        real_unsetenv(launcher, "LD_PRELOAD");
    }

    void *res = real_fn(launcher, new_argv, error);
    for (size_t i = 0; i < argc; i++) free(owned[i]);
    free(owned);
    free(new_argv);
    return res;
}

int g_file_test(const char *filename, int test) {
    typedef int (*fn_t)(const char *, int);
    static fn_t real_fn = NULL;
    if (!real_fn) {
        real_fn = (fn_t)dlsym(RTLD_NEXT, "g_file_test");
    }
    if (!real_fn) return 0;
    const char *new_prefix = get_new_prefix();
    if (new_prefix && matches_prefix(filename)) {
        char *rw = rewrite_path(filename, new_prefix);
        if (rw) {
            int res = real_fn(rw, test);
            free(rw);
            return res;
        }
    }
    return real_fn(filename, test);
}
