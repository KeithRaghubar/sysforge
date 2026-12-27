/* `e2e-pgo N` takes the hot branch N times and the cold one never, so a
   profile of a run holds a count the scenario can look for. */
#include <stdio.h>
#include <stdlib.h>

__attribute__((noinline)) static unsigned hot_path(unsigned n) {
    return n * 2654435761u ^ (n >> 7);
}

__attribute__((noinline)) static unsigned cold_path(unsigned n) {
    return printf("cold %u\n", n);
}

int main(int argc, char **argv) {
    unsigned rounds = argc > 1 ? (unsigned)atoi(argv[1]) : 1, sum = 0;
    for (unsigned i = 0; i < rounds; i++)
        sum += argc > 2 ? cold_path(i) : hot_path(i);
    printf("%u rounds: %u\n", rounds, sum);
    return 0;
}
