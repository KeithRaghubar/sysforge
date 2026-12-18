extern "C" unsigned e2e_parse(const char *text);
extern "C" unsigned e2e_sema(unsigned tokens);

extern "C" unsigned e2e_frontend(int argc, char **argv) {
    unsigned sum = 0;
    for (int round = 0; round < 1000; ++round)
        for (int i = 0; i < argc; ++i)
            sum += e2e_sema(e2e_parse(argv[i]) + unsigned(round));
    return sum;
}
