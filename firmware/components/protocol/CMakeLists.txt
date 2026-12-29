idf_component_register(
    SRCS "decode.cpp" "encode.cpp" "audio_frame.cpp" "ble_framing.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core screen_model json
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
