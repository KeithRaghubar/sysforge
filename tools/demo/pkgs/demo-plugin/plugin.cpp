// Arch's CXXFLAGS define _GLIBCXX_ASSERTIONS, which makes libstdc++ compile
// std::string into each user. Without it the functions stay in a library, as
// this recording needs.
#undef _GLIBCXX_ASSERTIONS
#include <cstdio>
#include <string>

extern "C" int demo_render(const char *text);

// Destroying a static object takes the destructor's address, so no compiler
// can inline it away: the plugin always imports std::string's destructor.
static std::string title;

void demo_draw(const std::string &text) {
    title = text;
    if (demo_render(title.c_str()))
        std::puts(title.c_str());
}
