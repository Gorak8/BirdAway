/* Starts nanit_daily.sh and nothing else, so that this one program, not a whole shell,
   can be given Full Disk Access for the 7am launchd job (macOS blocks launchd jobs from
   writing into ~/Library/CloudStorage/GoogleDrive-… otherwise, and refuses copies of /bin/zsh).

   Build, naming the script's absolute path:
     clang -O2 -DNANIT_SCRIPT='"/Users/you/Nanit/nanit_daily.sh"' -o bin/nanit-launcher nanit_launcher.c
     codesign -s - -f -i com.nanit.daily.launcher bin/nanit-launcher
   Then add bin/nanit-launcher under System Settings > Privacy & Security > Full Disk Access,
   and make it the only ProgramArguments entry of the launchd plist. Rebuilding changes its
   signature, so add it again after a rebuild. */
#include <spawn.h>
#include <sys/wait.h>

#ifndef NANIT_SCRIPT
#error "build with -DNANIT_SCRIPT='\"/absolute/path/to/nanit_daily.sh\"'"
#endif

extern char **environ;

int main(void) {
    char *argv[] = {"/bin/zsh", NANIT_SCRIPT, 0};
    pid_t pid;
    if (posix_spawn(&pid, "/bin/zsh", 0, 0, argv, environ) != 0) return 127;
    int st;
    if (waitpid(pid, &st, 0) < 0) return 127;
    return WIFEXITED(st) ? WEXITSTATUS(st) : 1;
}
