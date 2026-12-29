idf_component_register(
    SRCS "main.cpp" "patterns.cpp" "ui_task.cpp" "demo.cpp"
    INCLUDE_DIRS "."
    REQUIRES core board display input settings diag audio screen_model ui_mono protocol link session power nvs_flash esp_timer heap esp_app_format esp_hw_support
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
