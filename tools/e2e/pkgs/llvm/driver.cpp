// The stand-in clang++: runs the library BOLT rewrites, then compiles with the
// installed clang. A child process, not exec: the instrumented library writes
// its profile when this process exits. Declared by hand, see clang/lib/parse.cpp.
extern "C" {
unsigned e2e_frontend(int argc, char **argv);
int fork();
int execv(const char *path, char *const argv[]);
int waitpid(int pid, int *status, int options);
[[noreturn]] void _exit(int status);
}

int main(int argc, char **argv) {
    volatile unsigned work = e2e_frontend(argc, argv);
    (void)work;
    int pid = fork();
    if (pid == 0) {
        execv("/usr/bin/clang++", argv);
        _exit(127);
    }
    int status = 1;
    if (pid < 0 || waitpid(pid, &status, 0) != pid)
        return 1;
    return status == 0 ? 0 : 1;
}
