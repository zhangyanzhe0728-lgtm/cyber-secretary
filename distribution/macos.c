/* Finder 启动时工作目录未知。只从自身应用包启动固定解释器和入口。 */
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    char executable[PATH_MAX];
    uint32_t size = sizeof(executable);
    if (_NSGetExecutablePath(executable, &size) || chdir(dirname(executable)) ||
        chdir("../Resources")) {
        return 1;
    }
    const char *python = "./python/bin/python3.12";
    if (argc == 2 && strcmp(argv[1], "--check") == 0) {
        execl(python, python, "-I", "-B", "-X", "utf8", "app/desktop_host.py", "--check", (char *)NULL);
        return 1;
    }
    execl(python, python, "-I", "-B", "-X", "utf8", "app/desktop_host.py", (char *)NULL);
    return 1;
}
