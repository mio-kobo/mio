#include <signal.h>
#include <stdint.h>
#include <sys/time.h>

static volatile sig_atomic_t interrupted;

static void note_interrupt(int signal_number) {
    (void)signal_number;
    interrupted = 1;
}

int32_t mio_spawn_interrupt_start(void) {
    struct sigaction action = {0};
    action.sa_handler = note_interrupt;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGALRM, &action, 0) != 0) {
        return -1;
    }
    const struct itimerval interval = {
        .it_interval = {.tv_usec = 10000},
        .it_value = {.tv_usec = 10000},
    };
    return setitimer(ITIMER_REAL, &interval, 0);
}

int32_t mio_spawn_interrupt_stop(void) {
    const struct itimerval stop = {0};
    if (setitimer(ITIMER_REAL, &stop, 0) != 0) {
        return -1;
    }
    return interrupted;
}
