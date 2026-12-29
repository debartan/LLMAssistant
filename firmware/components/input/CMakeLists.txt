idf_component_register(
    SRCS "input.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core board settings display esp_driver_gpio esp_lcd_touch esp_timer freertos log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
