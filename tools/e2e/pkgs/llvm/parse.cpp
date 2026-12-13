// No #include here or in the other sources: installing the packages rewrites
// clang's builtin headers, and an object that read one would be out of date,
// which --bolt-only refuses (4.0.1-B9).
extern "C" unsigned e2e_parse(const char *text) {
    unsigned tokens = 0;
    for (const char *p = text; *p; ++p) {
        if (*p == ' ' || *p == '\t')
            continue;
        if (*p == '-')
            tokens += 3;
        else if (*p >= '0' && *p <= '9')
            tokens = tokens * 10 + unsigned(*p - '0');
        else
            tokens ^= unsigned(*p) << (tokens % 8);
    }
    return tokens;
}
