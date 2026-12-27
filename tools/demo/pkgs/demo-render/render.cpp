#include <string>

#ifdef EXPORT_STD
template class std::basic_string<char>;
#endif

extern "C" int demo_render(const char *text) { return text[0] != '\0'; }
