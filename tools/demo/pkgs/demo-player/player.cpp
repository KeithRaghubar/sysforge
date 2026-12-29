#include <cstdio>

extern "C" int demo_render(const char *text);

int main() {
    if (demo_render("frame"))
        std::puts("demo-player: playing");
}
