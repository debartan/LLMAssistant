#include "screen_model/types.hpp"

namespace screen_model {

void clip_utf8(std::string &s, std::size_t max_bytes)
{
    if (s.size() <= max_bytes) {
        return;
    }
    std::size_t cut = max_bytes;
    // Step back over continuation bytes so a sequence is not split.
    while (cut > 0 && (static_cast<unsigned char>(s[cut]) & 0xC0) == 0x80) {
        cut--;
    }
    s.resize(cut);
}

}  // namespace screen_model
