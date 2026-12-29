idf_component_register(
    SRCS "display.cpp" "frame.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core board esp_lcd esp_lcd_co5300 freertos heap esp_timer log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
