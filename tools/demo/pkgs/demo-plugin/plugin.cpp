#include <cstdio>
#include <string>

extern "C" int demo_render(const char *text);

static std::string title;

void demo_draw(const std::string &text) {
    title = text;  // std::string::_M_assign
    if (demo_render(title.c_str()))
        std::puts(title.c_str());
}
