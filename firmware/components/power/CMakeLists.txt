idf_component_register(
    SRCS "axp2101.cpp" "power.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core board audio settings esp_pm esp_hw_support esp_driver_gpio esp_lcd esp_timer esp_system nvs_flash freertos log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
