extern "C" unsigned e2e_sema(unsigned tokens) {
    unsigned steps = 0;
    while (tokens > 1 && steps < 10000) {
        if (tokens % 2 == 0)
            tokens /= 2;
        else
            tokens = tokens * 3 + 1;
        ++steps;
    }
    return steps;
}
