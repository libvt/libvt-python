/* MIT. Public boundary is a length-delimited buffer and an initial byte offset. */
#include <stddef.h>
#if defined(_WIN32)
#define EXPORTED __declspec(dllexport)
#else
#define EXPORTED
#endif
EXPORTED size_t libvt_printable_end_v1(const unsigned char *data, size_t n,
                                       size_t start, int latin1) {
    size_t i = start;
    while (i < n) {
        unsigned int c = data[i];
        if (c < 32 || c == 127 || (latin1 && c >= 128 && c < 160)) break;
        ++i;
    }
    return i;
}
