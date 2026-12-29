idf_component_register(
    SRCS "audio.cpp" "adpcm.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core board esp_driver_i2s esp_driver_gpio esp_codec_dev esp_timer log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
