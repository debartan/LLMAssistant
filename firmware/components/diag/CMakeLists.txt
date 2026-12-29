idf_component_register(
    SRCS "diag.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core board display settings audio console esp_timer heap esp_system esp_lcd_touch log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
